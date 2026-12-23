"""Choose the minimum safe recovery scope. Never infer coverage from scheduler success."""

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
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
HEALTH = ROOT / 'support-run-health.json'
RECEIPTS = ROOT.parents[2] / 'logs/email-support'
COMMANDS = {
    'warehouse-inquiries': ['warehouse-inquiry-check.py'],
    'warehouse-addresses': ['warehouse-address-requests.py', 'scan'],
}

WAREHOUSE_READS = frozenset(COMMANDS)
PENDING_READS = {
    'gift-card-recovery': ('support-gift-card-workflow.py', 'pending'),
    'email-change-recovery': ('support-email-workflow.py', 'pending'),
    'refund-recovery': ('support-refund-workflow.py', 'pending_refunds'),
}
REQUIRED = WAREHOUSE_READS | {'recovery', 'refund-recovery', 'spam', 'inbox', 'size-batch', 'size-priority'}
ACCOUNTED = frozenset({'non_customer', 'waiting_tracking', 'waiting_customer', 'waiting_warehouse',
                       'handled_by_size_workflow', 'resolved_without_reply', 'customer_reply_overdue'})


def recovery_plan(run):
    """Default to the complete guarded workflow for incomplete or ambiguous records."""
    full = {'mode': 'full'}
    if (not run or run.get('status') != 'partial' or run.get('retry_contract') != 1
            or not re.fullmatch('[0-9a-f]{32}', run.get('id', '')) or not run.get('finished_at')):
        return full
    if (run.get('coverage_complete') is not True or run.get('spam_coverage_complete') is not True
            or run.get('open_cases') != {} or run.get('missing_phases') != []
            or set(run.get('required_phases', [])) != REQUIRED
            or not isinstance(run.get('reviews'), dict)
            or not set(run['reviews'].values()).issubset(ACCOUNTED)):
        return full
    phases = run.get('phases', {})
    if not REQUIRED.issubset(phases) or any(phases.get(k, {}).get('pending_count') != 0 for k in PENDING_READS):
        return full
    failed = set()
    for name, result in phases.items():
        if type(result.get('exit_code')) is not int or not result.get('status'):
            return full
        if result.get('exit_code') != 0 or result.get('status') in {'partial', 'blocked', 'error'}:
            failed.add(name)
        elif name in REQUIRED or name in PENDING_READS:
            if result.get('status') not in {'ok', 'completed'} or result.get('failure_counts'):
                return full
        elif result['status'] not in {'ok', 'completed', 'sent', 'recorded', 'verified', 'checked',
                                      'resolved_without_reply', 'filed_no_reply', 'resolved_case_archived',
                                      'completed_reply_archived', 'sent_lookup_complete', 'moved_to_spam',
                                      'customer_question_filed'}:
            return full
    if failed - WAREHOUSE_READS:
        return full
    if failed:
        return {'mode': 'warehouse', 'phases': sorted(failed)}
    if 'customer_reply_overdue' in run['reviews'].values():
        return {'mode': 'waiting'}
    return full


def classify_read(name, data):
    """Only affirmative, complete evidence can end an isolated read retry."""
    if not isinstance(data, dict):
        return 'partial'
    if name == 'warehouse-addresses':
        if data.get('candidates') or data.get('customer_replies'):
            return 'review'
        if (data.get('status') != 'ok' or data.get('coverage_complete') is not True or data.get('cleanup_verified') is not True
                or not all(isinstance(data.get(k), list) for k in ('candidates', 'customer_replies'))):
            return 'partial'
        return 'verified'
    if name != 'warehouse-inquiries' or data.get('sends') != 0:
        return 'partial'
    if (any(c.get('status') == 'context_changed_recheck' for c in data.get('contexts', []))
            or any(i.get('anchor_visible') is True and i.get('incoming_after_question')
                   for i in data.get('requests', []))):
        return 'review'
    if data.get('status') != 'ok' or data.get('failure_counts'):
        return 'partial'
    if data.get('pending') == 0 and not data.get('requests'):
        return 'verified'
    items = data.get('requests')
    if (data.get('cleanup_verified') is not True or not isinstance(items, list)
            or not items or len(items) != data.get('pending')
            or any(i.get('anchor_visible') is not True for i in items)):
        return 'partial'
    if any(i.get('status') != 'waiting_no_reply' or i.get('incoming_after_question') != [] for i in items):
        return 'review'
    return 'verified'


def retry_warehouse(run_id):
    """Recheck failed readers only. Never send or change a closed run's coverage."""
    from support_runtime import atomic_json, file_lock, now_iso
    with file_lock(HEALTH):
        runs = json.loads(HEALTH.read_text())['runs']
        run = runs[-1]
        plan = recovery_plan(run)
        if (run['id'] != run_id or plan['mode'] != 'warehouse'
                or any(r.get('status') == 'running' for r in runs)):
            raise RuntimeError('Stale, overlapping or ineligible warehouse recovery')
        delay = json.loads((ROOT.parents[2] / 'config/email/retries.json').read_text())['delay_seconds']
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(run['finished_at'])).total_seconds()
        if age < delay:
            raise RuntimeError('Warehouse retry is not due')
        path = RECEIPTS / run_id / 'warehouse-retry.json'
        if path.exists():
            raise RuntimeError('This warehouse retry was already attempted')
        result = {'status': 'running', 'started_at': now_iso(), 'phases': {},
                  'awaiting_customer': sum(v == 'customer_reply_overdue' for v in run['reviews'].values())}
        atomic_json(path, result)
        for phase in plan['phases']:
            script, *args = COMMANDS[phase]
            try:
                response = subprocess.run([sys.executable, str(ROOT / script), *args],
                                          capture_output=True, text=True, timeout=300)
                outcome = classify_read(phase, json.loads(response.stdout))
                if response.returncode and outcome == 'verified':
                    outcome = 'partial'
            except (OSError, subprocess.TimeoutExpired, ValueError, TypeError, AttributeError):
                outcome = 'partial'
            result['phases'][phase] = outcome
            atomic_json(path, result)
        states = set(result['phases'].values())
        result.update(status='review' if 'review' in states else 'partial' if 'partial' in states else 'verified',
                      finished_at=now_iso())
        atomic_json(path, result)
        return result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--retry-warehouse', required=True, metavar='SOURCE_RUN_ID')
    result = retry_warehouse(parser.parse_args().retry_warehouse)
    print(json.dumps(result))
    sys.exit(0 if result['status'] == 'verified' else 1)
