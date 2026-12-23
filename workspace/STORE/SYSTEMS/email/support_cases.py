"""Durable waiting/exception state. It never substitutes for Gmail/order verification."""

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
from datetime import datetime, timezone
from pathlib import Path
from support_runtime import (action_id, atomic_json, file_lock, now_iso,
                             customer_reminders_enabled as _customer_reminders_enabled)

STATE = Path(__file__).resolve().parent / 'support-case-state.json'
DISPOSITIONS = {'waiting_customer', 'waiting_warehouse', 'waiting_tracking', 'blocked_dependency', 'exception'}
EXCEPTIONS = {'injury_compensation', 'identity_dispute', 'quantity_conflict', 'policy_exception', 'human_draft', 'angry_refund'}


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'cases': {}}


def customer_reminders_enabled():
    return _customer_reminders_enabled(STATE.with_name('support-customer-reminders.json'))


def record(payload):
    disposition = payload.get('disposition')
    if disposition not in DISPOSITIONS:
        raise ValueError('Use a defined waiting, dependency or exception disposition')
    for key in ('thread_id', 'message_id', 'customer_context_fingerprint', 'blocking_reason', 'next_action'):
        if not isinstance(payload.get(key), str) or not payload[key].strip():
            raise ValueError(f'{key} is required')
    if disposition == 'exception' and payload['blocking_reason'] not in EXCEPTIONS:
        raise ValueError('Use an explicit exception reason')
    if disposition == 'waiting_tracking' and not payload.get('tracking_reply_message_id'):
        raise ValueError('Tracking follow-through requires a verified Sent reply identity')
    if disposition == 'blocked_dependency':
        attempt = payload.get('dependency_attempt')
        if not isinstance(attempt, dict) or any(not isinstance(attempt.get(k), str) or not attempt[k].strip()
                for k in ('operation', 'failure', 'recovery', 'checked_at')):
            raise ValueError('blocked_dependency requires an actual dependency_attempt: operation, failure, recovery, checked_at; unfinished lookups are not blockers')
        checked = datetime.fromisoformat(attempt['checked_at'].replace('Z', '+00:00'))
        if checked.tzinfo is None or not 0 <= (datetime.now(timezone.utc) - checked).total_seconds() <= 1200:
            raise ValueError('Dependency failure evidence must be from the current run (within 20 minutes)')
    due = payload.get('due_at')
    if disposition == 'waiting_customer' and not customer_reminders_enabled():
        due = None  # Await new correspondence, not an automatic reminder deadline.
    if due:
        parsed = datetime.fromisoformat(due.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            raise ValueError('due_at requires a timezone')
    if disposition == 'waiting_warehouse' and not due:
        raise ValueError('Warehouse waiting requires an urgency deadline')
    # Keep the full reason internal; Discord reports must still redact customer data.
    with file_lock(STATE):
        state = read()
        key = action_id(payload['thread_id'])
        previous = state['cases'].get(key, {})
        if previous.get('blocking_reason') == 'angry_refund' and payload['blocking_reason'] != 'angry_refund':
            raise RuntimeError('Owner-held angry refund case cannot be replaced by routine waiting state')
        entry = {k: payload[k] for k in ('thread_id', 'message_id', 'customer_context_fingerprint',
                                        'disposition', 'blocking_reason', 'next_action')}
        entry.update(due_at=due, recorded_at=now_iso())
        if disposition == 'waiting_customer' and payload.get('clarification_message_id'):
            entry['clarification_message_id'] = payload['clarification_message_id']
            # Reminder evidence belongs to the unanswered question, not this run.
            # Never erase it when routine monitoring refreshes the same case.
            root = previous.get('original_clarification_message_id')
            if root and entry['clarification_message_id'] == root and previous.get('reminder_count'):
                raise RuntimeError('Cannot reset a question behind verified customer reminders')
            if entry['clarification_message_id'] == previous.get('clarification_message_id'):
                for field in ('original_clarification_message_id', 'reminder_count',
                              'reminder_message_ids', 'last_reminder_at', 'reminders_exhausted'):
                    if field in previous:
                        entry[field] = previous[field]
            for field in ('original_clarification_message_id', 'reminder_count',
                          'reminder_message_ids', 'last_reminder_at', 'reminders_exhausted'):
                if field in payload:
                    entry[field] = payload[field]
        if disposition == 'waiting_tracking':
            entry['tracking_reply_message_id'] = payload['tracking_reply_message_id']
            event_key = payload.get('tracking_event_key') or (previous.get('tracking_event_key')
                if previous.get('tracking_reply_message_id') == payload['tracking_reply_message_id'] else None)
            if event_key:
                entry['tracking_event_key'] = event_key
        if disposition == 'blocked_dependency':
            entry['dependency_attempt'] = dict(attempt)
        state['cases'][key] = entry
        atomic_json(STATE, state)
    return {'status': 'recorded', 'thread_id': payload['thread_id'], **view(entry, payload['customer_context_fingerprint'])}


def view(entry, context_fingerprint):
    if entry['customer_context_fingerprint'] != context_fingerprint and entry['blocking_reason'] != 'angry_refund':
        if entry.get('disposition') == 'waiting_tracking':
            return {'disposition': 'recheck', 'needs_attention': False, 'reason': 'case_changed',
                    'blocking_reason': entry['blocking_reason'], 'next_action': entry['next_action'],
                    'tracking_reply_message_id': entry['tracking_reply_message_id']}
        return {'disposition': 'recheck', 'needs_attention': False, 'reason': 'case_changed'}
    reminders_enabled = entry['disposition'] != 'waiting_customer' or customer_reminders_enabled()
    due = entry.get('due_at') if reminders_enabled else None
    overdue = bool(due and datetime.fromisoformat(due.replace('Z', '+00:00')) <= datetime.now(timezone.utc))
    return {'disposition': entry['disposition'], 'blocking_reason': entry['blocking_reason'],
            **({'tracking_reply_message_id': entry['tracking_reply_message_id']}
               if entry.get('tracking_reply_message_id') else {}),
            'next_action': (entry['next_action'] if reminders_enabled else
                'Await new customer correspondence, then complete the original authorised action. '
                'Do not send automatic follow-up reminders.'), 'overdue': overdue,
            'needs_attention': overdue or (reminders_enabled and entry.get('reminders_exhausted', False))
                or entry['disposition'] in {'exception', 'blocked_dependency'}}


def pending_views():
    return list(read()['cases'].values())


def release_standard_return(thread_id, message_id, context_fingerprint):
    """Called only after live, protected exact-message return reclassification."""
    with file_lock(STATE):
        state = read()
        key = action_id(thread_id)
        entry = state['cases'].get(key)
        if not entry:
            return {'status': 'no_hold', 'thread_id': thread_id}
        if (entry.get('blocking_reason') != 'angry_refund' or
                entry.get('message_id') != message_id or
                entry.get('customer_context_fingerprint') != context_fingerprint):
            raise RuntimeError('Changed or unrelated owner hold cannot be released as a standard return')
        state['cases'].pop(key)
        atomic_json(STATE, state)
    return {'status': 'standard_return_reclassified', 'thread_id': thread_id, 'message_id': message_id}


def release_resolved_owner_refund(record):
    """Resolve only the old approved decision, not a later customer request."""
    if (record.get('mode') != 'owner_approved_adjustment' or record.get('status') != 'confirmed'
            or record.get('payment_status') not in {'SUCCESS', 'PENDING'}
            or not record.get('confirmation_message_id')):
        raise RuntimeError('Verified owner refund and Sent confirmation required')
    with file_lock(STATE):
        state = read()
        key = action_id(record['thread_id'])
        previous = state['cases'].get(key, {})
        if previous.get('blocking_reason') != 'angry_refund':
            return
        if any(previous.get(k) != record.get(k) for k in ('message_id', 'customer_context_fingerprint')):
            raise RuntimeError('A newer or unrelated owner decision must remain held')
        state['cases'].pop(key)
        atomic_json(STATE, state)


def owner_refund_followthrough(record, current_fingerprint):
    """Only the verified owner-adjustment executor settles its exact old hold."""
    if (record.get('mode') != 'owner_approved_adjustment' or record.get('status') != 'confirmed'
            or record.get('payment_status') not in {'SUCCESS', 'PENDING'}
            or not record.get('confirmation_message_id') or not current_fingerprint):
        raise RuntimeError('Verified owner refund and Sent confirmation required')
    with file_lock(STATE):
        state = read()
        key = action_id(record['thread_id'])
        previous = state['cases'].get(key, {})
        if previous.get('blocking_reason') == 'angry_refund' and any(
                previous.get(k) != record.get(k) for k in ('message_id', 'customer_context_fingerprint')):
            raise RuntimeError('Changed or unrelated owner hold cannot be settled by this refund')
        state['cases'][key] = {
            'thread_id': record['thread_id'], 'message_id': record['message_id'],
            'customer_context_fingerprint': current_fingerprint,
            'disposition': 'waiting_tracking', 'blocking_reason': 'delivery_update_promised',
            'next_action': 'The exact owner-approved refund adjustment and apology are verified. '
                'Reconcile pending settlement through the same refund journal only; no new payment. '
                'Monitor tracking silently; act on delivery issues, not routine scans. '
                'The delivery issue remains open; the earlier refund decision is complete.',
            'tracking_reply_message_id': record['confirmation_message_id'],
            'owner_resolution_message_id': record['message_id'],
            'due_at': None, 'recorded_at': now_iso()}
        if record.get('preview', {}).get('remedy') == 'owner_fixed_adjustment':
            state['cases'][key]['next_action'] = (
                'The exact owner-approved bundle correction handoff, refund and customer email are verified. '
                'Check the exact-order warehouse history next scheduled run for confirmation of the full corrected '
                'physical allocation and any new consignment. Original Shopify fulfilled lines remain unchanged; '
                'original-parcel tracking alone does not prove the corrected quantity was sent. '
                'Reconcile pending settlement through the existing refund journal only; never repeat payment, '
                'warehouse correction or confirmation. Keep follow-through open until corrected fulfilment is verified.')
        atomic_json(STATE, state)
    return {'status': 'waiting_tracking', 'thread_id': record['thread_id']}


def close(thread_id, *, outside_inbox=False):
    with file_lock(STATE):
        state = read()
        if state['cases'].get(action_id(thread_id), {}).get('blocking_reason') == 'angry_refund' and not outside_inbox:
            return
        if state['cases'].pop(action_id(thread_id), None) is not None:
            atomic_json(STATE, state)
