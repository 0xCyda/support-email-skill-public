"""Complete-scope acquisition and explicit all-candidate review gate."""
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import uuid

from public_support import REPO, settings
from support_public import gmail
from support_public.state import atomic_json, lock

HOURS = [0, 3, 6, 9, 12, 15, 18, 21]
CRON = '0 0,3,6,9,12,15,18,21 * * *'


def validate_scan_scope(config):
    queries = config['gmail'].get('scan_queries')
    if not isinstance(queries, list) or len(queries) < 2 or any(not isinstance(q, str) for q in queries):
        raise ValueError('scan_queries must include the full Inbox and Spam scopes')
    if 'in:inbox' not in queries or 'in:spam' not in queries:
        raise ValueError('Full in:inbox and in:spam queries are required; no unread-only or time-window replacement')
    if config['schedule'].get('full_scan_required') is not True:
        raise ValueError('Partial scans are not supported')
    if config['schedule']['cron'] != CRON:
        raise ValueError('Public scan schedule must be 12, 3, 6 and 9, AM and PM')
    return queries


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def acquire(client, config, state_dir, *, preflight=None):
    """Complete a stable acquisition or fail. No max-pages/max-threads shortcuts."""
    state_dir = Path(state_dir)
    run_id = uuid.uuid4().hex
    with lock(state_dir / 'scan.lock'):
        atomic_json(state_dir / 'status.json', {'run_id': run_id, 'status': 'running', 'started_at': now()})
        try:
            queries = validate_scan_scope(config)
            if preflight:
                preflight()
            if client is None:
                client = gmail.service()
            # New inbound during acquisition invalidates the pass. Retry the full
            # scope, not just the remainder. A persistently changing mailbox fails
            # visibly rather than claiming snapshot completeness.
            for _ in range(3):
                before = client.users().getProfile(userId='me').execute(num_retries=2)['historyId']
                scopes = {query: sorted(gmail.list_all(client, query)) for query in queries}
                ids = sorted({item for values in scopes.values() for item in values})
                threads = {tid: gmail.fetch_thread(client, tid) for tid in ids}
                after = client.users().getProfile(userId='me').execute(num_retries=2)['historyId']
                if before == after:
                    break
            else:
                raise RuntimeError('Mailbox changed during every full acquisition; retry a full scan, never publish partial coverage')
            snapshot = {'version': 1, 'run_id': run_id, 'acquired_at': now(),
                        'status': 'acquisition_complete_review_required', 'history_id': after,
                        'scope': scopes, 'threads': threads,
                        'required_integrations': (['warehouse'] if config.get('warehouse', {}).get('enabled') else []) +
                            (['shopify_claude'] if config['shopify']['mode'] == 'claude_connector' else [])}
            digest = hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()
            snapshot['snapshot_sha256'] = digest
            atomic_json(state_dir / 'scan.json', snapshot)
            status = {'run_id': run_id, 'status': snapshot['status'], 'candidate_threads': len(ids),
                      'queries_completed': len(queries), 'completed_at': now()}
            atomic_json(state_dir / 'status.json', status)
            return status
        except Exception as exc:
            atomic_json(state_dir / 'status.json', {'run_id': run_id, 'status': 'failed',
                        'completed_at': now(), 'error_type': type(exc).__name__,
                        'reason': 'Full-scope acquisition did not complete; no partial scan is accepted'})
            raise


DISPOSITIONS = {'actioned', 'waiting_customer', 'waiting_warehouse', 'owner_review', 'security_hold', 'not_support'}


def finalize(state_dir, decisions):
    state_dir = Path(state_dir)
    with lock(state_dir / 'scan.lock'):
        status = json.loads((state_dir / 'status.json').read_text())
        snapshot = json.loads((state_dir / 'scan.json').read_text())
        if status['status'] != 'acquisition_complete_review_required' or status['run_id'] != snapshot['run_id']:
            raise RuntimeError('Only the current fully acquired run can be finalised')
        saved_digest = snapshot['snapshot_sha256']
        check = {k: v for k, v in snapshot.items() if k != 'snapshot_sha256'}
        if hashlib.sha256(json.dumps(check, sort_keys=True).encode()).hexdigest() != saved_digest:
            raise RuntimeError('Snapshot changed after acquisition')
        if decisions.get('run_id') != snapshot['run_id'] or decisions.get('snapshot_sha256') != saved_digest:
            raise RuntimeError('Decisions must bind to this exact scan')
        reviewed = decisions.get('threads', {})
        if not isinstance(reviewed, dict) or set(reviewed) != set(snapshot['threads']):
            raise RuntimeError('Every candidate needs a disposition; extra, missing or skipped candidates are not accepted')
        for value in reviewed.values():
            if not isinstance(value, dict) or value.get('disposition') not in DISPOSITIONS or not str(value.get('evidence', '')).strip():
                raise ValueError('Each disposition needs verified action evidence or an exact hold reason')
        for integration in snapshot.get('required_integrations', []):
            evidence = decisions.get('integrations', {}).get(integration, {})
            if evidence.get('status') != 'verified' or not str(evidence.get('evidence', '')).strip():
                raise RuntimeError('Required integration was not fully verified: ' + integration)
        atomic_json(state_dir / 'review.json', decisions)
        status.update(status='review_complete', reviewed_threads=len(reviewed), completed_at=now())
        atomic_json(state_dir / 'status.json', status)
        return status
