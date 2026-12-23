#!/usr/bin/env python3
"""Customer-requested order email: plan, one save, read-back, guarded reply.

Consumed by email-support's scheduled and ad hoc email-correction contract.
Never edits customer profiles, consent, addresses, payments or notifications.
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
from pathlib import Path

from support_runtime import action_id, atomic_json, file_lock, now_iso, thread_lock
import support_shopify as shopify

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'support-email-actions.json'
spec = importlib.util.spec_from_file_location('email_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'version': 1, 'actions': {}}


def current_request(service, record, *, allow_sent=False):
    support.support_protection.assert_thread_actionable(service, record['thread_id'])
    messages = support.thread_messages(service, record['thread_id'])
    parent = next((m for m in messages if m['id'] == record['message_id']), None)
    if not parent or support.from_support(parent) or support.is_draft(parent):
        raise RuntimeError('Exact current inbound correction required')
    later = [m for m in messages if not support.is_draft(m)
             and support.message_timestamp(m) > support.message_timestamp(parent)
             and not support.is_automated(support.header_map(m))]
    if later and (not allow_sent or any(not support.from_support(m) for m in later)):
        raise RuntimeError('Conversation changed; reconcile before taking action')
    support.support_drafts.owned(service, messages, record['message_id'])
    context = support.check_customer_context(service, parent, record['thread_id'], messages,
                                            record.get('customer_context_fingerprint'))
    if not context.get('complete') or context['fingerprint'] != record.get('customer_context_fingerprint'):
        raise RuntimeError('Fresh complete customer context required; review changed correspondence before recovery')
    return parent, messages, context


def plan(service, payload):
    if payload.get('request_reviewed') is not True:
        raise ValueError('Review the full current correction before planning')
    parent, messages, context = current_request(service, payload)
    evidence = payload['shopify_email_change']
    if evidence.get('request_thread_id') != payload['thread_id']:
        raise ValueError('Save workflow requires the original correction in this thread')
    order = support.verify_shopify_email_request(service, parent, evidence)
    target = evidence['expected_email'].strip().lower()
    if order.get('cancelledAt'):
        raise RuntimeError('Cancelled order requires separate review')
    key = action_id('order-email-change', order['id'], payload['thread_id'], payload['message_id'])
    with file_lock(STATE):
        state = read()
        existing = state['actions'].get(key)
        if existing:
            if existing['target_email'] != target or existing['order_id'] != order['id']:
                raise RuntimeError('Conflicting correction plan for the same request')
            return {'status': existing['status'], 'plan_id': key, 'mutations': 0}
        state['actions'][key] = {
            'thread_id': payload['thread_id'], 'message_id': payload['message_id'],
            'customer_context_fingerprint': context['fingerprint'],
            'shopify_email_change': evidence, 'order_id': order['id'],
            'order_number': order['name'].lstrip('#'), 'before_email': order['email'],
            'target_email': target, 'order_updated_at': order['updatedAt'],
            'status': 'planned', 'created_at': now_iso()}
        atomic_json(STATE, state)
    return {'status': 'planned', 'plan_id': key, 'mutations': 0,
            'already_correct': str(order.get('email') or '').lower() == target}


def execute(service, plan_id):
    with file_lock(STATE):
        state = read()
        record = state['actions'][plan_id]
        with thread_lock(record['thread_id']):
            parent, messages, context = current_request(service, record, allow_sent=True)
            evidence = {**record['shopify_email_change'], 'request_context_fingerprint': context['fingerprint']}
            order = support.verify_shopify_email_request(service, parent, evidence)
            if order['id'] != record['order_id']:
                raise RuntimeError('Order identity changed')
            current = str(order.get('email') or '').lower()
            later_sent = [m for m in messages if support.from_support(m)
                          and not support.is_automated(support.header_map(m))
                          and support.message_timestamp(m) > support.message_timestamp(parent)]
            if record['status'] == 'planned':
                if later_sent:
                    raise RuntimeError('A later reply exists; reconcile rather than create an amendment')
                if current != record['target_email']:
                    if order.get('cancelledAt') or current != record['before_email'] or order['updatedAt'] != record['order_updated_at']:
                        raise RuntimeError('Order changed since planning; no mutation performed')
                    record.update(status='attempting', attempted_at=now_iso())
                    atomic_json(STATE, state)  # Persist intent before the sole write.
                    shopify.update_order_email(record['order_id'], record['target_email'])
                    order = shopify.order_by_id(record['order_id'])
                    if str(order.get('email') or '').lower() != record['target_email']:
                        raise RuntimeError('Saved email not verified; no success reply')
                record.update(status='verified', verified_at=now_iso())
                atomic_json(STATE, state)
            elif current != record['target_email']:
                raise RuntimeError('Prior write unknown or email changed again; reconciliation only, no repeat mutation')
            else:
                record.update(status='verified', verified_at=now_iso())
                atomic_json(STATE, state)

        # The ordinary sender acquires its own thread lock and preserves its
        # crash-safe send journal. Never resend just to recover filing.
        body = support.shopify_email_confirmation_body(parent, record['order_number'], record['target_email'])
        if later_sent:
            exact = [m for m in later_sent if 'SENT' in m.get('labelIds', [])
                     and 'TRASH' not in m.get('labelIds', [])
                     and support.customer_identity(parent) in {
                         a.lower() for _, a in support.getaddresses([support.header_map(m).get('to', '')])}
                     and support.strip_quoted_history(support.extract_body(m.get('payload', {}))).strip() == body]
            if len(exact) != 1 or len(later_sent) != 1:
                raise RuntimeError('Later reply requires review; no new email sent')
            sent_id, emails_sent = exact[0]['id'], 0
            support.file_completed_reply(service, record['thread_id'], record['message_id'], sent_id)
        else:
            result = support.send_reply(service, {
                'thread_id': record['thread_id'], 'message_id': record['message_id'],
                'customer_context_fingerprint': context['fingerprint'],
                'shopify_email_change': evidence, 'body': body,
                'labels': [], 'attachments': [], 'inline_images': [],
                'send_authorized': True, 'resolution_status': 'verified', 'escalation_required': False})
            if result.get('status') not in {'sent', 'sent_label_failed'}:
                raise RuntimeError('Confirmation not verified; retain the same plan for recovery')
            sent_id, emails_sent = result['sent_message_id'], result['emails_sent']
            # Retain the exact post-send revision for filing-only recovery. A
            # changed related request still fails the next fresh context check.
            post = support.customer_context(service, support.customer_identity(parent))
            record.update(customer_context_fingerprint=post['fingerprint'],
                          confirmation_message_id=sent_id)
            atomic_json(STATE, state)
            if result['status'] == 'sent_label_failed':
                raise RuntimeError('Sent confirmed but filing failed; recover the same plan without another email')
        filed = support.thread_messages(service, record['thread_id'])
        if any('INBOX' in m.get('labelIds', []) for m in filed):
            raise RuntimeError('Confirmation sent but Inbox work remains; review without another save or email')
        record.update(status='confirmed', confirmation_message_id=sent_id, confirmed_at=now_iso())
        atomic_json(STATE, state)
        return {'status': 'confirmed', 'email_verified': True, 'sent_message_id': sent_id,
                'emails_sent': emails_sent, 'thread_id': record['thread_id']}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan-env', 'execute-env', 'pending'])
    args = parser.parse_args()
    if args.command == 'pending':
        result = {'pending': [{'plan_id': key, 'status': r['status'], 'thread_id': r['thread_id']}
                             for key, r in read()['actions'].items() if r['status'] != 'confirmed']}
    else:
        payload = json.loads(os.environ['STORE_EMAIL_CHANGE_PAYLOAD'])
        service = support.gmail_service()
        result = plan(service, payload) if args.command == 'plan-env' else execute(service, payload['plan_id'])
    print(json.dumps(result))


if __name__ == '__main__':
    main()
