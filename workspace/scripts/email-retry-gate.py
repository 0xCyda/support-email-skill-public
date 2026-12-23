#!/usr/bin/env python3
"""Read-only failure gate consumed by the four dedicated email retry automations.

The scheduler owns the timer, attempt history and payload execution. No emails,
registry mutations or journal edits occur here. Use the supported Gateway API,
not retired JSON stores or private database tables.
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
import argparse
import importlib.util
import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CONFIG = ROOT / "config/email/retries.json"
HEALTH = ROOT / "STORE/SYSTEMS/email/support-run-health.json"
PICKUP_RUNS = ROOT / "logs/pickup-notices/runs"


def support_recovery(run):
    spec = importlib.util.spec_from_file_location("support_retry", HEALTH.with_name("support_retry.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.recovery_plan(run)


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp() * 1000


def pickup_completion(source, runs_root=PICKUP_RUNS):
    """Only this occurrence's full-store, final Sent verification proves success.

    An agent can return scheduler-ok after exhausting CWILL reads. Never use a
    manual subset, another occurrence or a coverage-only checkpoint as success.
    This reader does not invoke the runner or touch its journals.
    """
    state = source.get("state", {})
    started = state.get("lastRunAtMs")
    if not started:
        return None
    ended = started + max(0, state.get("lastDurationMs", 0))
    matches = []
    for path in runs_root.glob("*/state.json"):
        # Run IDs are UTC timestamps, so skip older checkpoints before reading.
        if path.parent.name < datetime.fromtimestamp(
                (started - 2000) / 1000, timezone.utc).strftime("%Y%m%dT%H%M%SZ"):
            continue
        run = json.loads(path.read_text())
        if (run.get("scope") == "rolling_30_days"
                and started - 2000 <= timestamp(run["started_at"]) <= ended):
            matches.append((path.parent, run))
    if len(matches) > 1:
        raise ValueError("Ambiguous pickup source checkpoint")
    if not matches:
        return False
    folder, run = matches[0]
    completion = folder / "completion.json"
    if not completion.exists():
        return False
    proof = json.loads(completion.read_text())
    return (proof.get("run_id") == run.get("run_id")
            and proof.get("scope") == "rolling_30_days"
            and proof.get("all_current_courtesy_orders_accounted") is True
            and proof.get("cwill_complete") is True
            and proof.get("unread") == 0
            and proof.get("identity_errors") == 0
            and not proof.get("lookup_outcomes", {}).get("error", 0))


def decide(source, retry, *, now_ms, delay_seconds=1800, support_runs=None,
           pickup_complete=None):
    """At most one retry attempt for each source occurrence, even if it fails.

    Trigger state alone is insufficient: the scheduler rolls it back on payload
    failure. Durable fired-run history prevents a failed retry firing forever,
    while a gate-evaluation error must not consume the actual recovery attempt.
    """
    state = source.get("state", {})
    attempt = retry.get("state", {})
    started = state.get("lastRunAtMs")
    result = {"fire": False, "state": {"reason": "healthy"}}

    def quiet(reason):
        result["state"]["reason"] = reason
        return result

    if not source.get("enabled", True):
        return quiet("source_disabled")
    # The retry's own runningAtMs is set before its trigger is evaluated. The
    # scheduler already serializes that job; checking it here would skip forever.
    if state.get("runningAtMs") or state.get("queuedAtMs"):
        return quiet("run_active")
    if not started:
        return quiet("no_completed_source_run")
    result["state"]["source_run_at_ms"] = started
    if ((attempt.get("lastRunAtMs") or 0) >= started
            and (attempt.get("lastTriggerFireAtMs") or 0) >= started):
        return quiet("retry_already_attempted")

    ended = started + max(0, state.get("lastDurationMs", 0))
    failed = state.get("lastRunStatus") in {"error", "interrupted", "skipped"}
    reason = "scheduler_failure" if failed else "healthy"
    warehouse_run = None
    if support_runs is not None:
        relevant = [r for r in support_runs if timestamp(r["started_at"]) >= started - 2000]
        latest = max(relevant, key=lambda r: timestamp(r["started_at"]), default=None)
        if latest and latest.get("status") == "running" and now_ms - timestamp(latest["started_at"]) < 1800000:
            return quiet("support_work_active")
        if not latest or latest.get("status") != "completed":
            # Only a single fully attributed occurrence can narrow the retry. Keep
            # scheduler failures, interruptions, older records and manual runs guarded.
            if (latest and len(relevant) == 1 and state.get("lastRunStatus") == "ok"
                    and timestamp(latest["started_at"]) <= ended and latest.get("finished_at")
                    and timestamp(latest["started_at"]) <= timestamp(latest["finished_at"]) <= ended
                    and latest.get("retry_contract") == 1):
                plan = support_recovery(latest)
                if plan["mode"] == "waiting":
                    return quiet("awaiting_customer")
                if plan["mode"] == "warehouse":
                    warehouse_run = latest["id"]
            failed = True
            reason = "support_work_incomplete"
            if latest and latest.get("finished_at"):
                ended = max(ended, timestamp(latest["finished_at"]))
        elif timestamp(latest["started_at"]) > ended:
            # A later manual recovery supersedes the failed scheduled run.
            return quiet("support_recovered")

    if pickup_complete is False:
        failed = True
        reason = "pickup_work_incomplete"

    if not failed:
        return quiet("healthy")
    result["state"].update(reason=reason, due_at_ms=ended + delay_seconds * 1000)
    if now_ms < result["state"]["due_at_ms"]:
        return quiet("waiting_30_minutes")
    result["fire"] = True
    if warehouse_run:
        result["state"]["warehouse_run"] = warehouse_run
        result["message"] = (
            f"Scoped warehouse retry for source run {warehouse_run}. "
            "Apply the warehouse-only branch of config/email/retry-workflow.md first. "
            f"Run python3 STORE/SYSTEMS/email/support_retry.py --retry-warehouse {warehouse_run}. "
            "This replaces normal startup for this retry. No sends or complete workflow "
            "unless the branch explicitly requires a new guarded review."
        )
        return result
    result["message"] = (
        f"Dedicated retry: source job {source['id']}; source run start {started}; "
        f"failure signal {reason}. Follow config/email/retry-workflow.md. "
        "This is the single delayed retry for that source occurrence, not a new campaign."
    )
    return result


def scheduled_check(key):
    """Reuse the observer's live read connection. Only the direct CLI can approve a fire."""
    path = Path(f'/run/user/{os.getuid()}/openclaw-email-retry/read.sock')
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(2)
            client.connect(str(path))
            client.sendall((key + '\n').encode('ascii'))
            with client.makefile('rb') as stream:
                pair = json.loads(stream.read(8192))
        if pair.get('hasMore') is not False or len(pair['jobs']) != 2:
            raise ValueError('Incomplete observer result')
        for row in pair['jobs']:
            if type(row['enabled']) is not bool or row.get('reauthorizationRequired'):
                raise ValueError('Unverified job authority')
        decision = inspect(key, pair)
        if decision['fire'] is False:
            return decision
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, AttributeError, StopIteration):
        pass
    return inspect(key)


