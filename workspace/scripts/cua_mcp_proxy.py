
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
#!/usr/bin/env python3
import json
import subprocess
import sys
import threading


WINDOWS_CUA = r"/mnt/c/Users/YOUR_USER/AppData/Local/Programs/Cua/cua-driver/bin/cua-driver.exe"
POWERSHELL = r"/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
FOCUS_SCRIPT = _public_support.expand(r"__SUPPORT_WORKSPACE__/scripts/cua_focus.ps1")


def read_message(stream):
    first_line = stream.readline()
    if not first_line:
        return None
    stripped = first_line.strip()
    if not stripped:
        return None

    # Accept both MCP JSONL and older LSP-style Content-Length framing.
    if stripped.startswith(b"{") or stripped.startswith(b"["):
        return json.loads(stripped.decode("utf-8"))

    headers = {}
    line = first_line
    while True:
        if line in (b"\r\n", b"\n"):
            break
        key, _, value = line.partition(b":")
        headers[key.decode("utf-8").strip().lower()] = value.decode("utf-8").strip()
        line = stream.readline()
        if not line:
            return None
    length = int(headers.get("content-length", "0"))
    if length <= 0:
        return None
    body = stream.read(length)
    if not body:
        return None
    return json.loads(body.decode("utf-8"))


def write_message(stream, message):
    write_json_line(stream, message)


def read_json_line(stream):
    line = stream.readline()
    if not line:
        return None
    return json.loads(line.decode("utf-8"))


def write_json_line(stream, message):
    stream.write(json.dumps(message, separators=(",", ":")).encode("utf-8") + b"\n")
    stream.flush()


def focus_window(arguments):
    window_id = arguments.get("window_id")
    pid = arguments.get("pid")
    if not pid:
        raise ValueError("bring_to_front requires pid")

    command = [POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", FOCUS_SCRIPT, "-ProcessId", str(pid)]
    if window_id:
        command.extend(["-WindowId", str(window_id)])
    proc = subprocess.run(
        command,
        check=True,
        capture_output=True,
        text=True,
    )
    payload = json.loads(proc.stdout.strip())
    payload["pid"] = pid
    text = json.dumps(payload, separators=(",", ":"))
    return {"content": [{"type": "text", "text": text}]}


def pump_server_to_client(child_stdout, stdout_buffer, write_lock):
    while True:
        response = read_json_line(child_stdout)
        if response is None:
            break
        with write_lock:
            write_message(stdout_buffer, response)


def main():
    child = subprocess.Popen(
        [WINDOWS_CUA, "mcp"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        bufsize=0,
    )
    write_lock = threading.Lock()
    pump_thread = threading.Thread(
        target=pump_server_to_client,
        args=(child.stdout, sys.stdout.buffer, write_lock),
        daemon=True,
    )
    pump_thread.start()
    try:
        while True:
            msg = read_message(sys.stdin.buffer)
            if msg is None:
                break

            if msg.get("method") == "tools/call":
                params = msg.get("params") or {}
                if params.get("name") == "bring_to_front":
                    msg_id = msg.get("id")
                    try:
                        result = focus_window(params.get("arguments") or {})
                        if msg_id is not None:
                            write_message(sys.stdout.buffer, {"jsonrpc": "2.0", "id": msg_id, "result": result})
                    except Exception as exc:
                        if msg_id is not None:
                            with write_lock:
                                write_message(
                                    sys.stdout.buffer,
                                    {
                                        "jsonrpc": "2.0",
                                        "id": msg_id,
                                        "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True},
                                    },
                                )
                    continue

            write_json_line(child.stdin, msg)
    finally:
        if child.stdin:
            child.stdin.close()
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=2)
            except subprocess.TimeoutExpired:
                child.kill()
        pump_thread.join(timeout=1)


if __name__ == "__main__":
    main()
