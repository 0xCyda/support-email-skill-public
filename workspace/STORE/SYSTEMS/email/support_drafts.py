"""Provenance for automation-created drafts. Never adopt historical/unowned drafts."""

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
import base64
import json
from pathlib import Path
from support_runtime import action_id, atomic_json, file_lock, now_iso

STATE = Path(__file__).resolve().parent / 'support-draft-ownership.json'


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'drafts': {}}


def snapshot(service, draft_id, *, validate_raw=None):
    draft = service.users().drafts().get(userId='me', id=draft_id, format='raw').execute()
    message = draft['message']
    raw = base64.urlsafe_b64decode(message['raw'] + '=' * (-len(message['raw']) % 4))
    if validate_raw:
        validate_raw(raw)
    return {'draft_id': draft_id, 'message_id': message['id'], 'thread_id': message['threadId'],
            'digest': action_id(raw.hex())}


def remember(service, draft_id, parent_id, blocker):
    record = snapshot(service, draft_id)
    record.update(parent_id=parent_id, blocker=blocker, created_at=now_iso())
    with file_lock(STATE):
        state = read()
        state['drafts'][draft_id] = record
        atomic_json(STATE, state)


def owned(service, messages, parent_id):
    drafts = [m for m in messages if 'DRAFT' in m.get('labelIds', [])]
    if not drafts:
        return None
    if len(drafts) != 1:
        raise RuntimeError('Multiple drafts require human review')
    records = [r for r in read()['drafts'].values() if r['message_id'] == drafts[0]['id']]
    if len(records) != 1 or records[0]['parent_id'] != parent_id:
        raise RuntimeError('Unowned or stale draft requires human review')
    record = records[0]
    current = snapshot(service, record['draft_id'])
    if any(current[k] != record[k] for k in current):
        raise RuntimeError('Human-edited draft requires review')
    return record


def assert_unchanged(service, record, *, validate_raw=None):
    if snapshot(service, record['draft_id'], validate_raw=validate_raw) != {k: record[k] for k in ('draft_id', 'message_id', 'thread_id', 'digest')}:
        raise RuntimeError('Draft changed before sending; preserve human edits')
