#!/usr/bin/env python3
"""Reviewed return/delay refunds, idempotent payment and verified Gmail confirmation.

The scheduled agent reviews eligibility/remedy. This handler enforces payment,
identity, exact authorised allocation and interruption safeguards. Return postage
evidence is sufficient in every market; no delivery or inspection wait is required.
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
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import uuid
from collections import Counter
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from datetime import date, datetime, timedelta, timezone
from email.utils import parseaddr
from zoneinfo import ZoneInfo
from support_runtime import action_id, atomic_json, file_lock, thread_lock, send_verified, now_iso
import support_shopify as shopify
import support_drafts

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'support-refund-actions.json'
CONFIG = shopify.WORKSPACE / 'config/email/refunds.json'


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


support = load('refund_support', 'support-inbox-drafts.py')
preview = load('refund_preview', 'support-refund-preview.py')
REFUND_FIELDS = '''id note totalRefundedSet{presentmentMoney{amount currencyCode}}
    refundLineItems(first:250){nodes{lineItem{id} quantity restockType} pageInfo{hasNextPage}}
    refundShippingLines(first:10){nodes{subtotalAmountSet{presentmentMoney{amount currencyCode}}
        taxAmountSet{presentmentMoney{amount currencyCode}}} pageInfo{hasNextPage}}
    transactions(first:20){nodes{id status kind gateway parentTransaction{id}
    amountSet{presentmentMoney{amount currencyCode}}} pageInfo{hasNextPage}}'''


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'actions': {}}


def enabled():
    if not CONFIG.exists() or json.loads(CONFIG.read_text()).get('enabled') is not True:
        raise RuntimeError('Automatic refund payments are disabled')


def verify_angry_delay_evidence(record, parent):
    """Bind the agent's severity review to actual current customer wording.

    Classification remains contextual judgment, never order age or a keyword
    inferred from our own reply. The retired cohort authority cannot replace it.
    """
    evidence = record.get('angry_delay_evidence')
    if (record.get('angry_delay_complaint_verified') is not True
            or not isinstance(evidence, dict)
            or evidence.get('message_id') != parent.get('id')
            or not str(evidence.get('review_reason', '')).strip()):
        raise ValueError('Angry delay complaint review and exact authored evidence are required; polite enquiries do not qualify')
    quote = evidence.get('authored_quote')
    headers = support.header_map(parent)
    body, _ = support.authored_body(support.extract_body(parent.get('payload', {})), headers)
    authored = headers.get('subject', '') + '\n' + body
    if not isinstance(quote, str) or not quote.strip() or quote not in authored:
        raise ValueError('Angry delay evidence must quote the current unquoted customer request')


def age_shipping_reviewed(record):
    # Retained pre-18 October plans may carry the old flag. It selects this
    # route only; every unattempted payment still uses the current threshold.
    return (record.get('delay_12_business_day_shipping_verified') is True
            or record.get('delay_13_day_shipping_verified') is True)


def elapsed_business_days(purchased, now):
    """Completed Mon-Fri days since purchase, at its AWST time of day.

    Exclude the purchase day, weekends and a partial final day. No public
    holiday calendar is configured; use the same weekday basis for all orders.
    """
    if purchased.tzinfo is None or now.tzinfo is None:
        raise ValueError('Timezone-aware purchase and current timestamps required')
    start, end = (stamp.astimezone(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))) for stamp in (purchased, now))
    last_date = end.date() - timedelta(days=end.time() < start.time())
    days = max(0, (last_date - start.date()).days)
    weeks, remainder = divmod(days, 7)
    return weeks * 5 + sum((start.weekday() + offset) % 7 < 5 for offset in range(1, remainder + 1))


def verify_delay_eligibility(record, parent):
    """Paid shipping at 12+ completed business days, or the anger route.

    Age is checked against live purchase time, never dispatch/calendar days.
    A reviewed current carrier result is required, not absence of delivery data.
    Completed payment reconciliation must not requalify or repeat a payment.
    """
    if record.get('mode') == 'owner_approved_adjustment':
        owner_adjustment_approval(record)
        return
    if not age_shipping_reviewed(record):
        return verify_angry_delay_evidence(record, parent)
    evidence = record.get('undelivered_tracking_evidence')
    if (not isinstance(evidence, dict) or evidence.get('message_id') != parent.get('id')
            or evidence.get('status') not in {'unfulfilled', 'info_received', 'in_transit',
                                              'out_for_delivery', 'ready_for_pickup', 'exception'}
            or not str(evidence.get('source', '')).strip()):
        raise ValueError('12-business-day shipping refund requires reviewed undelivered tracking evidence')
    if record.get('attempted_at'):
        return
    order = shopify.order_by_number(record['order_number'])
    now = datetime.now(timezone.utc)
    created = datetime.fromisoformat(order['createdAt'].replace('Z', '+00:00'))
    checked = datetime.fromisoformat(str(evidence.get('checked_at', '')).replace('Z', '+00:00'))
    if created.tzinfo is None or checked.tzinfo is None:
        raise ValueError('Timezone-aware purchase and tracking timestamps required')
    if elapsed_business_days(created, now) < 12:
        raise ValueError('Shipping age refund requires at least 12 business days since purchase')
    if not timedelta(0) <= now - checked <= timedelta(minutes=15):
        raise ValueError('Refresh undelivered tracking evidence before payment')
    lines = order.get('lineItems', {})
    if lines.get('pageInfo', {}).get('hasNextPage') is not False or not lines.get('nodes'):
        raise ValueError('Complete physical order evidence required')
    if any(type(i.get('requiresShipping')) is not bool or type(i.get('currentQuantity')) is not int
           for i in lines['nodes']):
        raise ValueError('Physical order quantities unavailable')
    physical = {i['id'] for i in lines['nodes'] if i['requiresShipping'] and i['currentQuantity'] > 0}
    if not physical:
        raise ValueError('Physical undelivered order required')
    for fulfillment in order.get('fulfillments', []):
        if fulfillment.get('status') == 'CANCELLED':
            continue
        connection = fulfillment.get('fulfillmentLineItems', {})
        if connection.get('pageInfo', {}).get('hasNextPage') is not False:
            raise ValueError('Complete physical shipment evidence required')
        if (any(i.get('lineItem', {}).get('id') in physical for i in connection.get('nodes', []))
                and fulfillment.get('displayStatus') == 'DELIVERED'):
            raise ValueError('Delivered physical shipment cannot receive an undelivered age refund')


def monetary_goodwill(record):
    return record.get('mode') in {'delay_goodwill', 'owner_approved_adjustment'}


def owner_adjustment_approval(record):
    """Exact owner decision, not a general exception or arbitrary percentage."""
    number = str(record['order_number']).lstrip('#').upper()
    approval = json.loads(CONFIG.read_text()).get('approved_adjustments', {}).get(number)
    if (not isinstance(approval, dict) or not approval.get('authority')
            or not ((approval.get('percentage'), approval.get('refund_shipping', False)) in
                    {('0.50', False), ('0.25', True)} or
                    (approval.get('percentage') == '1.00'
                     and approval.get('remedy') == 'injury_no_return'
                     and approval.get('refund_shipping', False) is False
                     and isinstance(approval.get('prior_refunds'), list)) or
                    (re.fullmatch(r'[0-9]+\.[0-9]{2}', str(approval.get('fixed_amount', '')))
                     and Decimal(approval['fixed_amount']) > 0
                     and approval.get('percentage') is None
                     and approval.get('refund_shipping', False) is False
                     and approval.get('warehouse_request_id')))
            or any(approval.get(k) != record.get(k) for k in
                   ('thread_id', 'message_id', 'customer_context_fingerprint'))):
        raise RuntimeError('Exact current supported owner approval required')
    return approval


def verify_fixed_handoff(approval):
    """Fixed bundle adjustments require an accepted direct correction or reviewed success."""
    if not approval.get('fixed_amount'):
        return
    import support_warehouse_inquiries as inquiries
    records = [r for r in inquiries.read()['requests']
               if r.get('request_id') == approval['warehouse_request_id']]
    if len(records) != 1:
        raise RuntimeError('Exact bundle correction handoff required')
    record = records[0]
    proof = record.get('outgoing_message', {})
    if (record.get('gmail_thread_id') != approval['thread_id']
            or record.get('gmail_message_id') != approval['message_id']
            or record.get('order_number') != approval.get('order_number')
            or record.get('group') != inquiries.GROUP
            or proof.get('authored') != approval.get('warehouse_prompt')
            or record.get('whatsapp_prompt') != approval.get('warehouse_prompt')
            or proof.get('outgoing') is not True or proof.get('accepted') is not True
            or proof.get('pending') is not False or proof.get('incoming') is not False
            or not proof.get('pre') or not proof.get('full')
            or record.get('whatsapp_message_fingerprint') != inquiries.fingerprint(proof)
            or record.get('bundle_correction_authorised') is not True
            or record.get('bundle_route') not in {'direct', 'confirmed_success'}):
        raise RuntimeError('Bundle correction is not confirmed; no refund/email')
    from support_bundle_corrections import warehouse_route
    routed = warehouse_route(record['physical_fulfilled_at'],
        datetime.fromisoformat(record['handoff_checked_at'].replace('Z', '+00:00')))
    if routed == 'outside_window' or (record['bundle_route'] == 'direct' and routed != 'direct'):
        raise RuntimeError('Bundle correction handoff was outside its authorised timing route')


def configure_owner_service(service, record):
    if record.get('mode') != 'owner_approved_adjustment':
        return
    owner_adjustment_approval(record)
    if not isinstance(service, support.support_protection.ProtectedGmail):
        return  # Offline fake APIs have no live owner-review callback.
    def authorizer(current_service, thread_id, operation):
        if thread_id != record['thread_id'] or operation not in {None, 'send', 'update'}:
            return False
        owner_adjustment_approval(record)
        messages = support.thread_messages(current_service, thread_id)
        parent = next((m for m in messages if m['id'] == record['message_id']), None)
        if not parent or any(not support.is_draft(m) and not support.from_support(m)
                and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
            raise RuntimeError('Owner-approved customer request changed')
        support_drafts.owned(current_service, messages, record['message_id'])
        ctx = support.customer_context(current_service, support.customer_identity(parent), {thread_id: messages})
        if not ctx.get('complete') or ctx['fingerprint'] != record['customer_context_fingerprint']:
            raise RuntimeError('Owner-approved conversation changed or incomplete')
        return True
    service.owner_authorizer = authorizer


def receipt_attachment_present(attachments):
    """Receipt-presence metadata only, never permission to open a file.

    Some mobile mail clients send photos as generic binary MIME. The existing
    reviewed remedy/security/context gates still apply; a filename is not
    proof of inspected contents.
    """
    return any(a.get('mime_type', '').startswith('image/')
               or a.get('mime_type') == 'application/pdf'
               or (a.get('mime_type') == 'application/octet-stream'
                   and a.get('size', 0) > 0
                   and re.fullmatch(r'[^/\\\x00]+\.(?:jpe?g|png|webp|heic|heif)',
                                    a.get('filename', ''), re.IGNORECASE))
               for a in attachments)


def context(service, record):
    support.support_protection.assert_thread_actionable(service, record['thread_id'])
    messages = support.thread_messages(service, record['thread_id'])
    parent = next((m for m in messages if m['id'] == record['message_id']), None)
    goodwill = monetary_goodwill(record)
    delivered_return = record.get('mode') == 'delivered_return'
    receipt = parent if goodwill or delivered_return else next((m for m in messages if m['id'] == record['receipt_message_id']), None)
    if not parent or not receipt or any(support.from_support(m) or support.is_draft(m) for m in (parent, receipt)):
        raise RuntimeError('Exact customer request/receipt unavailable')
    if support.customer_identity(parent) != support.customer_identity(receipt):
        raise RuntimeError('Receipt identity differs from request')
    if record.get('shipping_reference_attachment_evidence') is not None:
        if not goodwill or not shipping_attachment_reference_matches(service, parent,
                record['order_number'], record['shipping_reference_attachment_evidence']):
            raise RuntimeError('Reviewed shipping-refund attachment reference changed or is unverified')
    if any(not support.is_draft(m) and not support.from_support(m)
           and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
        raise RuntimeError('New customer request requires review')
    if delivered_return:
        quote = record.get('return_delivered_quote', '')
        authored = support.extract_body(parent.get('payload', {}))
        if not quote or quote not in authored or record.get('return_delivery_reviewed') is not True:
            raise RuntimeError('Reviewed current customer return-delivery statement required')
    if not goodwill and not delivered_return:
        attachments = support.attachment_metadata(receipt)
        if not receipt_attachment_present(attachments):
            postage = record.get('return_postage_evidence') or {}
            authored, _ = support.authored_body(support.extract_body(receipt.get('payload', {})), support.header_map(receipt))
            if (postage.get('message_id') != receipt['id']
                    or postage.get('reviewed_return_shipped') is not True
                    or postage.get('kind') not in {'shipped_statement', 'tracking_number'}
                    or not authored.strip() or postage.get('authored_body') != authored
                    or not record.get('customer_context_fingerprint')):
                raise RuntimeError('Exact reviewed customer return-postage evidence required')
            if postage['kind'] == 'tracking_number':
                number = str(postage.get('tracking_number', ''))
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 -]{5,49}', number) or number not in authored:
                    raise RuntimeError('Return tracking number absent from customer-authored message')
    if record.get('half_return_review') is not None:
        review = record['half_return_review']
        agreement = next((m for m in messages if m['id'] == review.get('agreement_message_id')), None)
        quote = review.get('agreement_quote', '')
        if (not agreement or not support.from_support(agreement) or support.is_draft(agreement)
                or support.message_timestamp(agreement) >= support.message_timestamp(receipt)
                or not quote or quote not in support.extract_body(agreement.get('payload', {}))
                or 'half' not in quote.lower()
                or support.customer_identity(parent) not in support.header_map(agreement).get('to', '').lower()):
            raise RuntimeError('Exact prior half-return agreement required')
    ctx = support.customer_context(service, support.customer_identity(parent), {record['thread_id']: messages})
    if not ctx.get('complete') or ctx['fingerprint'] != record.get('customer_context_fingerprint'):
        raise RuntimeError('Customer conversation changed or incomplete; review again')
    owned = support_drafts.owned(service, messages, record['message_id'])
    if goodwill:
        verify_delay_eligibility(record, parent)
    return parent, messages, owned


def full_bundle(payload):
    full_order = payload.get('mode') == 'full_order_return'
    if full_order and not json.loads(CONFIG.read_text()).get('full_order_return_authority'):
        raise RuntimeError('Full-order return authority unavailable')
    order = shopify.order_by_number(payload['order_number'])
    snapshot = preview.snapshot(order['id'])
    if order.get('cancelledAt') or not snapshot['refundable'] or snapshot['disputes']:
        raise RuntimeError('Cancelled, refunded or disputed order requires escalation/reconciliation')
    removed = preview.reconcile_return_refunds(snapshot)
    lines = [i for i in snapshot['lineItems']['nodes'] if i['id'] not in removed]
    extras = [i for i in lines if not ('sampleproduct' in i['title'].lower() and 'insole' in i['title'].lower())]
    if extras and not full_order:
        # Fully discounted promotional items do not reduce the refund of the
        # paid SampleProduct offer. Paid extras still require operator review.
        detail = shopify.graphql('''query($id:ID!){order(id:$id){lineItems(first:250){nodes{id
            discountedTotalSet{presentmentMoney{amount currencyCode}}
            priceAfterAllDiscountsBeforeTaxesSet{presentmentMoney{amount currencyCode}}}
            pageInfo{hasNextPage}}}}''', {'id': order['id']})['order']['lineItems']
        by_id = {i['id']: i for i in detail['nodes']}
        # Shopify still returns fully removed historical size lines. Verify
        # coverage against the complete snapshot, not the refundable subset
        # produced by strict zero-value-history reconciliation above.
        if (detail['pageInfo']['hasNextPage'] or len(by_id) != len(detail['nodes'])
                or set(by_id) != {i['id'] for i in snapshot['lineItems']['nodes']}):
            raise RuntimeError('Promotional item allocation coverage incomplete')
        currency = snapshot['presentmentCurrencyCode']
        if any(any(by_id[i['id']][field]['presentmentMoney']['currencyCode'] != currency or
                   Decimal(by_id[i['id']][field]['presentmentMoney']['amount']) != 0
                   for field in ('discountedTotalSet', 'priceAfterAllDiscountsBeforeTaxesSet'))
               for i in extras):
            raise RuntimeError('Paid non-SampleProduct products require escalation')
        lines = [i for i in lines if 'sampleproduct' in i['title'].lower() and 'insole' in i['title'].lower()]
    pairs = payload.get('bundle_pairs')
    quantity = sum(i['quantity'] for i in lines)
    if not full_order and (type(pairs) is not int or pairs not in {2, 3, 4} or quantity not in ({1, 2} if pairs == 2 else {pairs})):
        raise RuntimeError('Unsupported bundle allocation requires escalation')
    if not lines or any((not full_order and not ('sampleproduct' in i['title'].lower() and 'insole' in i['title'].lower())) or i['quantity'] != i['refundableQuantity'] for i in lines):
        raise RuntimeError('Mixed products or partially refunded allocation requires escalation')
    if full_order and not any('sampleproduct' in i['title'].lower() and 'insole' in i['title'].lower() for i in lines):
        raise RuntimeError('Full-order SampleProduct return required')
    include_shipping = ((payload.get('mode') == 'delivered_return' and payload.get('return_postage_raised') is True)
                        and Decimal(snapshot['totalRefundedSet']['presentmentMoney']['amount']) == 0
                        and Decimal(snapshot['totalShippingPriceSet']['presentmentMoney']['amount']) > 0)
    selection = {'order_number': payload['order_number'], 'refund_shipping': include_shipping,
        'line_items': [{'line_item_id': i['id'], 'quantity': i['quantity']} for i in lines]}
    result = preview.preview(selection)
    if set(result['blockers']) != {'refund_policy_not_finalised'}:
        raise RuntimeError('Refund calculation has unresolved payment blockers')
    # The preview's policy flag is superseded only for this enabled, reviewed scope.
    money = result['suggestion']['amountSet']['presentmentMoney']
    received = snapshot['totalReceivedSet']['presentmentMoney']
    shipping = snapshot['totalShippingPriceSet']['presentmentMoney']
    if not (money['currencyCode'] == received['currencyCode'] == shipping['currencyCode']):
        raise RuntimeError('Original currency mismatch')
    if Decimal(money['amount']) > Decimal(received['amount']) - (Decimal('0') if include_shipping else Decimal(shipping['amount'])):
        raise RuntimeError('Refund exceeds original product payment excluding shipping')
    if (extras or full_order) and Decimal(money['amount']) != Decimal(received['amount']) - (Decimal('0') if include_shipping else Decimal(shipping['amount'])):
        raise RuntimeError('Paid SampleProduct refund does not cover the full product payment')
    if include_shipping:
        detail = shopify.graphql('''query($id:ID!){order(id:$id){updatedAt suggestedRefund(refundShipping:true){shipping{amountSet{presentmentMoney{amount currencyCode}} taxSet{presentmentMoney{amount currencyCode}}}}}}''', {'id': order['id']})['order']
        if detail['updatedAt'] != result['order_updated_at']:
            raise RuntimeError('Shipping allocation changed')
        ship = detail['suggestedRefund']['shipping']
        if any(ship[field]['presentmentMoney']['currencyCode'] != money['currencyCode']
               for field in ('amountSet', 'taxSet')):
            raise RuntimeError('Shipping refund currency mismatch')
        result.update(shipping_input={'fullRefund': True}, shipping_expected={
            'subtotal': ship['amountSet']['presentmentMoney']['amount'],
            'tax': ship['taxSet']['presentmentMoney']['amount'], 'currencyCode': money['currencyCode']})
    return order, result


def approved_partial_return(payload):
    """Pinned allocation or reviewed agreed half-return; never a caller amount."""
    number = str(payload['order_number']).lstrip('#').upper()
    config = json.loads(CONFIG.read_text())
    approval = config.get('approved_partial_returns', {}).get(number)
    review = payload.get('half_return_review')
    if approval is None and isinstance(review, dict) and config.get('half_return_authority'):
        if (review.get('reviewed') is not True or type(review.get('bundle_pairs')) is not int
                or review['bundle_pairs'] not in {2, 4}
                or type(review.get('returned_pairs')) is not int
                or type(review.get('retained_pairs')) is not int
                or review['returned_pairs'] * 2 != review['bundle_pairs']
                or review['retained_pairs'] != review['returned_pairs']):
            raise RuntimeError('Reviewed half-return quantities required')
        order, calculation = full_bundle({**payload, 'bundle_pairs': review['bundle_pairs']})
        money = calculation['suggestion']['amountSet']['presentmentMoney']
        approval = dict(authority=config['half_return_authority'], order_id=order['id'],
            currency=money['currencyCode'], original_product_payment=money['amount'],
            amount=str((Decimal(money['amount']) / 2).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
            bundle_pairs=review['bundle_pairs'], trigger='postage_receipt_image_or_pdf',
            returned_lines=[], retained_lines=[])
    if (not isinstance(approval, dict) or not approval.get('authority') or
            approval.get('trigger') != 'postage_receipt_image_or_pdf'):
        raise RuntimeError('Partial return requires a pinned owner approval')
    order, calculation = full_bundle({**payload, 'bundle_pairs': approval['bundle_pairs']})
    if order['id'] != approval['order_id'] or order['shippingAddress']['countryCode'] != 'AU':
        raise RuntimeError('Approved partial-return order/destination changed')
    money = calculation['suggestion']['amountSet']['presentmentMoney']
    target = Decimal(approval['amount'])
    capacity = Decimal(money['amount'])
    if (money['currencyCode'] != approval['currency'] or
            capacity != Decimal(approval['original_product_payment']) or
            not target.is_finite() or not Decimal('0') < target < capacity):
        raise RuntimeError('Approved partial-return payment/currency changed')
    allocation = approval['returned_lines'] + approval['retained_lines']
    if not (review is not None and number not in config.get('approved_partial_returns', {})) and (not approval['returned_lines'] or not approval['retained_lines'] or
            any(type(i['quantity']) is not int or i['quantity'] <= 0 for i in allocation) or
            len({i['line_item_id'] for i in allocation}) != len(allocation) or
            sorted((i['line_item_id'], i['quantity']) for i in allocation) !=
            sorted((i['lineItemId'], i['quantity']) for i in calculation['line_items'])):
        raise RuntimeError('Approved partial-return physical allocation changed')
    transactions, remaining, seen = [], target, set()
    for transaction in calculation['suggestion']['suggestedTransactions']:
        parent = transaction.get('parentTransaction') or {}
        amount = transaction['amountSet']['presentmentMoney']
        available = Decimal(amount['amount'])
        if (not parent.get('id') or parent['id'] in seen or parent.get('status') != 'SUCCESS' or
                parent.get('kind') not in {'SALE', 'CAPTURE'} or not transaction.get('gateway') or
                amount['currencyCode'] != approval['currency'] or not available.is_finite() or available < 0):
            raise RuntimeError('Approved partial-return original payment unverified')
        seen.add(parent['id'])
        take = min(remaining, available)
        if take > 0:
            transactions.append({**transaction, 'amountSet': {'presentmentMoney': {
                'amount': str(take), 'currencyCode': approval['currency']}}})
            remaining -= take
    if remaining != 0:
        raise RuntimeError('Approved partial-return payment capacity insufficient')
    # Promo lines carry zero value. Refund money without falsely returning the
    # retained paid lines or restocking goods not physically received.
    return order, {**calculation, 'line_items': [], 'returned_lines': approval['returned_lines'],
        'retained_lines': approval['retained_lines'], 'owner_authority': approval['authority'],
        'suggestion': {'amountSet': {'presentmentMoney': {
            'amount': str(target), 'currencyCode': approval['currency']}},
            'suggestedTransactions': transactions}}


def refund_calculation(payload):
    if monetary_goodwill(payload):
        return delay_goodwill(payload)
    if payload.get('mode') == 'approved_partial_return':
        return approved_partial_return(payload)
    return full_bundle(payload)


def email_minor_typo_matches(actual, expected):
    """Exact or one insertion/deletion/substitution/adjacent transposition."""
    actual, expected = actual.strip().casefold(), expected.strip().casefold()
    if not all(re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', v) for v in (actual, expected)):
        return False
    if actual == expected:
        return True
    if len(actual) == len(expected):
        changed = [i for i, (a, b) in enumerate(zip(actual, expected)) if a != b]
        return (len(changed) == 1 or (len(changed) == 2 and changed[1] == changed[0] + 1
                and actual[changed[0]] == expected[changed[1]]
                and actual[changed[1]] == expected[changed[0]]))
    if abs(len(actual) - len(expected)) != 1:
        return False
    shorter, longer = sorted((actual, expected), key=len)
    first = next((i for i, (a, b) in enumerate(zip(shorter, longer)) if a != b), len(shorter))
    return shorter[first:] == longer[first + 1:]


def stated_purchase_date(text, parent):
    """Only an explicit ISO or named-month date, never guessed numeric dates."""
    value = text.strip().casefold().replace('.', '')
    try:
        if re.fullmatch(r'\d{4}-\d{2}-\d{2}', value):
            return date.fromisoformat(value)
        match = re.fullmatch(r'([a-z]+)\s*(\d{1,2})(?:st|nd|rd|th)?(?:,?\s+(\d{4}))?', value)
        if not match:
            return None
        months = {name: i for i, names in enumerate((('jan', 'january'), ('feb', 'february'),
            ('mar', 'march'), ('apr', 'april'), ('may',), ('jun', 'june'), ('jul', 'july'),
            ('aug', 'august'), ('sep', 'sept', 'september'), ('oct', 'october'),
            ('nov', 'november'), ('dec', 'december')), 1) for name in names}
        received = datetime.fromtimestamp(support.message_timestamp(parent) / 1000, ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).date()
        year = int(match[3]) if match[3] else received.year
        result = date(year, months[match[1]], int(match[2]))
        if not match[3] and result > received:
            result = result.replace(year=year - 1)
        return result
    except (ValueError, KeyError, OverflowError):
        return None


def shipping_identity_matches(parent, order, evidence):
    """Owner-authorised full-name/email/date route, with complete unique lookup."""
    if not isinstance(evidence, dict):
        return False
    name, date_text = evidence.get('name'), evidence.get('purchase_date_text')
    if not isinstance(name, str) or not isinstance(date_text, str) or not name.strip() or not date_text.strip():
        return False
    normal_name = lambda v: ' '.join(str(v or '').casefold().split())
    headers = support.header_map(parent)
    body, form = support.authored_body(support.extract_body(parent.get('payload', {})), headers)
    authored = headers.get('subject', '') + '\n' + body
    supplied_name = (form or {}).get('name') or parseaddr(headers.get('from', ''))[0]
    if normal_name(name) != normal_name(supplied_name):
        # A customer's explicitly stated full name can also be in their body.
        if not re.search(r'(?<!\w)' + re.escape(normal_name(name)) + r'(?!\w)', normal_name(body)):
            return False
    if not re.search(r'(?<!\w)' + re.escape(date_text.casefold()) + r'(?!\w)', authored.casefold()):
        return False
    purchase_date = stated_purchase_date(date_text, parent)
    if purchase_date is None or purchase_date.isoformat() != evidence.get('purchase_date'):
        return False
    email = support.customer_identity(parent)
    def matches(candidate):
        customer = candidate.get('customer') or {}
        if normal_name(name) != normal_name(str(customer.get('firstName') or customer.get('first_name') or '')
                                            + ' ' + str(customer.get('lastName') or customer.get('last_name') or '')):
            return False
        if not any(email_minor_typo_matches(email, str(value or ''))
                   for value in (candidate.get('email') or candidate.get('order_email'), customer.get('email'))):
            return False
        try:
            created = datetime.fromisoformat(str(candidate.get('createdAt') or candidate.get('created_at')).replace('Z', '+00:00'))
            return created.tzinfo is not None and created.astimezone(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).date() == purchase_date
        except ValueError:
            return False
    if not matches(order):
        return False
    completed = subprocess.run(['node', str(shopify.WORKSPACE / 'STORE/API/shopify/support-order-lookup.mjs'),
        '--name', name.strip(), '--email', email], capture_output=True, text=True, timeout=90, check=True)
    lookup = json.loads(completed.stdout)
    if lookup.get('status') != 'ok' or lookup.get('search_complete') is not True:
        raise RuntimeError('Shipping-refund identity lookup incomplete')
    candidates = [candidate for candidate in lookup.get('orders', []) if matches(candidate)]
    return len(candidates) == 1 and candidates[0].get('order_id') == order['id']


def shipping_attachment_reference_matches(service, parent, number, evidence):
    """Disabled by Owner's 18 October inbound attachment restriction.

    Do not fetch/hash customer screenshots or PDFs as an identity workaround.
    Resolve a reference from permitted message/order context instead; an unknown
    identity stays unresolved. Receipt-only PDF preview is not this old route.
    """
    return False


def refund_identity_matches(parent, order, record=None, service=None):
    if support.order_request_matches(parent, order):
        return True
    if record and service is not None and record.get('mode') == 'approved_partial_return':
        number = str(order['name']).lstrip('#').upper()
        approval = json.loads(CONFIG.read_text()).get('approved_partial_returns', {}).get(number, {})
        if (approval.get('order_id') == order['id'] and record['thread_id'] == approval.get('return_instructions_thread_id')):
            # A receipt-only reply may omit quoted text and the order number.
            # Preserve the verified authored reference in this pinned thread,
            # not a name-only association or another sender's request.
            messages = support.thread_messages(service, record['thread_id'])
            if any(not support.from_support(m) and not support.is_draft(m) and
                   support.customer_identity(m) == support.customer_identity(parent) and
                   support.message_timestamp(m) <= support.message_timestamp(parent) and
                   support.order_request_matches(m, order) for m in messages):
                return True
    return bool(record and record.get('mode') == 'delay_goodwill' and (
        (service is not None and shipping_attachment_reference_matches(service, parent,
            order['name'], record.get('shipping_reference_attachment_evidence')))
        or shipping_identity_matches(parent, order, record.get('shipping_identity_evidence'))))


def delay_goodwill(payload):
    """One order-scoped goodwill payment, never a product return/restock."""
    order = shopify.order_by_number(payload['order_number'])
    snap = preview.snapshot(order['id'])
    owner = payload.get('mode') == 'owner_approved_adjustment'
    approval = owner_adjustment_approval(payload) if owner else None
    if order.get('cancelledAt') or not snap['refundable'] or (snap['refunds'] and not owner) or snap['disputes']:
        raise RuntimeError('Cancelled, refunded or disputed order requires reconciliation/review')
    currency = snap['presentmentCurrencyCode']
    def amount(field):
        money = snap[field]['presentmentMoney']
        if money['currencyCode'] != currency:
            raise RuntimeError('Original currency mismatch')
        value = Decimal(money['amount'])
        if not value.is_finite() or value < 0:
            raise RuntimeError('Invalid original payment amount')
        return value
    received, shipping = amount('totalReceivedSet'), amount('totalShippingPriceSet')
    previous = amount('totalRefundedSet')
    if (previous != 0 and not owner) or amount('totalOutstandingSet') != 0 or received <= 0:
        raise RuntimeError('Prior refund, unpaid or outstanding payment requires review')
    if owner:
        if (order['id'] != approval['order_id'] or currency != approval['currency']
                or received != Decimal(approval['original_paid'])):
            raise RuntimeError('Owner-approved original order/payment changed')
        verify_fixed_handoff(approval)
        prior = shopify.graphql('query($id:ID!){order(id:$id){updatedAt refunds{' + REFUND_FIELDS + '}}}',
                               {'id': order['id']})['order']
        expected = approval.get('prior_refunds', [])
        zero_adjustments_only = (approval.get('remedy') == 'injury_no_return'
                                 and previous == 0 and bool(snap['refunds']))
        if zero_adjustments_only:
            # An order edit can leave a $0 Refund without a payment. Reuse the
            # return planner's strict complete-history/obsolete-line checks;
            # never skip transaction checks merely because a total is zero.
            preview.reconcile_zero_value_adjustments(snap)
        observed = []
        for refund in prior['refunds']:
            tx = refund['transactions']
            if (refund['refundLineItems']['pageInfo']['hasNextPage'] or
                    (refund['refundLineItems']['nodes'] and approval.get('remedy') != 'injury_no_return')
                    or tx['pageInfo']['hasNextPage'] or (not tx['nodes'] and not zero_adjustments_only)
                    or any(t['status'] != 'SUCCESS' or t['kind'] != 'REFUND' for t in tx['nodes'])):
                raise RuntimeError('Previous refund needs complete settled reconciliation')
            money = refund['totalRefundedSet']['presentmentMoney']
            if money['currencyCode'] != currency or any(
                    t['amountSet']['presentmentMoney']['currencyCode'] != currency for t in tx['nodes']) or sum(Decimal(t['amountSet']['presentmentMoney']['amount'])
                    for t in tx['nodes']) != Decimal(money['amount']):
                raise RuntimeError('Previous refund transaction mismatch')
            observed.append({'id': refund['id'], 'amount': money['amount'], 'currency': money['currencyCode']})
        if (prior['updatedAt'] != snap['updatedAt'] or observed != expected
                or sum((Decimal(r['amount']) for r in observed), Decimal('0')) != previous):
            raise RuntimeError('Owner-approved previous refund allocation changed')
    paid_shipping = shipping > 0 and not owner
    if age_shipping_reviewed(payload) and not paid_shipping:
        raise ValueError('12-business-day age rule refunds paid shipping only; free-shipping goodwill still requires anger review')
    # Shopify calculates shipping taxes and original-payment allocation. For
    # free shipping use the full suggested refund only as payment capacity;
    # no product line quantities are included in the actual goodwill refund.
    fields = '''amountSet{presentmentMoney{amount currencyCode}}
        maximumRefundableSet{presentmentMoney{amount currencyCode}}
        shipping{amountSet{presentmentMoney{amount currencyCode}} taxSet{presentmentMoney{amount currencyCode}}}
        suggestedTransactions{kind gateway amountSet{presentmentMoney{amount currencyCode}}
        parentTransaction{id status kind}}'''
    result = shopify.graphql('''query($id:ID!,$full:Boolean!){order(id:$id){updatedAt
        suggestedRefund(refundLineItems:[],refundShipping:true,suggestFullRefund:$full,
        refundMethodAllocation:ORIGINAL_PAYMENT_METHODS){''' + fields + '}}}',
        {'id': order['id'], 'full': not paid_shipping})['order']
    if result['updatedAt'] != snap['updatedAt']:
        raise RuntimeError('Order changed during goodwill calculation')
    suggestion = result['suggestedRefund']
    if not suggestion:
        raise RuntimeError('Shopify goodwill calculation unavailable')
    for money in (suggestion['amountSet']['presentmentMoney'],
                  suggestion['maximumRefundableSet']['presentmentMoney']):
        if money['currencyCode'] != currency:
            raise RuntimeError('Goodwill calculation currency mismatch')
    if paid_shipping:
        ship = suggestion['shipping']
        for field in ('amountSet', 'taxSet'):
            if ship[field]['presentmentMoney']['currencyCode'] != currency:
                raise RuntimeError('Shipping refund currency mismatch')
        ship_subtotal = Decimal(ship['amountSet']['presentmentMoney']['amount'])
        ship_tax = Decimal(ship['taxSet']['presentmentMoney']['amount'])
        target = Decimal(suggestion['amountSet']['presentmentMoney']['amount'])
        if ship_subtotal <= 0 or ship_tax < 0 or target != ship_subtotal + ship_tax:
            raise RuntimeError('Shipping-only refund calculation mismatch')
    else:
        # __STORE_NAME__ supported presentment currencies use two decimal places.
        if currency not in {'AUD', 'USD', 'CAD', 'NZD', 'GBP', 'EUR'}:
            raise RuntimeError('Currency precision requires review')
        target = (Decimal(approval['fixed_amount']) if owner and approval.get('fixed_amount') else
                  (received * Decimal(approval['percentage'] if owner else '0.15')).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
        if owner and approval.get('remedy') == 'injury_no_return':
            # Full injury remedy is a cumulative target, not another full payment.
            target = received - previous
        if owner and approval.get('fixed_amount') and received - previous - target != Decimal(approval['target_net_paid']):
            raise RuntimeError('Fixed adjustment does not produce the authorised final net payment')
        ship_subtotal = ship_tax = Decimal('0')
        if owner and approval.get('refund_shipping') is True:
            if snap['refunds'] or previous != 0:
                raise RuntimeError('Combined owner shipping adjustment requires no prior refund')
            shipping_result = shopify.graphql('''query($id:ID!,$full:Boolean!){order(id:$id){updatedAt
                suggestedRefund(refundLineItems:[],refundShipping:true,suggestFullRefund:$full,
                refundMethodAllocation:ORIGINAL_PAYMENT_METHODS){''' + fields + '}}}',
                {'id': order['id'], 'full': False})['order']
            if shipping_result['updatedAt'] != snap['updatedAt'] or not shipping_result['suggestedRefund']:
                raise RuntimeError('Owner shipping calculation changed or unavailable')
            shipping_suggestion = shipping_result['suggestedRefund']
            ship = shipping_suggestion['shipping']
            if any(ship[k]['presentmentMoney']['currencyCode'] != currency for k in ('amountSet', 'taxSet')):
                raise RuntimeError('Owner shipping currency mismatch')
            ship_subtotal = Decimal(ship['amountSet']['presentmentMoney']['amount'])
            ship_tax = Decimal(ship['taxSet']['presentmentMoney']['amount'])
            shipping_total = shipping_suggestion['amountSet']['presentmentMoney']
            if (not ship_subtotal.is_finite() or not ship_tax.is_finite() or ship_subtotal <= 0 or ship_tax < 0
                    or shipping_total['currencyCode'] != currency
                    or Decimal(shipping_total['amount']) != ship_subtotal + ship_tax):
                raise RuntimeError('Owner shipping allocation mismatch')
            target += ship_subtotal + ship_tax
            paid_shipping = True
    maximum = Decimal(suggestion['maximumRefundableSet']['presentmentMoney']['amount'])
    capacity = Decimal(suggestion['amountSet']['presentmentMoney']['amount'])
    if not target.is_finite() or not 0 < target <= min(received, maximum, capacity):
        raise RuntimeError('Goodwill refund exceeds available original payment')
    transactions, seen = [], set()
    remaining = target
    capacity_total = Decimal('0')
    for transaction in suggestion['suggestedTransactions']:
        parent = transaction.get('parentTransaction') or {}
        money = transaction['amountSet']['presentmentMoney']
        available = Decimal(money['amount'])
        if (not parent.get('id') or parent['id'] in seen or parent.get('status') != 'SUCCESS'
                or parent.get('kind') not in {'SALE', 'CAPTURE'} or transaction.get('kind') not in {'REFUND', 'SUGGESTED_REFUND'}
                or not transaction.get('gateway') or money['currencyCode'] != currency
                or not available.is_finite() or available < 0):
            raise RuntimeError('Original payment allocation unverified')
        seen.add(parent['id'])
        capacity_total += available
        take = min(remaining, available)
        if take > 0:
            transactions.append({**transaction, 'amountSet': {'presentmentMoney': {
                'amount': str(take), 'currencyCode': currency}}})
            remaining -= take
    if remaining != 0 or capacity_total != capacity:
        raise RuntimeError('Original payment capacity/allocation mismatch')
    return order, {'order_id': order['id'], 'order_updated_at': result['updatedAt'],
        'line_items': [], 'refund_shipping': paid_shipping,
        'shipping_input': {'fullRefund': True} if paid_shipping else {'fullRefund': False, 'amount': '0.00'},
        'shipping_expected': {'subtotal': str(ship_subtotal), 'tax': str(ship_tax), 'currencyCode': currency},
        'remedy': ('owner_fixed_adjustment' if approval.get('fixed_amount') else
                   'owner_shipping_plus_25_percent' if paid_shipping else 'owner_additional_50_percent')
            if owner else ('shipping_fee' if paid_shipping else 'free_shipping_15_percent'),
        'suggestion': {'amountSet': {'presentmentMoney': {'amount': str(target), 'currencyCode': currency}},
            'suggestedTransactions': transactions}, 'mutations': 0}


def plan(service, payload):
    enabled()
    mode = payload.get('mode', 'full_bundle_return')
    if mode not in {'full_order_return', 'full_bundle_return', 'delivered_return', 'delay_goodwill', 'approved_partial_return', 'owner_approved_adjustment'}:
        raise ValueError('Unsupported refund mode')
    goodwill = monetary_goodwill(payload)
    configure_owner_service(service, payload)
    required = ('eligibility_verified', 'refund_remedy_verified', 'no_exceptions') if (mode == 'owner_approved_adjustment' and (owner_adjustment_approval(payload).get('fixed_amount') or owner_adjustment_approval(payload).get('remedy') == 'injury_no_return')) else ('delay_complaint_reviewed', 'tracking_facts_verified', 'no_exceptions') if goodwill else (
                'eligibility_verified', 'refund_remedy_verified', 'receipt_reviewed', 'no_exceptions')
    if mode == 'delivered_return':
        required = ('return_delivery_reviewed', 'eligibility_verified', 'refund_remedy_verified', 'full_bundle_return', 'no_exceptions')
    if mode == 'full_bundle_return':
        required += ('full_bundle_return',)
    if mode == 'full_order_return':
        required += ('full_bundle_return', 'no_retained_items_reviewed')
    elif mode == 'approved_partial_return' and payload.get('full_bundle_return') is True:
        raise ValueError('Do not attest a full-bundle return for an approved partial return')
    if any(payload.get(k) is not True for k in required) or not str(payload.get('eligibility_evidence', '')).strip():
        raise ValueError('Delay severity/tracking/exception review required' if goodwill else
                         'Eligibility, receipt, full-bundle remedy and absence of exceptions require review')
    order = shopify.order_by_number(payload['order_number'])
    if goodwill and (not isinstance(payload.get('tracking_body'), str) or not payload['tracking_body'].strip()
                     or order['name'].lstrip('#') not in payload['tracking_body']):
        raise ValueError('Reviewed factual tracking reply must include the verified order number')
    if goodwill:
        support.validate_plain_reply(payload['tracking_body'])
    owner_key = ('owner-approved-injury-full-refund' if mode == 'owner_approved_adjustment'
                 and owner_adjustment_approval(payload).get('remedy') == 'injury_no_return' else
                 'owner-approved-fixed-adjustment' if mode == 'owner_approved_adjustment'
                 and owner_adjustment_approval(payload).get('fixed_amount') else
                 'owner-approved-shipping-plus-25-percent' if mode == 'owner_approved_adjustment'
                 and owner_adjustment_approval(payload).get('refund_shipping') is True else 'owner-approved-50-percent')
    key = action_id(owner_key if mode == 'owner_approved_adjustment' else
                    ('delay-goodwill-refund' if goodwill else 'full-bundle-refund'), order['id'])
    with file_lock(STATE):
        state = read()
        if key in state['actions']:
            existing = state['actions'][key]
            if (existing['status'] == 'planned' and not existing.get('attempted_at')
                    and age_shipping_reviewed(existing)
                    and age_shipping_reviewed(payload)):
                # Refresh reviewed tracking evidence only, never the payment
                # identity, frozen customer copy, allocation or idempotency key.
                unchanged = ('thread_id', 'message_id', 'customer_context_fingerprint', 'tracking_body')
                if any(existing.get(k) != payload.get(k) for k in unchanged):
                    raise RuntimeError('Existing age-refund request/copy changed; no automatic plan replacement')
                parent, _, _ = context(service, payload)
                if not refund_identity_matches(parent, order, payload, service):
                    raise RuntimeError('Order identity unverified')
                _, calculation = refund_calculation(payload)
                if calculation != existing['preview']:
                    raise RuntimeError('Existing age-refund calculation changed; no automatic plan replacement')
                existing.update(undelivered_tracking_evidence=dict(payload['undelivered_tracking_evidence']),
                                eligibility_evidence=payload['eligibility_evidence'])
                atomic_json(STATE, state)
            return {'status': existing['status'], 'plan_id': key, 'thread_id': existing['thread_id'],
                    'next_action': 'execute-env reconciles the existing intent; do not create another refund', 'mutations': 0}
        if any(r.get('order_id') == order['id'] and r.get('status') != 'confirmed'
               for r in state['actions'].values()):
            raise RuntimeError('Another refund plan for this order requires reconciliation first')
        parent, messages, _ = context(service, payload)
        if not refund_identity_matches(parent, order, payload, service):
            raise RuntimeError('Order identity unverified')
        order, calculation = refund_calculation(payload)
        if not refund_identity_matches(parent, order, payload, service):
            raise RuntimeError('Order identity changed')
        if (not support.order_request_matches(parent, order)
                and not calculation.get('refund_shipping') and mode != 'approved_partial_return'):
            raise RuntimeError('Name/email/date exception authorises shipping-only refunds')
        owner_copy = payload.get('owner_confirmation_template')
        if owner_copy is not None:
            if (not goodwill or not calculation['refund_shipping'] or
                    not str(payload.get('owner_authority', '')).strip() or
                    not isinstance(owner_copy, str) or owner_copy.count('{refund_sentence}') != 1 or
                    order['name'].lstrip('#') not in owner_copy or
                    any(word in owner_copy.lower() for word in ('refunded', 'processed', 'initiated'))):
                raise ValueError('Owner-directed copy requires paid shipping, explicit authority and one evidence-derived refund sentence')
            support.validate_plain_reply(owner_copy)
        keys = ('thread_id', 'message_id', 'customer_context_fingerprint', 'order_number', 'eligibility_evidence')
        keys += (('tracking_body',) if goodwill else ('receipt_message_id',)
                 if mode == 'approved_partial_return' else ('receipt_message_id', 'bundle_pairs'))
        record = {k: payload[k] for k in keys}
        if payload.get('return_postage_evidence') is not None:
            record['return_postage_evidence'] = dict(payload['return_postage_evidence'])
        if payload.get('half_return_review') is not None:
            record['half_return_review'] = dict(payload['half_return_review'])
        if mode == 'delivered_return':
            record.update(return_delivery_reviewed=True, return_delivered_quote=payload['return_delivered_quote'],
                          return_postage_raised=payload.get('return_postage_raised') is True)
        if goodwill:
            for field in ('angry_delay_complaint_verified', 'angry_delay_evidence',
                          'delay_12_business_day_shipping_verified',
                          'delay_13_day_shipping_verified', 'undelivered_tracking_evidence'):
                if field in payload:
                    record[field] = payload[field]
        if payload.get('shipping_identity_evidence') is not None:
            record['shipping_identity_evidence'] = dict(payload['shipping_identity_evidence'])
        if payload.get('shipping_reference_attachment_evidence') is not None:
            record['shipping_reference_attachment_evidence'] = dict(payload['shipping_reference_attachment_evidence'])
        if owner_copy is not None:
            record.update(owner_confirmation_template=owner_copy, owner_authority=payload['owner_authority'])
        record['mode'] = mode
        if mode == 'full_order_return':
            record['no_retained_items_reviewed'] = True
        record.update(status='planned', order_id=order['id'], preview=calculation,
            customer_email=support.customer_identity(parent), idempotency_key=str(uuid.uuid4()), created_at=now_iso())
        state['actions'][key] = record
        atomic_json(STATE, state)
        return {'status': 'planned', 'plan_id': key, 'thread_id': record['thread_id'],
                'amount': calculation['suggestion']['amountSet']['presentmentMoney'],
                'refund_shipping': calculation['refund_shipping'], 'mutations': 0}


def saved_refund(record):
    refunds = shopify.graphql('query($id:ID!){order(id:$id){refunds{' + REFUND_FIELDS + '}}}',
                            {'id': record['order_id']})['order']['refunds']
    marker = payment_marker(record)
    matches = [r for r in refunds if r['id'] == record.get('refund_id') or r.get('note') == marker]
    if len(matches) != 1:
        raise RuntimeError('Refund outcome unknown; never repeat payment, escalate reconciliation')
    refund = matches[0]
    p = record['preview']
    money = p['suggestion']['amountSet']['presentmentMoney']
    actual = refund['totalRefundedSet']['presentmentMoney']
    if actual['currencyCode'] != money['currencyCode']:
        raise RuntimeError('Saved refund amount/currency mismatch')
    for field in ('refundLineItems', 'refundShippingLines', 'transactions'):
        if refund[field]['pageInfo']['hasNextPage']:
            raise RuntimeError('Refund verification coverage incomplete')
    expected_lines = sorted((i['lineItemId'], i['quantity'], 'NO_RESTOCK') for i in p['line_items'])
    actual_lines = sorted((i['lineItem']['id'], i['quantity'], i['restockType']) for i in refund['refundLineItems']['nodes'])
    shipping_lines = refund['refundShippingLines']['nodes']
    if expected_lines != actual_lines:
        raise RuntimeError('Saved refund item/shipping allocation differs')
    if p.get('refund_shipping'):
        expected = p['shipping_expected']
        if not shipping_lines:
            raise RuntimeError('Saved refund shipping allocation missing')
        for field, value in (('subtotalAmountSet', expected['subtotal']), ('taxAmountSet', expected['tax'])):
            if (any(i[field]['presentmentMoney']['currencyCode'] != expected['currencyCode'] for i in shipping_lines)
                    or sum((Decimal(i[field]['presentmentMoney']['amount']) for i in shipping_lines), Decimal('0')) != Decimal(value)):
                raise RuntimeError('Saved refund shipping allocation differs')
    elif shipping_lines:
        raise RuntimeError('Saved refund item/shipping allocation differs')
    expected_tx = Counter((t['parentTransaction']['id'], t['gateway'], Decimal(t['amountSet']['presentmentMoney']['amount']),
                           money['currencyCode']) for t in p['suggestion']['suggestedTransactions'])
    tx = refund['transactions']['nodes']
    actual_tx = Counter(((t.get('parentTransaction') or {}).get('id'), t['gateway'],
                        Decimal(t['amountSet']['presentmentMoney']['amount']),
                        t['amountSet']['presentmentMoney']['currencyCode']) for t in tx)
    if not tx or actual_tx != expected_tx or any(t['kind'] != 'REFUND' or t['status'] not in {'SUCCESS', 'PENDING'} for t in tx):
        raise RuntimeError('Refund transaction failed, unavailable or mismatched; escalate without retry')
    # Shopify excludes PENDING transactions from totalRefundedSet until they
    # settle. Verify the completed total separately from the full transaction
    # allocation so a pending payment can receive the approved "initiated"
    # confirmation without weakening amount or duplicate-payment checks.
    completed_total = sum((Decimal(t['amountSet']['presentmentMoney']['amount'])
                           for t in tx if t['status'] == 'SUCCESS'), Decimal('0'))
    if Decimal(actual['amount']) != completed_total:
        raise RuntimeError('Saved refund amount/currency mismatch')
    return refund, 'SUCCESS' if all(t['status'] == 'SUCCESS' for t in tx) else 'PENDING'


def payment_marker(record):
    prefix = (_public_support.expand('__STORE_NAME__ owner-approved adjustment ') if record.get('mode') == 'owner_approved_adjustment'
              else _public_support.expand('__STORE_NAME__ delay-goodwill ') if record.get('mode') == 'delay_goodwill'
              else _public_support.expand('__STORE_NAME__ auto-return '))
    return prefix + record['idempotency_key']


def settle_owner_followthrough(service, record):
    if record.get('mode') != 'owner_approved_adjustment':
        return
    owner_adjustment_approval(record)
    support.support_protection.assert_thread_unprotected(service, record['thread_id'])
    messages = support.thread_messages(service, record['thread_id'])
    followup_id = support.followup_label_id(service)
    if not any('INBOX' in m.get('labelIds', []) or
               (followup_id and followup_id in m.get('labelIds', [])) for m in messages):
        if support.support_cases.read()['cases'].get(action_id(record['thread_id'])):
            support.support_cases.close(record['thread_id'], outside_inbox=True)
        return  # Never resurrect archived work during settlement reconciliation.
    parent = next((m for m in messages if m['id'] == record['message_id']), None)
    sent = next((m for m in messages if m['id'] == record.get('confirmation_message_id')), None)
    if not parent or not sent or 'SENT' not in sent.get('labelIds', []) or 'TRASH' in sent.get('labelIds', []):
        raise RuntimeError('Owner refund follow-through requires unchanged customer request and retained Sent confirmation')
    if any(not support.from_support(m) and not support.is_draft(m)
           and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
        support.support_cases.release_resolved_owner_refund(record)
        return  # Later inbound remains Inbox work, not authority for another payment/email.
    ctx = support.customer_context(service, record['customer_email'], {record['thread_id']: messages})
    if not ctx.get('complete'):
        raise RuntimeError('Owner refund delivery follow-through needs complete current context')
    if owner_adjustment_approval(record).get('remedy') == 'injury_no_return':
        support.file_resolved_case(service, {'same_issue_verified': True,
            'resolution_evidence': 'Verified full original-payment refund, sympathetic Sent reply and no return required',
            'customer_email': record['customer_email'], 'resolution_message_id': record['confirmation_message_id'],
            'order_identity_evidence': {'order_number': record['order_number']},
            'threads': [{'thread_id': record['thread_id'], 'message_ids': [m['id'] for m in messages]}]})
        return
    support.support_cases.owner_refund_followthrough(record, ctx['fingerprint'])
    support.file_tracking_reply(service, record['thread_id'], record['message_id'],
                                record['confirmation_message_id'])


def execute(service, plan_id):
    with file_lock(STATE):
        state = read()
        record = state['actions'][plan_id]
        configure_owner_service(service, record)
        with thread_lock(record['thread_id']):
            try:
                support.support_protection.assert_thread_unprotected(service, record['thread_id'])
            except support.support_protection.ProtectedThreadError:
                return {'status': 'protected_sos', 'thread_id': record['thread_id'], 'emails_sent': 0}
            if record['status'] == 'planned':
                enabled()
                parent, _, _ = context(service, record)
                goodwill = monetary_goodwill(record)
                if goodwill:
                    support.validate_plain_reply(record['tracking_body'])
                if record.get('owner_confirmation_template'):
                    support.validate_plain_reply(record['owner_confirmation_template'])
                order, calculation = refund_calculation(record)
                if (not refund_identity_matches(parent, order, record, service) or calculation != record['preview']
                        or (not support.order_request_matches(parent, order) and not calculation.get('refund_shipping')
                            and record.get('mode') != 'approved_partial_return')):
                    raise RuntimeError('Order identity or refund calculation changed; no payment made')
                p = calculation
                transactions = [{'orderId': record['order_id'], 'parentId': t['parentTransaction']['id'],
                    'gateway': t['gateway'], 'kind': 'REFUND', 'amount': t['amountSet']['presentmentMoney']['amount']}
                    for t in p['suggestion']['suggestedTransactions']]
                inp = {'orderId': record['order_id'], 'currency': p['suggestion']['amountSet']['presentmentMoney']['currencyCode'],
                    'notify': False, 'note': payment_marker(record),
                    'refundLineItems': p['line_items'], 'shipping': p.get('shipping_input', {'fullRefund': False, 'amount': '0.00'}),
                    'transactions': transactions}
                context(service, record)
                record.update(status='attempting', attempted_at=now_iso(), payment_input=inp)
                atomic_json(STATE, state)
                result = shopify.graphql('''mutation($input:RefundInput!,$key:String!){
                    refundCreate(input:$input) @idempotent(key:$key){refund{id} userErrors{field message}}}''',
                    {'input': inp, 'key': record['idempotency_key']}, mutation=True)['refundCreate']
                record['response'] = result
                atomic_json(STATE, state)
                if result.get('userErrors') or not result.get('refund'):
                    raise RuntimeError('Refund rejected or unverified; no blind retry')
                record['refund_id'] = result['refund']['id']
                atomic_json(STATE, state)
            # Every retry is read-only with respect to payment, including lost responses.
            refund, payment_status = saved_refund(record)
            record.update(refund_id=refund['id'], payment_status=payment_status, payment_verified_at=now_iso())
            atomic_json(STATE, state)
            if record.get('filed') or (monetary_goodwill(record)
                                      and record['status'] == 'confirmed' and record.get('confirmation_message_id')):
                settle_owner_followthrough(service, record)
                return {'status': 'resolved_without_reply', 'thread_id': record['thread_id'],
                        'payment_status': payment_status, 'emails_sent': 0}
            if not record.get('confirmation_message_id'):
                attempted = bool(record.get('confirmation_attempted_at'))
                if not attempted:
                    parent, _, owned = context(service, record)
                    statement = (("I've processed" if payment_status == 'SUCCESS' else "I've initiated") +
                                 ' your refund for order ' + record['order_number'] + '.')
                    prefix = ''
                    if record.get('mode') == 'delivered_return':
                        prefix = "I'm sorry the insoles weren't suitable, and for the wait on your refund.\n\n"
                        if record.get('return_postage_raised'):
                            if record['preview']['refund_shipping']:
                                statement += ' This includes the original shipping charge.'
                            statement += ' We cannot reimburse return postage, as we can only refund the amount paid on your order.'
                    if monetary_goodwill(record):
                        prefix = record['tracking_body'].strip() + '\n\n'
                        remedy = ('a refund of your shipping fee' if record['preview']['refund_shipping']
                                  else 'a 15% refund of your order total')
                        if record.get('mode') == 'owner_approved_adjustment':
                            remedy = (f"an A${Decimal(record['preview']['suggestion']['amountSet']['presentmentMoney']['amount']):.2f} refund to your original payment method"
                                if record['preview']['remedy'] == 'owner_fixed_adjustment' else
                                'a refund of your shipping fee plus 25% of your original order total to your original payment method'
                                if record['preview']['remedy'] == 'owner_shipping_plus_25_percent' else
                                'a 50% refund of your original order payment to your original payment method')
                        statement = ("I've processed " if payment_status == 'SUCCESS' else "I've initiated ") + remedy + (
                            '.' if record['preview'].get('remedy') == 'owner_fixed_adjustment' else ' as an apology for the delay.')
                        if (record.get('mode') == 'owner_approved_adjustment'
                                and owner_adjustment_approval(record).get('remedy') == 'injury_no_return'):
                            statement = ("I've processed " if payment_status == 'SUCCESS' else "I've initiated ") + 'a full refund of your order to your original payment method. You do not need to return any of the products.'
                            if any(Decimal(r['amount']) > 0 for r in
                                   owner_adjustment_approval(record).get('prior_refunds', [])):
                                statement = ("I've processed " if payment_status == 'SUCCESS' else "I've initiated ") + 'a refund of the remaining balance of your order to your original payment method. Together with your earlier refund, this covers your full original payment. You do not need to return any of the products.'
                    record['confirmation_body'] = (prefix + statement +
                        _public_support.expand(' It will be reflected back in your account within 72 business hours.\n\nRegards,\n__SIGNATURE_NAME__'))
                    if record.get('owner_confirmation_template'):
                        amount = Decimal(record['preview']['suggestion']['amountSet']['presentmentMoney']['amount'])
                        sentence = (f'I have refunded the ${amount:.2f} shipping fee you paid on your order.'
                            if payment_status == 'SUCCESS' else
                            f'I have initiated a refund of the ${amount:.2f} shipping fee you paid on your order.')
                        record['confirmation_body'] = record['owner_confirmation_template'].replace('{refund_sentence}', sentence)
                    record['confirmation_body'] = support.with_one_greeting(
                        support.validate_plain_reply(record['confirmation_body']), support.customer_greeting(parent))
                    record['confirmation_parent'] = parent
                    record['owned_draft'] = owned
                    record['confirmation_attempted_at'] = now_iso()
                    atomic_json(STATE, state)
                owned = record.get('owned_draft')
                def before_send():
                    context(service, record)
                    if owned: support_drafts.assert_unchanged(service, owned)
                sent = send_verified(service, support.build_reply_message(record['confirmation_parent'],
                    record['confirmation_body'], []), ['refund-confirmation', plan_id], record['thread_id'],
                    # Preparing frozen copy is not a Gmail send attempt. The
                    # sender's locked journal is authoritative: an existing
                    # intent only reconciles; no intent permits the first send.
                    draft_id=owned['draft_id'] if owned else None, before_send=before_send)
                record.update(confirmation_message_id=sent['id'], emails_sent=sent['emails_sent'])
                atomic_json(STATE, state)
            if monetary_goodwill(record):
                # A goodwill payment is not proof a delayed delivery is resolved.
                # Caller reviews/records any remaining tracking or warehouse work.
                record.update(status='confirmed', confirmed_at=now_iso())
                atomic_json(STATE, state)
                settle_owner_followthrough(service, record)
                return {'status': 'sent', 'thread_id': record['thread_id'],
                    'sent_message_id': record['confirmation_message_id'], 'payment_status': payment_status,
                    'emails_sent': record.get('emails_sent', 0), 'filing': 'not_filed_delivery_review_required'}
            messages = support.thread_messages(service, record['thread_id'])
            filing = support.file_resolved_case(service, {'same_issue_verified': True,
                'resolution_evidence': 'Verified authorised return refund and amount-free Gmail confirmation',
                'customer_email': record['customer_email'], 'resolution_message_id': record['confirmation_message_id'],
                'order_identity_evidence': {'order_number': record['order_number']},
                'threads': [{'thread_id': record['thread_id'], 'message_ids': [m['id'] for m in messages]}]})
            record.update(status='confirmed', filed=filing, confirmed_at=now_iso())
            atomic_json(STATE, state)
            return {'status': 'sent', 'thread_id': record['thread_id'], 'sent_message_id': record['confirmation_message_id'],
                    'payment_status': payment_status, 'emails_sent': record.get('emails_sent', 0), 'filing': filing['status']}


def pending():
    actions = read()['actions']
    relevant = {key: r for key, r in actions.items() if r['status'] != 'confirmed' or r.get('payment_status') == 'PENDING'}
    protected = support.support_protection.protected_thread_ids(support.gmail_service()) if relevant else set()
    return {'status': 'ok', 'pending_refunds': [{'plan_id': key, 'thread_id': r['thread_id'],
        'status': r['status'], 'payment_status': r.get('payment_status')}
        for key, r in relevant.items() if r['thread_id'] not in protected]}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['plan-env', 'execute-env', 'pending', 'status'])
    args = parser.parse_args()
    if args.command == 'status':
        result = {'enabled': json.loads(CONFIG.read_text()).get('enabled', False), **pending()}
    elif args.command == 'pending': result = pending()
    else:
        payload = json.loads(os.environ['STORE_REFUND_PAYLOAD'])
        service = support.gmail_service()
        result = plan(service, payload) if args.command == 'plan-env' else execute(service, payload['plan_id'])
    print(json.dumps(result, indent=2))
