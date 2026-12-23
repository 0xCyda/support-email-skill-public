#!/usr/bin/env python3
"""Evidence-bound continuation of an existing delivery promise; never a new remedy."""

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
import importlib.util
import json
import os
import re
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location('tracking_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)
from support_runtime import action_id, thread_lock, send_verified


def has_current_auspost_estimate(evidence):
    source = urlparse(str(evidence.get('eta_source_url') or evidence.get('url') or ''))
    if source.scheme != 'https' or source.hostname not in ('auspost.com.au', 'www.auspost.com.au'):
        return False
    today = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).date()
    for field in ('estimated_delivery_start', 'estimated_delivery_end'):
        try:
            date = datetime.strptime(str(evidence.get(field, '')), '%Y-%m-%d').date()
        except ValueError:
            continue
        if date >= today and str(evidence.get('eta') or '').strip():
            return True
    return False


def followup(service, payload):
    tid = payload['thread_id']
    with thread_lock(tid):
        case = support.support_cases.read()['cases'].get(action_id(tid), {})
        if (case.get('disposition') != 'waiting_tracking'
                or case.get('blocking_reason') != 'delivery_update_promised'
                or case.get('message_id') != payload.get('message_id')
                or case.get('tracking_reply_message_id') != payload.get('previous_reply_message_id')):
            raise RuntimeError('Exact existing delivery promise and previous Sent reply required')
        size_state = ROOT / 'size-change-whatsapp-sent.json'
        replacements = json.loads(size_state.read_text()).get('requests', []) if size_state.exists() else []
        if any(r.get('gmail_thread_id') == tid and r.get('mode') == 'upsell'
               and r.get('dispatch_followup_required') for r in replacements):
            raise RuntimeError('Replacement dispatch needs its warehouse workflow, not original-order tracking')
        evidence = payload.get('tracking_evidence') or {}
        checked = datetime.fromisoformat(str(evidence.get('checked_at', '')).replace('Z', '+00:00'))
        if (checked.tzinfo is None or not 0 <= (datetime.now(timezone.utc) - checked).total_seconds() <= 900
                or evidence.get('rendered_match') is not True
                or not re.fullmatch(r'ORD\d+', str(evidence.get('order_number', '')))
                or urlparse(str(evidence.get('url', ''))).scheme != 'https'
                or not str(evidence.get('actual_event', '')).strip()
                or not str(payload.get('next_action', '')).strip()):
            raise ValueError('Fresh matched rendered tracking, actual event and next action required')
        messages = support.thread_messages(service, tid)
        parent = next((m for m in messages if m['id'] == payload['message_id']), None)
        previous = next((m for m in messages if m['id'] == payload['previous_reply_message_id']), None)
        if (not parent or support.from_support(parent) or not previous or not support.from_support(previous)
                or 'SENT' not in previous.get('labelIds', []) or 'TRASH' in previous.get('labelIds', [])
                or any(support.is_draft(m) for m in messages)):
            raise RuntimeError('Retained original request and substantive Sent reply, without drafts, required')
        sent_messages = [m for m in messages if support.from_support(m) and not support.is_draft(m)
                         and not support.is_automated(support.header_map(m))]
        if max(sent_messages, key=support.message_timestamp)['id'] != previous['id']:
            raise RuntimeError('A newer support reply requires reconciliation, not another update')
        for message in messages:
            if (not support.from_support(message) and not support.is_draft(message)
                    and support.message_timestamp(message) > support.message_timestamp(previous)):
                if not support.is_pure_thank_you(message):
                    review = (payload.get('acknowledgement_reviews') or {}).get(message['id'])
                    support.validate_acknowledgement_review(message, messages, review)
        context = support.check_customer_context(service, parent, tid, messages, payload['customer_context_fingerprint'])
        # Read-only live order binding, including exact customer-authored order references.
        import support_shopify
        order = support_shopify.order_by_number(evidence['order_number'])
        if evidence.get('destination_country_code') != (order.get('shippingAddress') or {}).get('countryCode'):
            raise RuntimeError('Rendered tracking destination must match the live order')
        if not support.order_request_matches(parent, order):
            # Continue only the existing recipient-bound promise. Checkout email
            # can differ from the requester whose order we already resolved.
            # Use the actual reply builder so Reply-To/contact-form routing must
            # also agree, rather than trusting the sender identity alone.
            reply = BytesParser(policy=policy.default).parsebytes(
                support.build_reply_message(parent, 'Tracking identity check.', []))
            recipients = {a.lower() for _, a in getaddresses([support.header_map(previous).get('to', '')])}
            target = {a.lower() for _, a in getaddresses([str(reply['To'] or '')])}
            previous_refs = {r.upper() for r in re.findall(r'(?i)\bORD\d+\b',
                support.extract_body(previous.get('payload', {})))}
            authored, _ = support.authored_body(support.extract_body(parent.get('payload', {})), support.header_map(parent))
            parent_refs = set(re.findall(r'(?i)\bORD\d+\b',
                support.header_map(parent).get('subject', '') + '\n' + authored))
            if (not target or target != {support.customer_identity(parent).lower()}
                    or recipients != target or parent_refs
                    or previous_refs != {evidence['order_number']}
                    or support.message_timestamp(previous) <= support.message_timestamp(parent)
                    or str(order.get('name', '')).lstrip('#').upper() != evidence['order_number']):
                raise RuntimeError('Tracking order does not match the existing customer promise')
        if order.get('cancelledAt'):
            raise RuntimeError('Cancelled order requires review before a delivery update')
        event_key = action_id(evidence['order_number'], evidence['url'], evidence['actual_event'], evidence.get('eta'))
        delivery_resolved = payload.get('delivery_resolved') is True
        if delivery_resolved and evidence.get('status') != 'DELIVERED':
            raise ValueError('Completed delivery needs a verified DELIVERED source')
        # Shipping notifications cover routine milestones in every market. Only a
        # first AusPost estimate on an open enquiry may go out from this monitor.
        send_update = (
            payload.get('send_update') is True
            and evidence['destination_country_code'] == 'AU'
            and str(evidence.get('status', '')).upper() == 'IN_TRANSIT'
            and not case.get('tracking_event_key')
            and payload.get('reviewed_no_prior_auspost_estimate') is True
            and has_current_auspost_estimate(evidence)
        )
        sent_id = previous['id']
        sent = {'id': sent_id, 'emails_sent': 0}
        if send_update:
            if payload.get('send_authorized') is not True or payload.get('resolution_status') != 'verified' or payload.get('escalation_required') is not False:
                raise ValueError('Explicit reviewed send authority required')
            body = str(payload.get('body', '')).strip()
            if (evidence['order_number'] not in body or evidence['url'] not in body
                    or re.search(r"(?i)\b(?:I(?:'ve| have)|we(?:'ve| have))\s+(?:changed|updated|processed|refunded)\b", body)):
                raise ValueError('Update must contain the verified order/link and no financial or amendment completion')
            if not str(payload.get('customer_context_fingerprint', '')).strip():
                raise ValueError('Complete reviewed related-customer context required')
            def before_send():
                current = support.thread_messages(service, tid)
                support.check_customer_context(service, parent, tid, current, context['fingerprint'])
            sent = send_verified(service, support.build_reply_message(parent, body, []),
                ['tracking-followup', tid, previous['id'], event_key], tid, before_send=before_send)
            sent_id = sent['id']
            refreshed = support.thread_messages(service, tid)
            context = support.customer_context(service, support.customer_identity(parent), {tid: refreshed})
            if not context.get('complete'):
                raise RuntimeError('Sent update exists; context recovery required without resending')
        support.support_protection.assert_thread_actionable(service, tid)
        if delivery_resolved:
            filing = support.file_completed_reply(service, tid, parent['id'], sent_id)
            if filing.get('archived'):
                followup_label = support.followup_label_id(service)
                if followup_label:
                    current = support.thread_messages(service, tid)
                    sent_message = next(m for m in current if m['id'] == sent_id)
                    ids = [m['id'] for m in current if support.message_timestamp(m) <= support.message_timestamp(sent_message)]
                    service.users().messages().batchModify(userId='me', body={'ids': ids, 'removeLabelIds': [followup_label]}).execute()
            return {'status': filing['status'],
                    'thread_id': tid, 'sent_message_id': sent_id,
                    'delivery_resolved': filing.get('archived') is True, 'emails_sent': sent['emails_sent']}
        result = support.support_cases.record({'thread_id': tid, 'message_id': parent['id'],
            'customer_context_fingerprint': context['fingerprint'], 'disposition': 'waiting_tracking',
            'blocking_reason': 'delivery_update_promised', 'tracking_reply_message_id': sent_id,
            'tracking_event_key': event_key if send_update else case.get('tracking_event_key'),
            'next_action': payload['next_action']})
        support.file_tracking_reply(service, tid, parent['id'], sent_id)
        return {**result, 'status': 'sent' if send_update else 'recorded',
                'sent_message_id': sent_id, 'emails_sent': sent['emails_sent'] if send_update else 0}


if __name__ == '__main__':
    print(json.dumps(followup(support.gmail_service(), json.loads(os.environ['STORE_TRACKING_FOLLOWUP_PAYLOAD']))))
