#!/usr/bin/env python3
"""Persist real support-run coverage and failures independently of agent-turn status.

The scheduled agent uses begin -> phase/review -> finish -> check. The check
exits nonzero for missing/blocked/incomplete work; CA diagnostics stay internal.
No mail or browser side effects unless an explicit phase command is passed.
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
import json
import os
import re
import subprocess
import sys
import uuid
import support_cases
from support_retry import PENDING_READS, REQUIRED
from datetime import datetime, timezone, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from support_runtime import atomic_json, file_lock, action_id, now_iso

ROOT = Path(__file__).resolve().parent
STATE = ROOT / "support-run-health.json"
DIAGNOSTICS = ROOT.parents[2] / 'logs/email-support'
AWST = ZoneInfo(_public_support.expand("__SUPPORT_TIMEZONE__"))
LEGACY_REQUIRED = {"recovery", "refund-recovery", "warehouse-inquiries", "spam", "inbox", "size-batch"}
PHASE_LABELS = {"recovery": "send recovery", "refund-recovery": "refund recovery",
                "warehouse-addresses": "warehouse address requests",
                "warehouse-inquiries": "warehouse follow-up", "spam": "Spam scan",
                "inbox": "Inbox scan", "size-priority": "size-change priority scan",
                "size-batch": "size-change batch"}
FAILURE_COUNT_LABELS = {
    "warehouse_question_not_verified": ("question message could not be verified", "question messages could not be verified"),
    "warehouse_reply_direction_unverified": ("reply could not be verified as incoming", "replies could not be verified as incoming"),
    "warehouse_cleanup_unverified": ("browser cleanup check failed", "browser cleanup checks failed"),
    "warehouse_search_incomplete": ("warehouse search exceeded the inspection limit", "warehouse searches exceeded the inspection limit"),
}
ADDRESS_BROWSER_ALERTS = {
    'chrome_consent_pending': 'Chrome is waiting for remote-debugging approval, so the warehouse WhatsApp chat was not checked.',
    'chrome_disconnected': 'The scan could not connect to Chrome to check the warehouse WhatsApp chat.',
}
SCHEDULE_HOURS = (0, 3, 6, 9, 12, 15, 18, 21)


def certificate_health():
    bundle = os.environ.get("SSL_CERT_FILE")
    if not bundle:
        return {"status": "unverified", "reason": "gateway_certificate_bundle_not_injected"}
    from cryptography import x509
    certs = x509.load_pem_x509_certificates(Path(bundle).read_bytes())
    proxy = [c for c in certs if "OpenClaw Secret Egress Proxy" in c.subject.rfc4514_string()]
    if not proxy:
        return {"status": "unverified", "reason": "proxy_ca_not_in_bundle"}
    expiry = min(c.not_valid_after.replace(tzinfo=timezone.utc) for c in proxy)
    hours = (expiry - datetime.now(timezone.utc)).total_seconds() / 3600
    return {"status": "expired" if hours <= 0 else "expiring" if hours < 24 else "ok",
            "expires_awst": expiry.astimezone(AWST).isoformat(), "hours_remaining": round(hours, 2)}


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {"runs": []}


def save(state):
    state["runs"] = state["runs"][-120:]
    atomic_json(STATE, state)


def current(state, run_id):
    run = next((r for r in state["runs"] if r["id"] == run_id), None)
    if not run or run["status"] != "running":
        raise RuntimeError("Run ID is missing or closed; do not attach work to another run")
    return run


def required_for_run(run):
    # Older completed runs predate the priority phase. Do not retroactively
    # report that check as missing during the previous-slot grace window.
    return set(run.get('required_phases', LEGACY_REQUIRED))


def non_customer_signature(item):
    """Bind same-run accounting to the exact message and fully read context."""
    context = item.get('customer_context') or {}
    if (not item.get('message_id') or context.get('complete') is not True
            or not context.get('fingerprint') or item.get('requires_review')
            or item.get('review_reason')):
        return None
    return action_id(item['message_id'], context['fingerprint'])


def begin():
    with file_lock(STATE):
        state = read()
        now = datetime.now(timezone.utc)
        # Cover the 25-minute scheduled turn plus shutdown/reconciliation grace.
        if any(r["status"] == "running" and (now - datetime.fromisoformat(r["started_at"])).total_seconds() < 1800 for r in state["runs"]):
            raise RuntimeError("An active support run exists; do not overlap")
        for r in state["runs"]:
            if r["status"] == "running": r["status"] = "interrupted"
        record = {"id": uuid.uuid4().hex, "status": "running", "started_at": now_iso(),
                  "certificate": certificate_health(), "phases": {}, "open_cases": {},
                  "priority_size_cases": [], "required_phases": sorted(REQUIRED), "reviews": {},
                  "retry_contract": 1}
        state["runs"].append(record)
        save(state)
    return {"run_id": record["id"]}  # Certificate metadata stays in internal state only.


def phase_failure_kind(name, response):
    if name == 'warehouse-addresses':
        cause = re.search(r'^RuntimeError: Warehouse address scan failed: (.+)$', response.stderr, re.M)
        if cause:
            message = cause[1]
            if message.startswith(('Chrome already has an Allow remote debugging? prompt.',
                                   'Windows Chrome daemon windows-support could not attach. CUA found the native Allow remote debugging? prompt')):
                return 'chrome_consent_pending'
            if message.startswith(('Windows Chrome daemon windows-support is not connected',
                                   'Windows Chrome daemon windows-support could not attach;',
                                   'Windows Chrome debugging is unavailable;')):
                return 'chrome_disconnected'
    certificate_failure = re.search(r'CERTIFICATE_VERIFY_FAILED|SSLCertVerificationError|certificate has expired|unable to get local issuer certificate',
                                    response.stderr + '\n' + response.stdout, re.I)
    return 'certificate' if certificate_failure else 'operation'


def pending(run_id):
    """Group the established read-only queues. Keep separate evidence and action decisions."""
    failed = False
    for name, (script, field) in PENDING_READS.items():
        with file_lock(STATE):
            run = current(read(), run_id)
            elapsed = (datetime.now(timezone.utc) - datetime.fromisoformat(run['started_at'])).total_seconds()
        if not 0 <= elapsed <= 18 * 60 - 300:
            print(f'{name}: no time for another full phase. Remaining checks are outstanding.', file=sys.stderr)
            return 1
        print(name, flush=True)
        code = phase(run_id, name, [sys.executable, str(ROOT / script), 'pending'], pending_key=field)
        if code:
            failed = True
            print(f'{name}: pending work unverified', file=sys.stderr)
    return int(failed)


def phase(run_id, name, command, *, pending_key=None):
    with file_lock(STATE): current(read(), run_id)
    if not command:
        raise ValueError("An explicit phase command is required")
    started = datetime.now(timezone.utc)
    try:
        # Warehouse has a 210s budget, followed by independent 180s notification
        # drains (three when outcomes are enabled). Keep the parent outside it.
        response = subprocess.run(command, capture_output=True, text=True,
                                  timeout=800 if name == "size-batch" else 300)
    except (subprocess.TimeoutExpired, OSError) as exc:
        response = subprocess.CompletedProcess(command, 124, json.dumps({"status": "blocked", "error_type": type(exc).__name__}), "")
    # Return API data to the agent, but store only task-state hashes and counts.
    sys.stdout.write(response.stdout)
    if response.stderr:
        print(f"Phase {name}: process error; exit {response.returncode}", file=sys.stderr)
        # Keep the actual bounded failure available to the executing agent. The
        # run ledger and Discord summary remain privacy-safe counts/enums only.
        sys.stderr.write(response.stderr[-8000:])
        if not response.stderr.endswith("\n"):
            sys.stderr.write("\n")
    try:
        data = json.loads(response.stdout)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}  # A read helper may return a list; it is not phase metadata.
    if pending_key:
        items = data.get(pending_key)
        if (response.returncode or data.get('status', 'ok') != 'ok' or not isinstance(items, list)
                or any(not isinstance(row, dict) or not all(row.get(k) for k in ('plan_id','thread_id','status'))
                       for row in items)):
            data = {'status': 'error'}
            response.returncode = response.returncode or 1
        else:
            data['status'] = 'ok'
    diagnostic = None
    if response.returncode or data.get('status') in {'partial', 'blocked', 'error'}:
        # Keep bounded evidence off the privacy-safe ledger and Discord output.
        # Scrub credential-shaped values. Never persist command/env arguments.
        detail = ('STDERR\n' + response.stderr[-4000:] + '\nSTDOUT\n' + response.stdout[-4000:])[-8200:]
        detail = re.sub(r'(?i)(bearer\s+)[^\s]+', r'\1[redacted]', detail)
        detail = re.sub(r'(?i)((?:access_token|refresh_token|client_secret|api_key|authorization)[\"\s:=]+)[^\s,\"\}]+', r'\1[redacted]', detail)
        diagnostic = DIAGNOSTICS / run_id / (re.sub(r'[^a-zA-Z0-9_.-]', '_', name) + '.json')
        atomic_json(diagnostic, {'phase': name, 'recorded_at': now_iso(), 'exit_code': response.returncode, 'detail': detail})
        diagnostic.chmod(0o600)
    with file_lock(STATE):
        state = read()
        run = current(state, run_id)
        run["phases"][name] = {"exit_code": response.returncode, "status": data.get("status", "unknown"),
            "duration_seconds": round((datetime.now(timezone.utc) - started).total_seconds(), 2), "finished_at": now_iso()}
        if pending_key and not response.returncode:
            run['phases'][name]['pending_count'] = len(data[pending_key])
        counts = data.get('failure_counts', {})
        if isinstance(counts, dict):
            safe_counts = {key: value for key, value in counts.items()
                           if key in FAILURE_COUNT_LABELS and type(value) is int and value > 0}
            if safe_counts:
                run['phases'][name]['failure_counts'] = safe_counts
        if diagnostic:
            run['phases'][name]['diagnostic_path'] = str(diagnostic)
        if response.returncode:
            run['phases'][name]['failure_kind'] = phase_failure_kind(name, response)
        if name == "size-priority":
            if data.get('coverage_complete') is True:
                run['priority_size_cases'] = [action_id(item['thread_id']) for item in data.get('candidates', [])]
            for item in data.get('candidates', []):
                run['open_cases'][action_id(item['thread_id'])] = item.get('review_reason') or 'unhandled'
        if name == "inbox":
            if data.get('coverage_complete') and 'inbox_thread_ids' in data:
                live = {action_id(tid) for tid in data['inbox_thread_ids'] + data.get('followup_thread_ids', [])}
                run['open_cases'] = {k: v for k, v in run['open_cases'].items() if k in live}
                run['reviews'] = {k: v for k, v in run['reviews'].items() if k in live}
                for field in ('scan_signatures', 'non_customer_reviews'):
                    run[field] = {k: v for k, v in run.get(field, {}).items() if k in live}
            for item in data.get("candidates", []) + data.get("review_queue", []):
                key = action_id(item['thread_id'])
                signature = non_customer_signature(item)
                run.setdefault('scan_signatures', {})[key] = signature
                if (signature and run['reviews'].get(key) == 'non_customer'
                        and run.get('non_customer_reviews', {}).get(key) == signature):
                    run['open_cases'].pop(key, None)
                    continue
                # Missing/changed context or a new guard must reopen work,
                # never inherit a prior non-customer classification by thread.
                run.setdefault('non_customer_reviews', {}).pop(key, None)
                if run['reviews'].get(key) == 'non_customer':
                    run['reviews'].pop(key, None)
                run['open_cases'][key] = item.get('review_reason') or 'unhandled'
            for item in data.get('pending_cases', []):
                key = action_id(item['thread_id'])
                if item.get('disposition') == 'waiting_customer' and not support_cases.customer_reminders_enabled():
                    # Older scans may still carry a reminder deadline. Do not
                    # resurrect removed chasers or hide genuinely changed cases.
                    item = {**item, 'overdue': False, 'needs_attention': False}
                if item.get('disposition') == 'blocked_dependency':
                    # A prior failed lookup is work to retry, not a completed
                    # review in this run. Require fresh resolution or evidence.
                    run['reviews'].pop(key, None)
                    run['open_cases'][key] = 'dependency_recheck_required'
                elif item.get('disposition') == 'recheck':
                    run['open_cases'][key] = 'case_changed'
                elif (item.get('disposition') == 'waiting_customer' and item.get('overdue') is True
                      and item.get('needs_attention') is True and item.get('awaiting_verified_clarification') is True
                      and data.get('coverage_complete') is True and 'inbox_thread_ids' in data
                      and run['open_cases'].get(key) in (None, 'unhandled')
                      and run['reviews'].get(key) not in ('filing_failed', 'needs_human_review', 'size_workflow_pending')
                      and not any(x.get('thread_id') == item['thread_id'] for x in data.get('review_queue', []))):
                    run['open_cases'].pop(key, None)
                    run['reviews'][key] = 'customer_reply_overdue'
                elif item.get('needs_attention'):
                    run['open_cases'].pop(key, None)
                    run['reviews'][key] = ('warehouse_followup_overdue'
                        if item.get('disposition') == 'waiting_warehouse' and item.get('overdue')
                        else 'needs_fact_check')
                else:
                    run['open_cases'].pop(key, None)
                    run['reviews'][key] = item['disposition']
            run["coverage_complete"] = data.get("coverage_complete") is True
        if name == 'recovery':
            for item in data.get('review_queue', []):
                run['open_cases'][action_id(item['thread_id'])] = 'workflow_reconciliation'
        if name == 'refund-recovery':
            for item in data.get('pending_refunds', []):
                if item.get('status') != 'confirmed':
                    run['open_cases'][action_id(item['thread_id'])] = 'refund_reconciliation'
        if name == "spam":
            run["spam_coverage_complete"] = data.get("coverage_complete") is True
        if data.get("thread_id"):
            key = action_id(data["thread_id"])
            if data.get("status") in {"sent", "filed_no_reply", 'resolved_without_reply'}:
                run["open_cases"].pop(key, None)
                run['reviews'].pop(key, None)
            if data.get('status') == 'sent_label_failed':
                run['open_cases'].pop(key, None)
                run['reviews'][key] = 'filing_failed'
            if data.get('status') == 'recorded' and data.get('disposition'):
                run['open_cases'].pop(key, None)
                run['reviews'][key] = ('warehouse_followup_overdue'
                    if data.get('disposition') == 'waiting_warehouse' and data.get('overdue')
                    else 'needs_fact_check' if data.get('needs_attention') else data['disposition'])
        if data.get('status') == 'resolved_case_archived':
            for tid in data.get('thread_ids', []):
                run['open_cases'].pop(action_id(tid), None)
                run['reviews'].pop(action_id(tid), None)
        save(state)
    return response.returncode


def mark_review(run_id, thread_id, reason):
    if reason not in {"needs_human_review", "needs_fact_check", "non_customer", "size_workflow_pending", "handled_by_size_workflow", "handled_by_related_thread", "resolved_without_reply"}:
        raise ValueError("Use a privacy-safe review reason enum")
    with file_lock(STATE):
        state = read()
        run = current(state, run_id)
        key = action_id(thread_id)
        if reason in {'needs_fact_check', 'needs_human_review'}:
            evidence = support_cases.read().get('cases', {}).get(key, {})
            allowed = {'exception'} if reason == 'needs_human_review' else {'blocked_dependency', 'exception', 'waiting_warehouse'}
            if (evidence.get('disposition') not in allowed
                    or evidence.get('recorded_at', '') < run['started_at']):
                raise RuntimeError('Unfinished fact checks are not an escalation. Complete the lookup or record a fresh evidence-backed case through case-env; otherwise leave the case open.')
        if reason == 'handled_by_related_thread':
            # A related reply is not filing. Keep the original Inbox copy
            # outstanding until file-resolved-env verifies its archive.
            run["open_cases"][key] = 'resolved_duplicate_unfiled'
        else:
            run["open_cases"].pop(key, None)
        run["reviews"][key] = reason
        run.setdefault('non_customer_reviews', {}).pop(key, None)
        if reason == 'non_customer' and run.get('scan_signatures', {}).get(key):
            run['non_customer_reviews'][key] = run['scan_signatures'][key]
        save(state)
    return {"status": "recorded", "reason": reason}


def finish(run_id):
    with file_lock(STATE):
        state = read()
        run = current(state, run_id)
        missing = sorted(required_for_run(run) - run["phases"].keys())
        errors = sum(v["exit_code"] != 0 or v.get("status") in {"partial", "blocked", "error"} for v in run["phases"].values())
        run["status"] = "partial" if errors or missing or run["open_cases"] or not run.get("coverage_complete") or not run.get("spam_coverage_complete") else "completed"
        if attention_reasons(run):
            run['status'] = 'partial'
        run["finished_at"] = now_iso()
        run["missing_phases"] = missing
        save(state)
        priority_unhandled = len(set(run.get('priority_size_cases', [])) & run['open_cases'].keys())
        return {"status": run["status"], "phase_errors": errors, "unhandled_cases": len(run["open_cases"]),
                "priority_size_unhandled": priority_unhandled,
                "review_cases": len(run["reviews"]), "missing_phases": missing}


def attention_reasons(run):
    """Internal partial/audit history is not itself a user-actionable escalation."""
    if not run:
        return ["scheduled_run_missing"]
    reasons = []
    if run.get("status") not in {"completed", "partial"}:
        reasons.append("scheduled_run_" + run.get("status", "unknown"))
    phases = run.get("phases", {})
    required = required_for_run(run)
    if required - phases.keys(): reasons.append("required_phase_missing")
    if any(phases.get(p, {}).get("exit_code") != 0 or phases.get(p, {}).get("status") in {"error", "partial", "blocked"}
           for p in required if p in phases):
        reasons.append("required_phase_failed")
    if not run.get("coverage_complete") or not run.get("spam_coverage_complete"):
        reasons.append("mail_coverage_incomplete")
    if run.get("open_cases"): reasons.append("unhandled_customer_work")
    if any(v in {"needs_human_review", "needs_fact_check", "size_workflow_pending"}
           for v in run.get("reviews", {}).values()):
        reasons.append("customer_case_escalated")
    if 'filing_failed' in run.get('reviews', {}).values():
        reasons.append('completed_reply_not_filed')
    if (support_cases.customer_reminders_enabled()
            and 'customer_reply_overdue' in run.get('reviews', {}).values()):
        reasons.append('customer_reply_overdue')
    if 'warehouse_followup_overdue' in run.get('reviews', {}).values():
        reasons.append('warehouse_followup_overdue')
    return reasons


def scheduled_slot(now):
    slots = [now.replace(hour=h, minute=0, second=0, microsecond=0) for h in SCHEDULE_HOURS]
    slots += [(now - timedelta(days=1)).replace(hour=SCHEDULE_HOURS[-1], minute=0, second=0, microsecond=0)]
    return max(t for t in slots if t <= now)


def run_health(run_id=None, *, now=None):
    now = now or datetime.now(AWST)
    records = read()['runs']
    if run_id:
        runs = [r for r in records if r['id'] == run_id]
        # An explicit completed run belongs to its own slot, even before the
        # scheduler's twenty-minute grace period has elapsed.
        slot = scheduled_slot(datetime.fromisoformat(runs[-1]['started_at']).astimezone(AWST)) if runs else scheduled_slot(now)
    else:
        slot = scheduled_slot(now - timedelta(minutes=20))
        # A later same-slot recovery supersedes the failed run. Never resurrect
        # old unfinished work after a verified recovery has completed.
        runs = [r for r in records if slot <= datetime.fromisoformat(r['started_at']).astimezone(AWST) <= now
                and scheduled_slot(datetime.fromisoformat(r['started_at']).astimezone(AWST)) == slot]
    run = runs[-1] if runs else None
    return run, slot, attention_reasons(run)


def report(run_id=None, *, now=None):
    """Deterministic, privacy-safe escalation text; no model or channel sends."""
    run, slot, reasons = run_health(run_id, now=now)
    visible_reasons = list(reasons)
    # Certificate metadata can remain internal; lost mail coverage cannot.
    # Every unresolved operational consequence is reportable, regardless of
    # which transport failed. This replaces certificate-based suppression.
    messages = []
    if any(r.startswith('scheduled_run_') for r in visible_reasons):
        messages.append('The support run did not complete. Replies and coverage are unverified; investigate and resume the run.')
    phases = run.get('phases', {}) if run else {}
    if 'required_phase_missing' in visible_reasons:
        missing = ', '.join(PHASE_LABELS[p] for p in sorted(required_for_run(run) - phases.keys()))
        messages.append(f'No execution recorded for required checks: {missing}. Run the missing checks; their coverage is unverified.')
    if 'required_phase_failed' in visible_reasons:
        for name in sorted(required_for_run(run) & phases.keys()):
            phase_data = phases[name]
            if phase_data.get('exit_code') == 0 and phase_data.get('status') not in {'error', 'partial', 'blocked'}:
                continue
            if name == 'warehouse-addresses' and phase_data.get('failure_kind') in ADDRESS_BROWSER_ALERTS:
                reason = ADDRESS_BROWSER_ALERTS[phase_data['failure_kind']]
                messages.append(f'Required check failed: {PHASE_LABELS[name]}. {reason} Reconnect the support browser and rerun the scan.')
                continue
            counts = phase_data.get('failure_counts', {})
            detail = '; '.join(f'{counts[key]} {labels[0 if counts[key] == 1 else 1]}' for key, labels in FAILURE_COUNT_LABELS.items()
                               if isinstance(counts, dict) and type(counts.get(key)) is int and counts[key] > 0)
            messages.append(f'Required check failed: {PHASE_LABELS[name]}. '
                            + (detail + '. ' if detail else '')
                            + 'Inspect the retained diagnostic, repair and rerun this check. Pending work is not complete.')
    if 'mail_coverage_incomplete' in visible_reasons:
        messages.append('Inbox or Spam coverage is incomplete. Some enquiries may be missed; complete the scan before closing the run.')
    if 'unhandled_customer_work' in visible_reasons:
        messages.append(f"{len(run.get('open_cases', {}))} enquiries remain unaccounted for. Replies/actions are unfinished; resume those Inbox cases.")
        priority_unhandled = len(set(run.get('priority_size_cases', [])) & run.get('open_cases', {}).keys())
        if priority_unhandled:
            messages.append(f'{priority_unhandled} size-change enquiry(s) from the priority scan remain unhandled. Complete the verified order action or record the exact blocker.')
    if 'customer_case_escalated' in visible_reasons:
        count = sum(v in {'needs_human_review', 'needs_fact_check', 'size_workflow_pending'} for v in run.get('reviews', {}).values())
        messages.append(f'{count} support cases require review. A decision, verified fact or blocked action is outstanding; review the flagged Inbox cases.')
    if 'customer_reply_overdue' in visible_reasons:
        count = sum(v == 'customer_reply_overdue' for v in run['reviews'].values())
        messages.append(f'{count} customer replies are overdue. Check reminder history and current correspondence. Keep unresolved cases visible.')
    if 'completed_reply_not_filed' in visible_reasons:
        messages.append('A verified reply could not be filed. Repair and verify Inbox labels without sending another email.')
    if 'warehouse_followup_overdue' in visible_reasons:
        count = sum(v == 'warehouse_followup_overdue' for v in run.get('reviews', {}).values())
        messages.append(f'{count} warehouse follow-up(s) are overdue. Read the verified warehouse response and complete the outstanding investigation; do not repeat the original question or acknowledgement.')
    label = slot.strftime('%I:%M %p').lstrip('0').lower()
    return {'status': run['status'] if run else 'missing', 'scheduled_awst': slot.isoformat(),
            'escalations': reasons, 'reportable_escalations': visible_reasons,
            'notify': f'Email escalations · {label} AWST\n' + '\n'.join('- ' + m for m in messages) if messages else ''}


def check(run_id=None):
    result = report(run_id)
    reasons = result['escalations']
    result.pop('notify')
    # Certificate metadata is internal; actual coverage failures remain visible.
    if reasons:
        print("Support pipeline needs attention: " + json.dumps(result))
        return 1
    return 0  # Successful health checks are intentionally silent.


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    subs = parser.add_subparsers(dest="action", required=True)
    subs.add_parser("begin")
    p = subs.add_parser('pending', help='Read the gift-card, email-correction and refund queues as distinct phases')
    p.add_argument('--run-id', required=True)
    check_parser = subs.add_parser("check")
    check_parser.add_argument("--run-id")
    report_parser = subs.add_parser('report')
    report_parser.add_argument('--run-id')
    report_parser.add_argument('--text', action='store_true', help='Native cron command output; no plugin tool runtime required')
    subs.add_parser("certificate")
    p = subs.add_parser("phase")
    p.add_argument("--run-id", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("command", nargs=argparse.REMAINDER)
    p = subs.add_parser("review")
    p.add_argument("--run-id", required=True)
    p.add_argument("--thread-id", required=True)
    p.add_argument("--reason", required=True)
    p = subs.add_parser("finish")
    p.add_argument("--run-id", required=True)
    args = parser.parse_args()
    if args.action == 'report':
        try:
            result = report(args.run_id)
            if args.text:
                if result['notify']:
                    print(result['notify'])
            else:
                print(json.dumps(result))
        except Exception:
            if not args.text:
                raise
            print('Email reporting failed. Support completion is unverified; inspect the report ledger and recover the check.', file=sys.stderr)
            raise SystemExit(1)
        raise SystemExit(0)
    if args.action == "check": raise SystemExit(check(args.run_id))
    if args.action == "pending": raise SystemExit(pending(args.run_id))
    if args.action == "phase":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        raise SystemExit(phase(args.run_id, args.name, command))
    result = begin() if args.action == "begin" else certificate_health() if args.action == "certificate" else (
        mark_review(args.run_id, args.thread_id, args.reason) if args.action == "review" else finish(args.run_id))
    print(json.dumps(result, indent=2))
    raise SystemExit(1 if result.get("status") == "partial" else 0)
