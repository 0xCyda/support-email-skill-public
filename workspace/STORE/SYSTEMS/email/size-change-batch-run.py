#!/usr/bin/env python3
"""Drain pending size changes once per support run, using at most one browser session."""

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
import argparse
import json
import subprocess
import time
from pathlib import Path
import support_protection
from support_runtime import BROWSER_COMMAND, browser_environment

ROOT = Path(__file__).resolve().parent
WAREHOUSE_ATTEMPTS = 4
WAREHOUSE_BACKOFF_SECONDS = (1, 2, 4)
WAREHOUSE_DEADLINE_SECONDS = 210


def run_command(argv, env, source=None, timeout=180):
    try:
        response = subprocess.run(argv, input=source, capture_output=True, text=True, env=env, timeout=timeout)
        # Browser Harness prints the script's final JSON; ordinary helpers print indented JSON.
        try:
            result = json.loads(response.stdout)
        except ValueError:
            result = next((json.loads(line) for line in reversed(response.stdout.splitlines())
                           if line.startswith('{') and line.endswith('}')), {})
        if response.returncode:
            result.update(status="partial", errors=max(1, result.get("errors", 0)))
            # Retain a diagnostic category, never raw stderr (may contain secrets).
            diagnostic = response.stderr.lower()
            result.setdefault("error_code", "browser_connection_unavailable" if any(s in diagnostic for s in
                ("daemon", "unreachable", "connection refused", "permission-blocked")) else "worker_failed")
            result["exit_code"] = response.returncode
        return result or {"status": "blocked", "errors": 1}
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        return {"status": "blocked", "errors": 1, "error_code": type(exc).__name__}


def run_warehouse_with_backoff(env, source):
    """Retry a failed browser batch without bypassing its per-message ledger."""
    delays = []
    deadline = time.monotonic() + WAREHOUSE_DEADLINE_SECONDS
    attempts = 0
    result = {"status": "blocked", "errors": 1, "error_code": "warehouse_budget_exhausted"}
    for attempt in range(WAREHOUSE_ATTEMPTS):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        result = run_command(BROWSER_COMMAND, env, source, timeout=min(180, remaining))
        if not result.get("errors") and result.get("status") == "ok":
            result.update(attempts=attempt + 1, backoff_seconds=delays)
            return result
        if result.get('retryable') is False:
            break
        if attempt < WAREHOUSE_ATTEMPTS - 1:
            delay = WAREHOUSE_BACKOFF_SECONDS[attempt]
            delays.append(delay)
            time.sleep(delay)
    result.update(attempts=attempts, backoff_seconds=delays)
    return result


def run(outcomes=True):
    env = browser_environment(STORE_SIZE_CHANGE_WHATSAPP_MODE="both" if outcomes else "send")
    reconciliation = run_command(['python3', str(ROOT / 'size-change-workflow.py'), 'reconcile'], env)
    # Do not make an empty queue depend on the browser being available.
    state_path = ROOT / "size-change-whatsapp-sent.json"
    state = json.loads(state_path.read_text()) if state_path.exists() else {"requests": []}
    if state['requests']:
        import importlib.util
        spec = importlib.util.spec_from_file_location('sos_batch_support', ROOT / 'support-inbox-drafts.py')
        support = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(support)
        protected = support_protection.protected_thread_ids(support.gmail_service())
    else:
        protected = set()
    env['STORE_SOS_THREAD_IDS'] = json.dumps(sorted(protected))
    wanted = {"queued_direct", "queued_question", "queued_exchange", "queued_upsell", "whatsapp_send_unknown"}
    if outcomes: wanted.add("awaiting_reply")
    pending = any(r.get("status") in wanted and r.get('gmail_thread_id') not in protected for r in state["requests"])
    result = {'reconciliation': reconciliation,
              "warehouse": run_warehouse_with_backoff(env, (ROOT / "size-change-whatsapp.py").read_text())
              if pending and not reconciliation.get('errors') else {"status": "ok", "pending": int(pending), "errors": 0, "attempts": 0}}
    for command in ["send-direct-completions", "send-waiting-acks"] + (["notify-outcomes"] if outcomes else []):
        # A browser outage must not prevent independently verified pending notifications.
        result[command] = run_command(["python3", str(ROOT / "size-change-workflow.py"), command], env)
    result["errors"] = sum(v.get("errors", 0) for v in result.values() if isinstance(v, dict))
    result["status"] = "partial" if result["errors"] else "ok"
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--outcomes", action="store_true", default=True,
                        help="Compatibility flag: outcome follow-through now runs at every support slot")
    result = run(parser.parse_args().outcomes)
    print(json.dumps(result, indent=2))
    raise SystemExit(1 if result["errors"] else 0)
