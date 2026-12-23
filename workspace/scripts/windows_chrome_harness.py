#!/usr/bin/env python3
"""Route Browser Harness jobs to their configured Chrome profile."""

# Public package bootstrap: resolves paths from this checkout, not a private host.
import sys as _public_sys
from pathlib import Path as _PublicPath
for _public_parent in _PublicPath(__file__).resolve().parents:
    if (_public_parent / 'public_support.py').is_file():
        _public_sys.path.insert(0, str(_public_parent))
        break
import public_support as _public_support
if __name__ == '__main__':
    _public_support.require_legacy_profile()

import os
from pathlib import Path
import re
import subprocess
import sys


WINDOWS_HOME = Path(os.environ.get('SUPPORT_WINDOWS_HOME', '/mnt/c/Users/YOUR_USER'))
DISCOVERY = WINDOWS_HOME / 'AppData/Local/Google/Chrome/User Data/DevToolsActivePort'
WINDOWS_NODE = '/mnt/c/Program Files/nodejs/node.exe'
HARNESS = Path.home() / '.local/bin/browser-harness'
BRIDGE_PORT = 9233
MANAGED_SERVICE = 'browser-harness-google-chrome.service'
MANAGED_CDP_URL = 'http://127.0.0.1:9223'
DEFAULT_DAEMON = 'managed-work'

# The Windows child only dials Windows loopback. No Windows port is opened.
WINDOWS_PIPE = '''
const net = require('node:net');
const socket = net.createConnection({host: '127.0.0.1', port: Number(process.argv[1])});
socket.on('error', () => process.exit(1));
socket.on('close', () => process.stdin.pause());
process.stdin.pipe(socket);
socket.pipe(process.stdout);
'''


def native_endpoint():
    try:
        port_text, path = DISCOVERY.read_text(encoding='ascii').splitlines()[:2]
        port = int(port_text)
        if not 1 <= port <= 65535 or not re.fullmatch(r'/devtools/browser/[0-9a-f-]{36}', path):
            raise ValueError('invalid Chrome endpoint')
    except (OSError, ValueError) as exc:
        raise RuntimeError('Windows Chrome debugging is unavailable; check the existing Chrome profile') from exc
    return port, path


def prepare_harness(name, *, check=True):
    # Preserve lane isolation while accepting existing workflow identifiers.
    if name.startswith('windows-'):
        name = 'managed-' + name.removeprefix('windows-')
    return prepare_managed_harness(name, check=check)


def prepare_managed_harness(name, *, check=True):
    env = {**os.environ, 'BU_NAME': name, 'BU_CDP_URL': MANAGED_CDP_URL}
    if name == 'managed-support' or name.startswith('managed-support-'):
        # Also cover direct support CLI calls that do not use browser_environment.
        env['BH_ATTACH_ON_START'] = '0'
    for key in ('BU_CDP_WS', 'BU_BROWSER_ID', 'BH_NATIVE_WINDOWS_CHROME'):
        env.pop(key, None)
    for key in ('NO_PROXY', 'no_proxy'):
        entries = [entry for entry in env.get(key, '').split(',') if entry]
        env[key] = ','.join(dict.fromkeys([*entries, '127.0.0.1', 'localhost', '::1']))
    env.setdefault('BH_TAB_MARKER', '0')
    if env.get('BH_REQUIRE_EXISTING_DAEMON') != '1':
        started = subprocess.run(
            ['systemctl', '--user', 'start', MANAGED_SERVICE],
            capture_output=True, timeout=15,
        )
        if started.returncode:
            raise RuntimeError('Managed Chrome service could not start')
    # Stdin scripts and --session already validate the pinned daemon in run.py.
    # Keep the explicit preflight for --check and callers importing helpers directly.
    if not check:
        return env
    if Path(sys.executable) == HARNESS.resolve().with_name('python'):
        from browser_harness.admin import require_existing_daemon
        try:
            require_existing_daemon(name)
        except RuntimeError:
            if env.get('BH_REQUIRE_EXISTING_DAEMON') == '1':
                raise
        else:
            return {**env, 'BH_REQUIRE_EXISTING_DAEMON': '1'}
    ready = subprocess.run(
        [HARNESS], input='cdp("Browser.getVersion")\n', text=True, env=env,
        capture_output=True, timeout=35,
    )
    if ready.returncode:
        raise RuntimeError(f'Managed Chrome daemon {name} is not connected')
    return {**env, 'BH_REQUIRE_EXISTING_DAEMON': '1'}


