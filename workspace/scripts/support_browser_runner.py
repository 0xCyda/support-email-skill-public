#!/usr/bin/env python3
"""Run scripted support browsing with process-owned tab cleanup.

Uses the installed Harness interpreter and public helpers, never a new browser
profile or daemon. Interactive Work invocations do not enter this runner.
"""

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
from pathlib import Path
import os
import signal
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'STORE/SYSTEMS/email'))
from support_browser_tabs import OwnedTabGuard


def main():
    from browser_harness import helpers
    from browser_harness.admin import ensure_daemon, require_existing_daemon

    # Orphan recovery itself uses CDP, so establish the existing configured
    # controller before entering the guard, not only when run.main reads stdin.
    if os.environ.get('BH_REQUIRE_EXISTING_DAEMON') == '1':
        require_existing_daemon()
    else:
        ensure_daemon()
    os.environ['BH_REQUIRE_EXISTING_DAEMON'] = '1'

    def terminated(signum, frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, terminated)
    with OwnedTabGuard(helpers):
        # Import after installing the guard: run.py copies public helpers into
        # the script globals. --session dispatches through helpers directly.
        from browser_harness.run import main as run
        run()


if __name__ == '__main__':
    main()
