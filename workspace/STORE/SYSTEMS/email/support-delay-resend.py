"""Customer-requested delayed-order resends. Consumer: email-support scheduled workflow.

Plan reviewed intent/tracking, execute a journalled exact warehouse handoff, then
acknowledge once. An accepted instruction is not evidence of physical dispatch.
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
import importlib.util
import json
import os
import re
import subprocess
import unicodedata
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from support_runtime import BROWSER_COMMAND, action_id, atomic_json, browser_environment, file_lock, now_iso, same_message_lines
import support_shopify as shopify
import support_drafts

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'delay-resends.json'
spec = importlib.util.spec_from_file_location('resend_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'requests': {}}


DELIVERY_FIELDS = ('firstName', 'lastName', 'company', 'address1', 'address2',
                   'city', 'provinceCode', 'countryCode', 'zip')


def delivery_lines(record):
    address = record.get('replacement_delivery')
    if not isinstance(address, dict) or set(address) != set(DELIVERY_FIELDS):
        raise ValueError('Complete structured replacement delivery details required')
    for field, value in address.items():
        if (not isinstance(value, str) or value != value.strip() or len(value) > 200
                or any(unicodedata.category(c).startswith('C') or c in '\r\n\u2028\u2029' for c in value)):
            raise ValueError('Replacement delivery fields must be plain single-line text')
    if any(not address[k] for k in ('firstName', 'address1', 'city', 'countryCode', 'zip')):
        raise ValueError('Complete replacement delivery address and recipient required')
    if (not re.fullmatch(r'[A-Z]{2}', address['countryCode'])
            or (address['countryCode'] in {'US', 'CA', 'AU'} and not address['provinceCode'])):
        raise ValueError('Replacement delivery country/province required')
    return [line for line in (' '.join(filter(None, (address['firstName'], address['lastName']))),
        address['company'], address['address1'], address['address2'],
        address['city'] + ', ' + ' '.join(filter(None, (address['provinceCode'], address['zip']))),
        address['countryCode']) if line]


def warehouse_prompt(record):
    key = record['order_number']
    if not re.fullmatch(r'ORD\d+', key):
        raise ValueError('Exact ORD order number required')
    prompt = 'Please Resend ' + key + (' express' if record.get('authority') == 'customs_express_accepted' else '')
    if 'replacement_delivery' in record:
        prompt += '\nReplacement delivery details:\n' + '\n'.join(delivery_lines(record))
    return prompt


def physical_allocation(order):
    connection = order.get('lineItems') or {}
    nodes = connection.get('nodes', [])
    if not nodes or connection.get('pageInfo', {}).get('hasNextPage') is not False:
        raise RuntimeError('Complete physical order allocation required')
    result = []
    for line in nodes:
        if (type(line.get('requiresShipping')) is not bool or not line.get('id')
                or type(line.get('currentQuantity')) is not int or line['currentQuantity'] < 0):
            raise RuntimeError('Complete physical order allocation required')
        if line['requiresShipping'] and line['currentQuantity']:
            if line.get('unfulfilledQuantity') != 0:
                raise RuntimeError('Unfulfilled physical items require review before a resend')
            result.append({'id': line['id'], 'quantity': line['currentQuantity']})
    if not result:
        raise RuntimeError('Complete physical order allocation required')
    return sorted(result, key=lambda line: line['id'])


def verify_replacement_delivery(record, body, order):
    if 'replacement_delivery' not in record:
        return
    delivery_lines(record)
    quote = record.get('replacement_delivery_quote', '')
    if record.get('replacement_delivery_reviewed') is not True or not quote or quote not in body:
        raise RuntimeError('Reviewed replacement delivery quote from current authored email required')
    address = record['replacement_delivery']
    if address['countryCode'] != (order.get('shippingAddress') or {}).get('countryCode'):
        raise RuntimeError('Replacement delivery country change requires separate review')
    # Country is inherited only from the exact live order. Every other nonempty
    # field, including a changed recipient, must occur in the current quote.
    normal = lambda value: ' '.join(value.casefold().split())
    quoted = normal(quote)
    if any(value and normal(value) not in quoted for field, value in address.items() if field != 'countryCode'):
        raise RuntimeError('Each replacement delivery field must match current authored evidence')
    allocation = physical_allocation(order)
    if 'physical_allocation' in record and record['physical_allocation'] != allocation:
        raise RuntimeError('Changed physical allocation requires fresh replacement review')
    if 'prompt' in record and record['prompt'] != warehouse_prompt(record):
        raise RuntimeError('Frozen warehouse prompt differs from verified replacement delivery')


def verify_intent(record, parent, messages):
    body = support.resolved_intent(parent, messages)
    if record.get('authority') == 'us_customs_delay':
        raise RuntimeError('Offer express resend first; current customer agreement is required')
    if record.get('authority') == 'customs_express_accepted':
        quote = record.get('resend_quote', '')
        if (record.get('express_resend_agreed') is not True
                or record.get('express_offer_reviewed') is not True
                or not quote or quote not in body
                or re.search(r"(?i)\b(?:refund|cancel|chargeback|lawyer|legal action)\b|\b(?:do not|don.t|never)\s+(?:resend|re-send|send)", body)):
            raise RuntimeError('Reviewed express offer and current customer agreement without conflicting remedy required')
        return
    if re.search(r"(?i)\b(?:refund|cancel|chargeback|lawyer|legal action)\b|\b(?:do not|don.t|never)\s+(?:resend|re-send|send)", body) and record.get('authority') in {'us_customs_delay', 'owner_directed'}:
        raise RuntimeError('Conflicting remedy requires review')
    if record.get('authority') == 'owner_directed':
        grant = _public_support.settings().get('owner_resend_grants', {}).get(record.get('order_number'), {})
        fields = ('owner_instruction_message_id', 'order_number', 'message_id', 'customer_context_fingerprint')
        if all(grant.get(field) and grant[field] == record.get(field) for field in fields):
            return
        raise RuntimeError('Exact owner-directed case pin required in private owner_resend_grants; no grants are shipped')
    if record.get('authority') == 'us_customs_delay':
        evidence = record.get('tracking_evidence', {})
        event = evidence.get('actual_event', '')
        if (record.get('customs_hold_reviewed') is True
                and record.get('delay_complaint_reviewed') is True
                and re.search(r'(?i)customs|import inspection|parcel being inspected', event)
                and not re.search(r'(?i)released|cleared|clearance complete', event)):
            return
        raise RuntimeError('Current unresolved customs hold evidence required')
    quote = record.get('resend_quote', '')
    # The model reviews meaning, including negation/conditions. Literal evidence
    # must be from the current authored request, never old quoted correspondence.
    if (record.get('explicit_resend_reviewed') is not True or not quote
            or quote not in body or not re.search(r'(?i)\bre-?(?:send(?:ing)?|ship(?:ping|ment)?)\b|\breplacement\b|\bnew order\b|\bsend.{0,30}again\b', quote)):
        raise RuntimeError('Explicit current customer resend option and literal authored evidence required')
    if re.search(r"(?i)\b(?:do not|don.t|never)\s+(?:re-?send|re-?ship|send|ship)|\b(?:chargeback|lawyer|legal action)\b", body):
        raise RuntimeError('Conflicting resend intent or dispute requires review')


def context(service, record, *, fresh_tracking=True, after_send=False):
    tid = record['thread_id']
    messages = support.thread_messages(service, tid)
    parent = next(m for m in messages if m['id'] == record['message_id'])
    followup = support.followup_label_id(service)
    if not any('INBOX' in m.get('labelIds', []) or (followup and followup in m.get('labelIds', [])) for m in messages):
        raise RuntimeError('Case is outside active queues')
    if any(not support.is_draft(m) and not support.from_support(m)
           and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
        raise RuntimeError('New inbound requires fresh review')
    support_drafts.owned(service, messages, parent['id'])
    verify_intent(record, parent, messages)
    ctx = support.customer_context(service, support.customer_identity(parent), {tid: messages})
    own_confirmation = any(support.from_support(m) and 'SENT' in m.get('labelIds', [])
        and record.get('_confirmation_body') and support.extract_body(m.get('payload', {})).strip() == record['_confirmation_body']
        and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages)
    if not ctx.get('complete') or (not after_send and not own_confirmation and ctx['fingerprint'] != record['customer_context_fingerprint']):
        raise RuntimeError('Incomplete or changed customer context')
    order = shopify.order_by_number(record['order_number'])
    if record.get('authority') == 'us_customs_delay' and order.get('shippingAddress', {}).get('countryCode') != 'US':
        raise RuntimeError('Customs-delay standing authority is US only')
    if order.get('cancelledAt') or not support.order_request_matches(parent, order):
        raise RuntimeError('Order identity/cancellation conflict')
    verify_replacement_delivery(record, support.resolved_intent(parent, messages), order)
    if record.get('prompt') and record['prompt'] != warehouse_prompt(record):
        raise RuntimeError('Frozen warehouse prompt requires reconciliation')
    financial = shopify.graphql('query($id:ID!){order(id:$id){disputes{id status} totalReceivedSet{presentmentMoney{amount}} totalRefundedSet{presentmentMoney{amount}}}}', {'id': order['id']})['order']
    if financial['disputes'] or Decimal(financial['totalRefundedSet']['presentmentMoney']['amount']) >= Decimal(financial['totalReceivedSet']['presentmentMoney']['amount']):
        raise RuntimeError('Payment dispute or full prior refund requires review, not a new shipment')
    tracking = shopify.graphql('query($id:ID!){order(id:$id){fulfillments{displayStatus trackingInfo{number url}}}}', {'id': order['id']})['order']
    evidence = record['tracking_evidence']
    if not any(evidence['tracking_number'] == t['number'] for f in tracking['fulfillments'] for t in f['trackingInfo']):
        raise RuntimeError('Original tracking changed')
    if any(f['displayStatus'] == 'DELIVERED' for f in tracking['fulfillments']):
        raise RuntimeError('Delivered order cannot trigger a delay resend')
    if fresh_tracking:
        checked = datetime.fromisoformat(evidence['checked_at'])
        if (checked.tzinfo is None or not 0 <= (datetime.now(timezone.utc)-checked).total_seconds() <= 1200
                or evidence.get('rendered_match') is not True or evidence.get('delay_verified') is not True
                or not evidence.get('url') or not evidence.get('actual_event')):
            raise RuntimeError('Fresh rendered matched tracking must prove delay')
    return parent, messages


def configure(service, record):
    def authorizer(current, tid, operation):
        if tid != record['thread_id'] or operation not in {None, 'send', 'update'}:
            return False
        context(current, record, fresh_tracking=not bool(record.get('outgoing_message')),
                after_send=bool(record.get('confirmation_message_id')))
        return True
    service.owner_authorizer = authorizer


def plan(payload):
    if payload.get('delay_complaint_reviewed') is not True or payload.get('no_conflicting_remedy') is not True:
        raise RuntimeError('Review current delay complaint and absence of conflicting remedy')
    key = str(payload['order_number']).lstrip('#').upper()
    payload = {**payload, 'order_number': key}
    prompt = warehouse_prompt(payload)
    if 'replacement_delivery' in payload:
        payload['physical_allocation'] = physical_allocation(shopify.order_by_number(key))
    service = support.gmail_service()
    configure(service, payload)
    support.support_protection.assert_thread_actionable(service, payload['thread_id'])
    context(service, payload)
    with file_lock(STATE):
        state = read()
        if key in state['requests']:
            if state['requests'][key]['prompt'] != prompt:
                raise RuntimeError('Existing resend has different instructions; reconcile without another shipment')
            return {'status': state['requests'][key]['status'], 'request_id': key, 'new_requests': 0}
        state['requests'][key] = {**payload, 'prompt': prompt,
                                  'status': 'planned', 'created_at': now_iso()}
        atomic_json(STATE, state)
    return {'status': 'planned', 'request_id': key}


def revalidate(key):
    record = read()['requests'][key]
    service = support.gmail_service()
    configure(service, record)
    support.support_protection.assert_thread_actionable(service, record['thread_id'])
    context(service, record, fresh_tracking=not bool(record.get('outgoing_message')))
    return {'status': 'verified'}


def execute(key):
    record = read()['requests'][key]
    if record.get('confirmation_message_id'):
        return {'status': 'already_confirmed', 'emails_sent': 0}
    if not record.get('outgoing_message'):
        revalidate(key)
        env = browser_environment(STORE_RESEND_ORDER=key)
        result = subprocess.run(BROWSER_COMMAND, input=(ROOT / 'delay-resend-whatsapp.py').read_text(),
                                text=True, capture_output=True, env=env, timeout=150)
        if result.returncode:
            raise RuntimeError('Warehouse handoff unverified; reconcile journal before retry: ' + (result.stderr or result.stdout)[-1500:])
    record = read()['requests'][key]
    proof = record.get('outgoing_message', {})
    if not (proof.get('outgoing') is True and proof.get('accepted') is True and proof.get('pending') is False
            and proof.get('incoming') is False and same_message_lines(proof.get('authored'), record['prompt']) and proof.get('pre') and proof.get('full')):
        raise RuntimeError('Accepted exact warehouse instruction required before customer acknowledgement')
    service = support.gmail_service()
    configure(service, record)
    parent, messages = context(service, record, fresh_tracking=False)
    body = (support.customer_greeting(parent) + '\n\nI\'m very sorry your order ' + key +
            ' has been delayed and that you have had to chase us again. I understand how frustrating this has been.\n\n' +
            ('I have arranged for your order to be resent with express delivery and have passed the express resend instruction to our warehouse. '
             if record.get('authority') == 'customs_express_accepted' else
             'I have arranged for your order to be resent and have passed the resend instruction to our warehouse. ') +
            _public_support.expand('You will automatically receive your new tracking and shipping information once our warehouse processes the replacement.\n\nRegards,\n__SIGNATURE_NAME__'))
    if 'replacement_delivery' in record:
        body = (support.customer_greeting(parent) + '\n\nI\'m sorry order #' + key +
            ' did not reach you and for the delay in arranging your replacement.\n\n'
            'I have asked our warehouse to reship your order using the recipient name and delivery address you confirmed:\n\n' +
            '\n'.join(delivery_lines(record)) + _public_support.expand('\n\n'
            'You will automatically receive your new tracking and shipping information once our warehouse processes the replacement.\n\nRegards,\n__SIGNATURE_NAME__'))
    record['_confirmation_body'] = body
    with file_lock(STATE):
        state = read()
        state['requests'][key]['_confirmation_body'] = body
        atomic_json(STATE, state)
    # Only this exact accepted customer-authorised remedy can release its old
    # remedy-choice hold. Security/SOS and human drafts were freshly checked.
    with file_lock(support.support_cases.STATE):
        cases = support.support_cases.read()
        entry = cases['cases'].get(action_id(record['thread_id']), {})
        if entry.get('blocking_reason') == 'angry_refund':
            if any(entry.get(k) != record.get(k) for k in ('message_id', 'customer_context_fingerprint')):
                raise RuntimeError('Unrelated or changed owner hold cannot be released')
            cases['cases'].pop(action_id(record['thread_id']))
            atomic_json(support.support_cases.STATE, cases)
    existing = [m for m in messages if support.from_support(m) and 'SENT' in m.get('labelIds', [])
                and support.extract_body(m.get('payload', {})).strip() == body]
    if existing:
        outcome = {'status': 'sent', 'sent_message_id': existing[-1]['id'], 'emails_sent': 0}
    else:
        outcome = support.send_reply(service, {'thread_id': record['thread_id'], 'message_id': record['message_id'],
        'customer_context_fingerprint': record['customer_context_fingerprint'], 'send_authorized': True,
        'resolution_status': 'verified', 'escalation_required': False, 'body': body, 'delay_followup': True})
    sent = outcome.get('sent_message_id') or outcome.get('message_id')
    if outcome.get('status') not in {'sent', 'sent_label_failed'} or not sent:
        raise RuntimeError('Resend confirmation must be reconciled: ' + json.dumps(outcome))
    record['confirmation_message_id'] = sent
    ctx = support.customer_context(service, support.customer_identity(parent))
    if not ctx.get('complete'):
        raise RuntimeError('Post-send context incomplete; reconcile without another email')
    support.support_cases.record({'thread_id': record['thread_id'], 'message_id': record['message_id'],
        'customer_context_fingerprint': ctx['fingerprint'], 'disposition': 'waiting_tracking',
        'blocking_reason': 'delivery_update_promised', 'tracking_reply_message_id': sent,
        'next_action': 'Verified customer-requested delayed-order resend instruction accepted by warehouse. Obtain and verify new replacement tracking, then update customer once available. Do not resend again or inherit original parcel delay age; no physical dispatch claimed.'})
    support.file_tracking_reply(service, record['thread_id'], record['message_id'], sent)
    with file_lock(STATE):
        state = read()
        state['requests'][key].update(status='acknowledged', confirmation_message_id=sent, confirmation_body=body)
        atomic_json(STATE, state)
    return {'status': 'acknowledged', 'warehouse_accepted': True, 'email': outcome,
            'dispatch_verified': False}


if __name__ == '__main__':
    import sys
    command = sys.argv[1]
    if command == 'plan-env': result = plan(json.loads(os.environ['STORE_RESEND_PAYLOAD']))
    elif command == 'revalidate': result = revalidate(sys.argv[2])
    elif command == 'execute': result = execute(sys.argv[2])
    else: raise ValueError('Use plan-env, revalidate or execute')
    print(json.dumps(result))