def browser_file_path(path):
    """Translate only for a Windows browser; workflow I/O stays in WSL."""
    if os.environ.get('BH_NATIVE_WINDOWS_CHROME') == '1':
        return subprocess.check_output(['wslpath', '-w', str(path)], text=True, timeout=5).strip()
    return str(path)


async def copy_stream(source, destination):
    while chunk := await source.read(65536):
        destination.write(chunk)
        await destination.drain()


async def bridge_connection(reader, writer):
    import asyncio
    child = None
    streams = []
    try:
        request = await asyncio.wait_for(reader.readuntil(b'\r\n\r\n'), timeout=5)
        port, path = native_endpoint()
        first, *headers = request.lower().split(b'\r\n')
        # Require the unguessable path from Chrome's private discovery file, and
        # refuse browser origins. There is deliberately no HTTP discovery API.
        if (first != f'get {path} http/1.1'.encode('ascii')
                or b'upgrade: websocket' not in headers
                or any(header.startswith(b'origin:') for header in headers)):
            writer.write(b'HTTP/1.1 404 Not Found\r\nConnection: close\r\nContent-Length: 0\r\n\r\n')
            await writer.drain()
            return
        child = await asyncio.create_subprocess_exec(
            WINDOWS_NODE, '-e', WINDOWS_PIPE, str(port),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        child.stdin.write(request)
        await child.stdin.drain()
        streams = [asyncio.create_task(copy_stream(reader, child.stdin)),
                   asyncio.create_task(copy_stream(child.stdout, writer))]
        await asyncio.wait(streams, return_when=asyncio.FIRST_COMPLETED)
    except (OSError, RuntimeError, TimeoutError, EOFError, asyncio.LimitOverrunError):
        pass
    finally:
        for stream in streams:
            stream.cancel()
        await asyncio.gather(*streams, return_exceptions=True)
        writer.close()
        if child is not None:
            child.stdin.close()
            try:
                await asyncio.wait_for(child.wait(), timeout=2)
            except TimeoutError:
                child.terminate()
                await child.wait()


async def serve():
    import asyncio
    server = await asyncio.start_server(bridge_connection, '127.0.0.1', BRIDGE_PORT, limit=16384)
    async with server:
        await server.serve_forever()


def main():
    if sys.argv[1:] == ['--serve']:
        import asyncio
        asyncio.run(serve())
        return
    name = os.environ.get('WINDOWS_CHROME_DAEMON', DEFAULT_DAEMON)
    try:
        runs_script = sys.argv[1:] in ([], ['--session'], ['--debug-clicks'], ['--debug-clicks', '--session'])
        env = prepare_harness(name, check=not runs_script)
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        raise SystemExit(str(exc)) from exc
    if sys.argv[1:] == ['--check']:
        print('Managed Chrome is attached')
        return
    if runs_script and (env['BU_NAME'] == 'managed-support' or env['BU_NAME'].startswith('managed-support-')):
        python = HARNESS.resolve().with_name('python')
        runner = Path(__file__).resolve().with_name('support_browser_runner.py')
        os.execve(python, [str(python), str(runner), *sys.argv[1:]], env)
        return
    os.execve(HARNESS, [str(HARNESS), *sys.argv[1:]], env)


if __name__ == '__main__':
    main()
