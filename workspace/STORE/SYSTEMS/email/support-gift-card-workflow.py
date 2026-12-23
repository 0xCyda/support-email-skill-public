#!/usr/bin/env python3
"""Guarded Shopify gift-card notification resend, then verified reply and filing.

Consumed by email-support's gift-card contract. Never creates, edits or reveals
a card, changes a recipient, or retries an uncertain Shopify notification.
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
import re
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path

from support_runtime import action_id, atomic_json, file_lock, now_iso, thread_lock
import support_shopify as shopify

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'support-gift-card-actions.json'
spec = importlib.util.spec_from_file_location('gift_card_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
CARD_FIELDS = '''id enabled isRedeemable deactivatedAt expiresOn updatedAt
    balance{amount currencyCode} customer{id email} order{id email}
    lineItem{id} recipientAttributes{recipient{id email} sendNotificationAt}'''
ORDER_FIELDS = '''id name email updatedAt cancelledAt displayFinancialStatus
    customer{id email} lineItems(first:250){nodes{id currentQuantity}
    pageInfo{hasNextPage}}'''


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'version': 1, 'actions': {}}


def current_request(service, record, *, allow_confirmation=False):
    support.support_protection.assert_thread_actionable(service, record['thread_id'])
    messages = support.thread_messages(service, record['thread_id'])
    parent = next((m for m in messages if m['id'] == record['message_id']), None)
    if (not parent or support.from_support(parent) or support.is_draft(parent)
            or not any('INBOX' in m.get('labelIds', []) for m in messages)
            and not allow_confirmation):
        raise RuntimeError('Exact live Inbox gift-card request required')
    support.support_drafts.owned(service, messages, parent['id'])
    later = [m for m in messages if not support.is_draft(m)
             and support.message_timestamp(m) > support.message_timestamp(parent)
             and not (support.from_support(m) and support.is_automated(support.header_map(m)))]
    if later:
        # Exclude only our exact, journal-verified reply when comparing the
        # frozen pre-send context. All unrelated/new correspondence stays gated.
        if (not allow_confirmation or len(later) != 1
                or not support.from_support(later[0])
                or 'SENT' not in later[0].get('labelIds', [])
                or 'TRASH' in later[0].get('labelIds', [])
                or support.strip_quoted_history(support.extract_body(later[0].get('payload', {}))).strip()
                != record.get('confirmation_body')):
            raise RuntimeError('Conversation changed; review before any resend or confirmation')
        support.send_verified(service, support.build_reply_message(parent, record['confirmation_body'], [], []),
            ['support-reply', record['thread_id'], parent['id']], record['thread_id'], reconcile_only=True)
    before_reply = [m for m in messages if m not in later]
    context = support.customer_context(service, support.customer_identity(parent),
                                       {record['thread_id']: before_reply})
    if not context.get('complete') or context['fingerprint'] != record.get('customer_context_fingerprint'):
        raise RuntimeError('Fresh complete reviewed customer context required')
    return parent, messages, context, later


def order_snapshot(order_id):
    order = shopify.graphql('query($id:ID!){order(id:$id){' + ORDER_FIELDS + '}}', {'id': order_id})['order']
    if (not order or order['cancelledAt'] or order['displayFinancialStatus'] != 'PAID'
            or not order.get('customer') or order['lineItems']['pageInfo']['hasNextPage']):
        raise RuntimeError('Complete paid, uncancelled order and assigned customer required')
    return order


def card_snapshot(card_id):
    if not re.fullmatch(r'gid://shopify/GiftCard/\d+', str(card_id)):
        raise ValueError('Exact issued gift-card ID required')
    card = shopify.graphql('query($id:ID!){giftCard(id:$id){' + CARD_FIELDS + '}}', {'id': card_id})['giftCard']
    if not card:
        raise RuntimeError('Issued gift card unavailable')
    return card


def issued_card(order):
    customer_id = order['customer']['id']
    cursor, seen, matches = None, set(), []
    for _ in range(20):
        page = shopify.graphql('query($q:String!,$after:String){giftCards(first:100,query:$q,after:$after){nodes{'
            + CARD_FIELDS + '}pageInfo{hasNextPage endCursor}}}',
            {'q': 'customer_id:' + customer_id.rsplit('/', 1)[-1], 'after': cursor})['giftCards']
        for card in page['nodes']:
            if (card.get('customer') or {}).get('id') != customer_id:
                raise RuntimeError('Gift-card customer filter did not match; no notification sent')
            if (card.get('order') or {}).get('id') == order['id']:
                matches.append(card)
        if not page['pageInfo']['hasNextPage']:
            break
        cursor = page['pageInfo']['endCursor']
        if not cursor or cursor in seen:
            raise RuntimeError('Gift-card pagination incomplete')
        seen.add(cursor)
    else:
        raise RuntimeError('Gift-card pagination exceeded bounded lookup')
    if len(matches) != 1:
        raise RuntimeError('One exact order-linked gift card required; no card created or guessed')
    return matches[0]


def notification_route(order, card, requester):
    if (card.get('enabled') is not True or card.get('isRedeemable') is not True
            or card.get('deactivatedAt') or Decimal(card['balance']['amount']) <= 0):
        raise RuntimeError('Active redeemable gift card with remaining balance required')
    if ((card.get('order') or {}).get('id') != order['id']
            or (card.get('customer') or {}).get('id') != order['customer']['id']):
        raise RuntimeError('Gift-card order/customer identity mismatch')
    active_lines = {i['id'] for i in order['lineItems']['nodes'] if i['currentQuantity'] > 0}
    if (card.get('lineItem') or {}).get('id') not in active_lines:
        raise RuntimeError('Gift-card line no longer active on the exact order')
    recipient = (card.get('recipientAttributes') or {}).get('recipient')
    scheduled = (card.get('recipientAttributes') or {}).get('sendNotificationAt')
    if scheduled and datetime.fromisoformat(scheduled.replace('Z', '+00:00')) > datetime.now(timezone.utc):
        raise RuntimeError('Gift-card delivery is scheduled in the future; review rather than send early')
    if recipient and str(recipient.get('email') or '').lower() == requester:
        route, email = 'giftCardSendNotificationToRecipient', recipient['email']
    else:
        route = 'giftCardSendNotificationToCustomer'
        # A designated-recipient card sends the purchaser's confirmation to
        # the assigned customer; otherwise the linked order email has priority.
        email = ((card.get('customer') or {}).get('email') if recipient else
                 (card.get('order') or {}).get('email') or (card.get('customer') or {}).get('email'))
    if (not requester or not email or str(email).strip().lower() != requester
            or not (card.get('customer') or {}).get('email')):
        raise RuntimeError('Shopify notification email must match the verified requester; no contact edits')
    return route, str(email).strip().lower()


def plan(service, payload):
    if payload.get('request_reviewed') is not True or not str(payload.get('request_quote') or '').strip():
        raise ValueError('Reviewed current resend request and literal quote required')
    parent, messages, context, _ = current_request(service, payload)
    body, _ = support.authored_body(support.extract_body(parent.get('payload', {})), support.header_map(parent))
    quote = payload['request_quote'].strip()
    history = '\n'.join(support.header_map(m).get('subject', '') + '\n' +
        support.authored_body(support.extract_body(m.get('payload', {})), support.header_map(m))[0]
        for m in messages if not support.is_draft(m))
    if len(quote) < 10 or quote not in body or not re.search(r'(?i)gift[ -]?card', history):
        raise ValueError('Current authored request and gift-card conversation must be bound together')
    order = order_snapshot(shopify.order_by_number(payload['order_number'])['id'])
    if not support.order_request_matches(parent, order):
        raise RuntimeError('Request does not match the exact Shopify order')
    card = issued_card(order)
    route, email = notification_route(order, card, support.customer_identity(parent))
    key = action_id('gift-card-resend', card['id'], parent['id'])
    with file_lock(STATE):
        state = read()
        if key in state['actions']:
            existing = state['actions'][key]
            if (existing['order_id'], existing['target_email'], existing['notification_operation']) != (order['id'], email, route):
                raise RuntimeError('Existing resend destination changed; reconcile rather than replace intent')
            if existing['status'] == 'planned':
                existing.update(snapshot_fingerprint=action_id(order, card, route, email),
                                customer_context_fingerprint=context['fingerprint'])
                atomic_json(STATE, state)
            return {'status': existing['status'], 'plan_id': key, 'notifications_sent': 0}
        if any(r['card_id'] == card['id'] and r['status'] != 'confirmed' for r in state['actions'].values()):
            raise RuntimeError('Existing card notification needs reconciliation, not another plan')
        number = order['name'].lstrip('#')
        confirmation = (support.customer_greeting(parent) + "\n\nI'm sorry the gift-card email hasn't reached you. "
            + f"I've resent it for order #{number} through Shopify, separately from this reply. "
            + _public_support.expand("Please let us know if it still doesn't come through.\n\nRegards,\n__SIGNATURE_NAME__"))
        state['actions'][key] = {**{k: payload[k] for k in ('thread_id', 'message_id', 'request_quote')},
            'customer_context_fingerprint': context['fingerprint'], 'order_id': order['id'],
            'order_number': number, 'card_id': card['id'], 'notification_operation': route,
            'target_email': email, 'snapshot_fingerprint': action_id(order, card, route, email),
            'confirmation_body': confirmation, 'status': 'planned', 'created_at': now_iso()}
        atomic_json(STATE, state)
    return {'status': 'planned', 'plan_id': key, 'notifications_sent': 0}


def execute(service, plan_id):
    with file_lock(STATE):
        state = read()
        record = state['actions'][plan_id]
        notifications_sent = 0
        with thread_lock(record['thread_id']):
            parent, messages, context, later = current_request(service, record, allow_confirmation=True)
            if record['status'] not in {'planned', 'accepted', 'confirmed'}:
                raise RuntimeError('Prior notification outcome is unknown or rejected; review provider evidence, never automatically resend')
            if record['status'] == 'planned':
                if later or not any('INBOX' in m.get('labelIds', []) for m in messages):
                    raise RuntimeError('Resend requires the still-unanswered live Inbox request')
                order, card = order_snapshot(record['order_id']), card_snapshot(record['card_id'])
                route, email = notification_route(order, card, support.customer_identity(parent))
                if action_id(order, card, route, email) != record['snapshot_fingerprint']:
                    raise RuntimeError('Order, card or destination changed after planning; no notification sent')
                # Repeat mail/draft/context guards immediately before persisting intent.
                current_request(service, record)
                record.update(status='attempting', attempted_at=now_iso())
                atomic_json(STATE, state)
                result = shopify.graphql('mutation($id:ID!){' + route +
                    '(id:$id){giftCard{id}userErrors{field message code}}}',
                    {'id': record['card_id']}, mutation=True)[route]
                if 'userErrors' not in result:
                    raise RuntimeError('Shopify notification result incomplete; no automatic retry')
                if result['userErrors']:
                    record.update(status='rejected', error_codes=[e.get('code') for e in result['userErrors']])
                    atomic_json(STATE, state)
                    raise RuntimeError('Shopify rejected the notification; no success reply sent')
                if (result.get('giftCard') or {}).get('id') != record['card_id']:
                    raise RuntimeError('Shopify notification result unverified; no automatic retry')
                record.update(status='accepted', accepted_at=now_iso(), provider_card_id=result['giftCard']['id'])
                atomic_json(STATE, state)
                notifications_sent = 1

        # Use the ordinary protected, MIME-verified sender and filing path.
        if later:
            sent_id, emails_sent = later[0]['id'], 0
            support.file_completed_reply(service, record['thread_id'], record['message_id'], sent_id)
        else:
            result = support.send_reply(service, {
                'thread_id': record['thread_id'], 'message_id': record['message_id'],
                'customer_context_fingerprint': context['fingerprint'],
                'gift_card_resend': {'plan_id': plan_id}, 'body': record['confirmation_body'],
                'labels': [], 'attachments': [], 'inline_images': [],
                'send_authorized': True, 'resolution_status': 'verified', 'escalation_required': False})
            if result.get('status') not in {'sent', 'sent_label_failed'}:
                raise RuntimeError('Customer confirmation unverified; recover same plan without another Shopify send')
            sent_id, emails_sent = result['sent_message_id'], result['emails_sent']
            record.update(confirmation_message_id=sent_id)
            atomic_json(STATE, state)
            if result['status'] == 'sent_label_failed':
                raise RuntimeError('Confirmation sent but filing failed; recover same plan without resending')
        if any('INBOX' in m.get('labelIds', []) for m in support.thread_messages(service, record['thread_id'])):
            raise RuntimeError('New or unfiled Inbox work remains; never resend to recover filing')
        record.update(status='confirmed', confirmation_message_id=sent_id, confirmed_at=now_iso())
        atomic_json(STATE, state)
        return {'status': 'confirmed', 'plan_id': plan_id, 'thread_id': record['thread_id'],
                'notifications_sent': notifications_sent, 'confirmation_emails_sent': emails_sent,
                'sent_message_id': sent_id, 'provider_acceptance_verified': True, 'inbox_filing_verified': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan-env', 'execute-env', 'pending'])
    args = parser.parse_args()
    if args.command == 'pending':
        result = {'pending': [{'plan_id': key, 'status': r['status'], 'thread_id': r['thread_id']}
                             for key, r in read()['actions'].items() if r['status'] != 'confirmed']}
    else:
        payload = json.loads(os.environ['STORE_GIFT_CARD_PAYLOAD'])
        service = support.gmail_service()
        result = plan(service, payload) if args.command == 'plan-env' else execute(service, payload['plan_id'])
    print(json.dumps(result))


if __name__ == '__main__':
    main()
