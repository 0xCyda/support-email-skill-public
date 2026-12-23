#!/usr/bin/env python3
"""Daily 3 pm AWST check for fulfilment replies and customer outcomes."""

from __future__ import annotations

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

import json
import subprocess
import sys
from pathlib import Path
from support_runtime import BROWSER_COMMAND, browser_environment


ROOT = Path(_public_support.expand("__SUPPORT_WORKSPACE__"))
WHATSAPP = ROOT / "STORE/SYSTEMS/email/size-change-whatsapp.py"
WORKFLOW = ROOT / "STORE/SYSTEMS/email/size-change-workflow.py"


def run() -> dict:
    env = browser_environment(STORE_SIZE_CHANGE_WHATSAPP_MODE="scan", PYTHONDONTWRITEBYTECODE="1")
    state_path = ROOT / "STORE/SYSTEMS/email/size-change-whatsapp-sent.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"requests": []}
    if not any(r.get("status") == "awaiting_reply" for r in state["requests"]):
        scan_result = {"status": "ok", "pending": 0}
    else:
        scan_result = scan_whatsapp(env)
    notify = subprocess.run(
        ["python3", str(WORKFLOW), "notify-outcomes"],
        text=True, capture_output=True, cwd=ROOT, env=env, timeout=120,
    )
    try:
        notify_result = json.loads(notify.stdout)
    except ValueError:
        notify_result = {"status": "blocked", "errors": 1}
    if notify.returncode: notify_result["status"] = "partial"
    return {"scan": scan_result, "notify": notify_result}


def scan_whatsapp(env):
    scan = subprocess.run(
        BROWSER_COMMAND, input=WHATSAPP.read_text(encoding="utf-8"),
        text=True, capture_output=True, cwd=ROOT, env=env, timeout=120,
    )
    if scan.returncode:
        return {"status": "blocked", "errors": 1}
    return json.loads(scan.stdout.strip().splitlines()[-1])


def main() -> int:
    result = run()
    scan = result["scan"]
    notify = result["notify"]
    print(
        "Size-change confirmation check: "
        f"confirmed replies {scan.get('confirmed', 0)}, "
        f"declined replies {scan.get('declined', 0)}, "
        f"ambiguous replies {scan.get('ambiguous', 0)}, "
        f"customer updates sent {notify.get('confirmed_emails_sent', 0) + notify.get('declined_emails_sent', 0)}, "
        f"errors {notify.get('errors', 0)}."
    )
    return 1 if scan.get("errors") or notify.get("errors") or notify.get("status") == "partial" else 0


if __name__ == "__main__":
    raise SystemExit(main())