def inspect(key, inventory=None):
    config = json.loads(CONFIG.read_text())
    item = config["sources"][key]
    # The original and its companion share a name prefix. Read both in one
    # snapshot but keep unrelated jobs and delivery previews out of the reply.
    # Compact mode drops lastTriggerFireAtMs, so keep the full job state.
    params = {
        "query": item["query"], "includeDisabled": True, "limit": 20,
        "includeDeliveryPreviews": False,
    }
    if inventory is None:
        response = subprocess.run(
            ["openclaw", "gateway", "call", "cron.list", "--json", "--timeout", "12000",
             "--params", json.dumps(params)],
            capture_output=True, text=True, timeout=18, check=True,
        )
        inventory = json.loads(response.stdout)
    if inventory.get("ok") is False:
        raise RuntimeError("Gateway rejected registry lookup")
    if inventory.get("hasMore") or inventory.get("nextOffset") is not None:
        raise ValueError("Incomplete registry coverage")
    source = next(j for j in inventory["jobs"] if j["id"] == item["id"])
    matches = [j for j in inventory["jobs"] if j.get("declarationKey") == item["retry_key"]]
    if len(matches) != 1:
        raise ValueError("Retry registration is missing or ambiguous")
    health = json.loads(HEALTH.read_text())["runs"] if key == "support" else None
    return decide(source, matches[0], now_ms=time.time() * 1000,
                  delay_seconds=config["delay_seconds"], support_runs=health,
                  pickup_complete=pickup_completion(source) if key == "pickup" else None)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, choices=("support", "report", "reviews", "pickup"))
    parser.add_argument("--preview-stdin", action="store_true",
                        help="Plan from a Gateway snapshot. Scheduled triggers always read live state.")
    args = parser.parse_args()
    try:
        result = inspect(args.source, json.load(sys.stdin)) if args.preview_stdin else scheduled_check(args.source)
        print(json.dumps(result))
    except Exception as exc:
        # Never dump registry contents or customer-bearing health records.
        print(f"Email retry gate could not verify state: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1)
