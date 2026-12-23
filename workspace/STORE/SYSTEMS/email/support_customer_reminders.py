"""Legacy question-bound reminder journal. Live reminders removed 22 December.

The mailbox's durable enabled:false policy blocks planning and execution,
including old frozen plans. Retain all historical sends for reconciliation.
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
import base64
import importlib.util
import json
import os
import re
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path
from zoneinfo import ZoneInfo

from support_runtime import (action_id, atomic_json, file_lock, now_iso, send_verified,
                             thread_lock, customer_reminders_enabled,
                             assert_customer_reminders_enabled)
import support_cases

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'support-customer-reminders.json'
AWST = ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))
spec = importlib.util.spec_from_file_location('reminder_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'actions': {}}


def save(record):
    with file_lock(STATE):
        state = read()
        state['actions'][record['plan_id']] = record
        atomic_json(STATE, state)


def business_due(start, days):
    due = start.astimezone(AWST)
    for _ in range(days):
        due += timedelta(days=1)
        while due.weekday() >= 5:
            due += timedelta(days=1)
    return due.isoformat()


def case_identity(case):
    return action_id({k: case.get(k) for k in (
        'thread_id', 'message_id', 'disposition', 'blocking_reason',
        'clarification_message_id', 'original_clarification_message_id',
        'reminder_message_ids', 'reminder_count', 'due_at')})


def sent_to(message, address):
    h = support.header_map(message)
    return (support.from_support(message) and 'SENT' in message.get('labelIds', [])
            and not set(message.get('labelIds', [])).intersection({'TRASH', 'SPAM', 'DRAFT'})
            and not support.is_automated(h)
            and [a.lower() for _, a in getaddresses([h.get('to', '')])] == [address]
            and not h.get('cc') and not h.get('bcc'))


def validate(service, payload):
    assert_customer_reminders_enabled(STATE)
    tid = payload['thread_id']
    support.support_protection.assert_thread_actionable(service, tid, 'send')
    case = support_cases.read()['cases'].get(action_id(tid), {})
    if (case.get('disposition') != 'waiting_customer'
            or case.get('message_id') != payload.get('message_id')
            or case.get('clarification_message_id') != payload.get('clarification_message_id')
            or not case.get('due_at') or case.get('reminders_exhausted')
            or case.get('blocking_reason', '').startswith('superseded_')):
        raise RuntimeError('Exact active waiting question and due date required')
    due = datetime.fromisoformat(case['due_at'])
    if due.tzinfo is None or due > datetime.now(timezone.utc):
        raise RuntimeError('Customer reminder is not due')
    previous = case.get('reminder_message_ids', [])
    count = case.get('reminder_count', 0)
    if count != len(previous) or count >= 2:
        raise RuntimeError('Two-reminder limit or inconsistent reminder history')
    if payload.get('same_question_still_unanswered_reviewed') is not True:
        raise ValueError('Review the current full history and outstanding action first')
    messages = support.thread_messages(service, tid)
    if any(support.is_draft(m) for m in messages):
        raise RuntimeError('Preserve existing drafts; do not send a reminder')
    parent = next((m for m in messages if m['id'] == case['message_id']), None)
    if not parent or support.from_support(parent):
        raise RuntimeError('Original inbound question context unavailable')
    address = support.customer_identity(parent)
    if not address:
        raise RuntimeError('Unresolved customer identity')
    root_id = case.get('original_clarification_message_id') or case['clarification_message_id']
    question = next((m for m in messages if m['id'] == root_id), None)
    if (not question or not sent_to(question, address)
            or support.message_timestamp(question) <= support.message_timestamp(parent)
            or not support.requests_customer_information(question)):
        raise RuntimeError('Retained Sent question to the exact customer required')
    expected = [root_id, *previous]
    later = [m for m in messages if not support.is_draft(m)
             and support.message_timestamp(m) > support.message_timestamp(parent)
             and not (support.from_support(m) and support.is_automated(support.header_map(m)))]
    if [m['id'] for m in later] != expected or any(not sent_to(m, address) for m in later):
        raise RuntimeError('Customer answered or thread changed; review instead of reminding')
    if case['clarification_message_id'] != expected[-1]:
        raise RuntimeError('Latest unanswered question does not match reminder history')
    context = support.customer_context(service, address, {tid: messages})
    if (context.get('complete') is not True or not context.get('fingerprint')
            or context['fingerprint'] != payload.get('customer_context_fingerprint')):
        raise RuntimeError('Fresh complete cross-thread review required')
    for thread in context.get('threads', []):
        if thread.get('earlier_messages_omitted') or any(
                m.get('is_draft') or m.get('body_truncated') or m.get('intent_truncated')
                or m.get('content_security', {}).get('requires_review') for m in thread['messages']):
            raise RuntimeError('Incomplete, drafted or security-held related history needs review')
    # Caller reviews other threads, but cannot ignore a newer inbound answer or
    # substantive support send since this question. Re-plan only after resolving it.
    if any(m['internal_date_ms'] > support.message_timestamp(later[-1])
           for t in context.get('threads', []) if t['thread_id'] != tid for m in t['messages']):
        raise RuntimeError('Newer related correspondence requires action, not a reminder')
    followup_id = support.followup_label_id(service)
    if not any('INBOX' in m.get('labelIds', []) or
               (followup_id and followup_id in m.get('labelIds', [])) for m in messages):
        raise RuntimeError('Resolved or untracked case must not be revived')
    raw = support.build_reply_message(parent, payload['body'], [])
    mime = BytesParser(policy=policy.default).parsebytes(raw)
    if [a.lower() for _, a in getaddresses(mime.get_all('To', []))] != [address]:
        raise RuntimeError('Reply-To conflicts with verified customer identity')
    if not mime.get('In-Reply-To'):
        raise RuntimeError('Existing RFC reply chain required')
    body = payload['body']
    if ('?' not in body or re.search(r'(?i)\bSKU\b|\b(?:refunded|dispatched|cancelled|resent)\b|'
            r'\b(?:we|I)(?:\x27ve| have) (?:changed|updated|processed|sent)\b', body)):
        raise ValueError('Reminder must ask only the missing question, not claim an operation')
    return case, parent, context, raw


def plan(service, payload):
    assert_customer_reminders_enabled(STATE)
    tid = payload['thread_id']
    with thread_lock(tid):
        case, parent, context, raw = validate(service, payload)
        number = case.get('reminder_count', 0) + 1
        root_id = case.get('original_clarification_message_id') or case['clarification_message_id']
        key = action_id('customer-reminder', tid, root_id, number)
        previous = read()['actions'].get(key)
        if previous:
            if previous['payload'] != payload:
                raise RuntimeError('Existing reminder intent differs; reconcile, never replace')
            return previous
        record = {'plan_id': key, 'status': 'planned', 'created_at': now_iso(),
                  'thread_id': tid, 'message_id': parent['id'], 'question_id': root_id,
                  'reminder_number': number, 'case_identity': case_identity(case),
                  'case_snapshot': case, 'payload': payload,
                  'raw': base64.urlsafe_b64encode(raw).decode()}
        save(record)
        return record


def finish(service, record, sent):
    tid = record['thread_id']
    messages = support.thread_messages(service, tid)
    saved = next((m for m in messages if m['id'] == sent['id']), None)
    parent = next((m for m in messages if m['id'] == record['message_id']), None)
    if not saved or not parent or not sent_to(saved, support.customer_identity(parent)):
        raise RuntimeError('Sent reminder not visible in original thread; do not resend')
    record.update(status='sent_verified', sent_message_id=sent['id'], verified_at=now_iso())
    save(record)  # Never lose verified send if case refresh or filing fails.
    current = support_cases.read()['cases'].get(action_id(tid), {})
    if case_identity(current) != record['case_identity']:
        if sent['id'] not in current.get('reminder_message_ids', []):
            record.update(status='sent_case_changed', next_action='Review changed case; never resend')
            save(record)
            return record
    elif any(not support.from_support(m) and support.message_timestamp(m) >
             support.message_timestamp(parent) for m in messages):
        record.update(status='sent_new_inbound', next_action='Process new customer answer; never resend')
        save(record)
        return record
    else:
        context = support.customer_context(service, support.customer_identity(parent), {tid: messages})
        if context.get('complete') is not True:
            raise RuntimeError('Post-send context incomplete; recover filing without resending')
        count = record['reminder_number']
        entry = {**current, 'customer_context_fingerprint': context['fingerprint'],
                 'original_clarification_message_id': record['question_id'],
                 'clarification_message_id': sent['id'], 'reminder_count': count,
                 'reminder_message_ids': [*current.get('reminder_message_ids', []), sent['id']],
                 'last_reminder_at': datetime.fromtimestamp(
                     support.message_timestamp(saved) / 1000, timezone.utc).isoformat(),
                 'reminders_exhausted': count == 2,
                 'due_at': business_due(datetime.fromtimestamp(
                     support.message_timestamp(saved) / 1000, timezone.utc), 5) if count == 1 else None,
                 'next_action': ('Await the customer answer, then complete the original action. '
                                 'Review current correspondence before one final reminder when due.'
                                 if count == 1 else
                                 'Two reminders sent without an answer. Retain the unresolved obligation '
                                 'for review; do not send further automatic reminders or close the case.')}
        support_cases.record(entry)
    filing = support.file_followup_reply(service, tid, record['message_id'], sent['id'], 'waiting_customer')
    record.update(status='confirmed', filing=filing, completed_at=now_iso())
    save(record)
    return record


def execute(service, plan_id):
    assert_customer_reminders_enabled(STATE)
    record = read()['actions'][plan_id]
    with thread_lock(record['thread_id']):
        support.support_protection.assert_thread_actionable(service, record['thread_id'], 'send')
        # The shared ledger, not plan preparation, proves whether Gmail was
        # attempted. A failed local preflight may safely retry this exact plan.
        import support_runtime
        mail_ledger = (json.loads(support_runtime.MAIL_LEDGER.read_text())
                       if support_runtime.MAIL_LEDGER.exists() else {'actions': {}})
        send_key = action_id(['support-customer-reminder', record['thread_id'],
                              record['question_id'], record['reminder_number']])
        unattempted = send_key not in mail_ledger['actions']
        if unattempted:
            case, _, _, raw = validate(service, record['payload'])
            if case_identity(case) != record['case_identity']:
                raise RuntimeError('Waiting case changed after reminder planning')
            # Freeze the exact reviewed bytes. The runtime ignores MIME boundaries,
            # not recipients, reply parent, signature or content.
            if support.validate_plain_reply(record['payload']['body']) != record['payload']['body'].strip():
                raise RuntimeError('Planned copy changed')
            def before_send():
                live, _, _, _ = validate(service, record['payload'])
                if case_identity(live) != record['case_identity']:
                    raise RuntimeError('Case changed immediately before reminder send')
            record.update(status='attempting', attempted_at=now_iso())
            save(record)
            reconcile_only = False
        else:
            before_send = None
            reconcile_only = True
        sent = send_verified(service, base64.urlsafe_b64decode(record['raw']),
            ['support-customer-reminder', record['thread_id'], record['question_id'], record['reminder_number']],
            record['thread_id'], reconcile_only=reconcile_only, before_send=before_send)
        result = finish(service, record, sent)
        return {k: v for k, v in result.items() if k not in {'raw', 'payload', 'case_snapshot'}} | {
            'emails_sent': sent['emails_sent']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['pending', 'plan-env', 'execute-env'])
    args = parser.parse_args()
    if not customer_reminders_enabled(STATE):
        result = {'status': 'disabled', 'reason': 'Automatic customer follow-up reminders removed by Owner',
                  'actions': [], 'emails_sent': 0}
    elif args.command == 'pending':
        result = {'actions': [{k: v for k, v in r.items() if k not in {'raw', 'payload', 'case_snapshot'}}
                              for r in read()['actions'].values() if r['status'] != 'confirmed']}
    else:
        payload = json.loads(os.environ['STORE_CUSTOMER_REMINDER_PAYLOAD'])
        service = support.gmail_service()
        result = (plan(service, payload) if args.command == 'plan-env' else execute(service, payload['plan_id']))
        result = {k: v for k, v in result.items() if k not in {'raw', 'case_snapshot'}}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == '__main__':
    main()
