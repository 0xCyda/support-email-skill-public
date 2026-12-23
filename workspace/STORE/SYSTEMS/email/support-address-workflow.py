#!/usr/bin/env python3
"""Plan -> revalidate -> save -> verify -> confirm. No refund mutation exists here."""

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
import subprocess
from pathlib import Path
from support_runtime import BROWSER_COMMAND, action_id, atomic_json, browser_environment, file_lock, thread_lock, send_verified, now_iso
import support_shopify as shopify
import support_drafts
import support_cases

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'support-address-actions.json'
SUPPLIER_STATE = ROOT / 'support-address-whatsapp.json'
spec = importlib.util.spec_from_file_location('address_support', ROOT / 'support-inbox-drafts.py')
support = importlib.util.module_from_spec(spec)
spec.loader.exec_module(support)


def addresses_match(left, right):
    # Shopify canonicalises province codes; all other fields remain exact.
    normalize = lambda value: {**value, "provinceCode": str(value.get("provinceCode") or "").upper()}
    return normalize(left) == normalize(right)


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'actions': {}}


def parent_context(service, payload, *, allow_sent=False):
    support.support_protection.assert_thread_actionable(service, payload['thread_id'])
    messages = support.thread_messages(service, payload['thread_id'])
    parent = next((m for m in messages if m['id'] == payload['message_id']), None)
    if not parent or support.from_support(parent) or support.is_draft(parent):
        raise RuntimeError('Exact inbound address request unavailable')
    later = [m for m in messages if not support.is_draft(m)
             and support.message_timestamp(m) > support.message_timestamp(parent)
             and not support.is_automated(support.header_map(m))]
    if later and (not allow_sent or any(not support.from_support(m) for m in later)):
        raise RuntimeError('Conversation changed; reconcile before taking action')
    return parent, messages


def plan(service, payload):
    parent, messages = parent_context(service, payload)
    support.check_customer_context(service, parent, payload['thread_id'], messages,
                                   payload.get('customer_context_fingerprint'))
    # An address mutation must not bypass a human-edited draft either.
    support_drafts.owned(service, messages, payload['message_id'])
    order = shopify.order_by_number(payload['order_number'])
    if not support.order_request_matches(parent, order):
        raise RuntimeError('Order reference unavailable; ask for the order number')
    route = shopify.address_route(order)
    changes = payload.get('changes')
    if not isinstance(changes, dict) or not changes or set(changes) - set(shopify.ADDRESS_FIELDS):
        raise ValueError('Only explicit shipping-address fields may be changed')
    if payload.get('request_reviewed') is not True:
        raise ValueError('Full request and address consistency must be reviewed')
    intent = support.resolved_intent(parent, messages)
    normalize = lambda value: re.sub(r'\W+', ' ', value).strip().casefold()
    for name, value in changes.items():
        if not isinstance(value, str) or not value.strip() or len(value) > 255:
            raise ValueError('Address changes require nonempty strings; no inferred values')
        if ' ' + normalize(value) + ' ' not in ' ' + normalize(intent) + ' ':
            raise ValueError('Requested address value is absent from authored request')
    before = shopify.address(order)
    target = {**before, **changes}
    key = action_id('address', payload['thread_id'], payload['message_id'])
    with file_lock(STATE):
        state = read()
        existing = state['actions'].get(key)
        if existing:
            if existing['target'] != target or existing['order_id'] != order['id']:
                raise RuntimeError('Conflicting address plan for the same request')
            return {'status': existing['status'], 'plan_id': key, 'thread_id': payload['thread_id']}
        state['actions'][key] = {**{k: payload[k] for k in ('thread_id', 'message_id', 'customer_context_fingerprint')},
            'order_id': order['id'], 'before': before, 'target': target, 'changes': changes,
            'order_updated_at': order['updatedAt'], 'route': route,
            'order_number': order['name'].lstrip('#'),
            'status': 'planned', 'created_at': now_iso()}
        atomic_json(STATE, state)
    return {'status': 'planned', 'plan_id': key, 'thread_id': payload['thread_id'],
            'changes': changes, 'route': route, 'already_correct': before == target, 'mutations': 0}


def execute(service, plan_id):
    with file_lock(STATE):
        state = read()
        if plan_id not in state['actions']:
            raise ValueError('Known plan_id required')
        record = state['actions'][plan_id]
        with thread_lock(record['thread_id']):
            parent, messages = parent_context(service, record, allow_sent=True)
            order = shopify.order_by_id(record['order_id'])
            if not support.order_request_matches(parent, order):
                raise RuntimeError('Order identity changed')
            if record.get('route') == 'supplier_direct':
                return execute_supplier_locked(service, plan_id, state, record, parent, messages)
            current = shopify.address(order)
            if record['status'] == 'fulfillment_race':
                raise RuntimeError('Fulfilment changed during address update; operational review required')
            # Never repeat an ambiguous write. A retry can only observe its saved result.
            if record['status'] == 'attempting' and not addresses_match(current, record['target']):
                raise RuntimeError('Prior address update outcome unknown; reconciliation required')
            if record['status'] == 'attempting':
                try:
                    shopify.require_unfulfilled(order)
                except RuntimeError:
                    record['status'] = 'fulfillment_race'
                    atomic_json(STATE, state)
                    raise RuntimeError('Cannot prove address update preceded physical fulfilment; review required') from None
            if record['status'] in {'verified', 'confirmed'} and not addresses_match(current, record['target']):
                raise RuntimeError('Saved address changed again; do not repeat old amendment')
            if record['status'] == 'planned':
                parent_context(service, record)
                support.check_customer_context(service, parent, record['thread_id'], messages,
                                               record['customer_context_fingerprint'])
                support_drafts.owned(service, messages, record['message_id'])
                shopify.require_unfulfilled(order)
                if not addresses_match(current, record['target']):
                    if current != record['before'] or order['updatedAt'] != record['order_updated_at']:
                        raise RuntimeError('Order changed since planning; no mutation performed')
                    record.update(status='attempting', attempted_at=now_iso())
                    atomic_json(STATE, state)
                    shopify.update_address(order['id'], record['target'])
                    saved = shopify.order_by_id(order['id'])
                    if not addresses_match(shopify.address(saved), record['target']):
                        raise RuntimeError('Saved address differs; confirmation blocked')
                    try:
                        shopify.require_unfulfilled(saved)
                    except RuntimeError:
                        record['status'] = 'fulfillment_race'
                        atomic_json(STATE, state)
                        raise RuntimeError('Fulfilment changed during update; no customer success claim') from None
                else:
                    record['already_correct'] = True
            record.update(status='verified', verified_at=now_iso())
            atomic_json(STATE, state)
            noun = 'postcode' if set(record['changes']) == {'zip'} else 'shipping address'
            statement = (f"I've checked your order and the {noun} is already correct." if record.get('already_correct')
                         else f"I've updated the {noun} on your order as requested.")
            if set(record['changes']) <= {'firstName', 'lastName'}:
                name = ' '.join(record['target'][k] for k in ('firstName', 'lastName')).strip()
                statement = f"I've updated the name on the shipping details for order {record['order_number']} to {name}."
            else:
                statement = statement.replace('your order', f"order {record['order_number']}")
            body = _public_support.expand(f"{support.customer_greeting(parent)}\n\n{statement}\n\nRegards,\n__SIGNATURE_NAME__")
            later_sent = [m for m in messages if support.from_support(m) and 'SENT' in m.get('labelIds', [])
                          and support.message_timestamp(m) > support.message_timestamp(parent)]
            if later_sent and not record.get('confirmation_attempted_at'):
                raise RuntimeError('A later customer reply exists; reconcile confirmation instead of sending again')
            owned = support_drafts.owned(service, messages, record['message_id'])
            record['confirmation_attempted_at'] = now_iso()
            atomic_json(STATE, state)
            sent = send_verified(service, support.build_reply_message(parent, body, []),
                ['address-confirmation', plan_id], record['thread_id'],
                draft_id=owned['draft_id'] if owned else None,
                before_send=(lambda: support_drafts.assert_unchanged(service, owned)) if owned else None)
            support.file_completed_reply(service, record['thread_id'], record['message_id'], sent['id'])
            record.update(status='confirmed', confirmation_message_id=sent['id'], confirmed_at=now_iso())
            atomic_json(STATE, state)
            support_cases.close(record['thread_id'])
            return {'status': 'sent', 'thread_id': record['thread_id'], 'sent_message_id': sent['id'],
                    'emails_sent': sent['emails_sent'], 'address_verified': True}


def supplier_prompt(record):
    target = record['target']
    parts = [' '.join(target.get(k, '') for k in ('firstName', 'lastName')).strip()]
    parts += [target.get(k, '') for k in ('company', 'address1', 'address2', 'city', 'provinceCode', 'zip', 'countryCode')]
    if any(not isinstance(v, str) or len(v) > 255 or any(ord(c) < 32 for c in v) for v in parts):
        raise ValueError('Invalid supplier address fields')
    if not re.fullmatch(r'ORD\d+', record.get('order_number', '')):
        raise ValueError('Exact order required for address handoff')
    if any(not target.get(k) for k in ('address1', 'city', 'zip', 'countryCode')):
        raise ValueError('Complete delivery address required for supplier handoff')
    return f"Change delivery address for #{record['order_number']} to: " + ', '.join(p for p in parts if p) + '. Please update before dispatch.'


def supplier_revalidate(service, plan_id):
    # Read only: the executing parent owns STATE's lock while the browser asks
    # system Python to recheck immediately before Enter.
    record = read()['actions'][plan_id]
    if record.get('route') != 'supplier_direct' or record['status'] != 'planned':
        raise RuntimeError('No planned supplier address action')
    parent, messages = parent_context(service, record)
    support.check_customer_context(service, parent, record['thread_id'], messages,
                                   record['customer_context_fingerprint'])
    support_drafts.owned(service, messages, record['message_id'])
    order = shopify.order_by_id(record['order_id'])
    if not support.order_request_matches(parent, order):
        raise RuntimeError('Order reference changed')
    if shopify.address_route(order) != 'supplier_direct':
        raise RuntimeError('Physical shipping route changed; replan without sending')
    if shopify.address(order) != record['before'] or order['updatedAt'] != record['order_updated_at']:
        raise RuntimeError('Order changed since address handoff planning')
    return {'plan_id': plan_id, 'prompt': supplier_prompt(record), 'order_number': record['order_number']}


def supplier_send(plan_id):
    env = browser_environment(STORE_ADDRESS_PLAN_ID=plan_id)
    result = subprocess.run(BROWSER_COMMAND, input=(ROOT / 'address-supplier-whatsapp.py').read_text(),
                            capture_output=True, text=True, env=env, timeout=180)
    if result.returncode:
        raise RuntimeError('Supplier address handoff not verified; inspect address WhatsApp journal before retrying')
    journal = json.loads(SUPPLIER_STATE.read_text())['actions'].get(plan_id, {})
    evidence = journal.get('evidence', {})
    if journal.get('status') != 'accepted' or not evidence.get('accepted') or evidence.get('pending') or not evidence.get('outgoing'):
        raise RuntimeError('Supplier accepted-send evidence missing')
    if evidence.get('authored') != supplier_prompt(read()['actions'][plan_id]):
        raise RuntimeError('Supplier accepted-send address differs from planned address')
    return journal


def execute_supplier_locked(service, plan_id, state, record, parent, messages):
    if record['status'] not in {'planned', 'supplier_verified', 'confirmed'}:
        raise RuntimeError('Unsupported supplier address state; review required')
    if record['status'] == 'planned':
        evidence = supplier_send(plan_id)
        record.update(status='supplier_verified', supplier_message=evidence['evidence'],
                      supplier_verified_at=now_iso())
        atomic_json(STATE, state)
    # A new customer request has already been excluded by parent_context.
    later_sent = [m for m in messages if support.from_support(m) and 'SENT' in m.get('labelIds', [])
                  and support.message_timestamp(m) > support.message_timestamp(parent)]
    if later_sent and not record.get('confirmation_attempted_at'):
        raise RuntimeError('Later reply exists; reconcile instead of sending a second confirmation')
    owned = support_drafts.owned(service, messages, record['message_id'])
    body = (_public_support.expand(f"{support.customer_greeting(parent)}\n\n"
            "I've arranged the delivery address correction with our fulfilment team as requested.\n\nRegards,\n__SIGNATURE_NAME__"))
    record['confirmation_attempted_at'] = now_iso()
    atomic_json(STATE, state)
    sent = send_verified(service, support.build_reply_message(parent, body, []),
                         ['address-confirmation', plan_id], record['thread_id'],
                         draft_id=owned['draft_id'] if owned else None,
                         before_send=(lambda: support_drafts.assert_unchanged(service, owned)) if owned else None)
    support.file_completed_reply(service, record['thread_id'], record['message_id'], sent['id'])
    record.update(status='confirmed', confirmation_message_id=sent['id'], confirmed_at=now_iso())
    atomic_json(STATE, state)
    support_cases.close(record['thread_id'])
    return {'status': 'sent', 'thread_id': record['thread_id'], 'sent_message_id': sent['id'],
            'emails_sent': sent['emails_sent'], 'supplier_handoff_verified': True,
            'shopify_address_changed': False}


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['plan-env', 'execute-env', 'supplier-revalidate-env'])
    args = parser.parse_args()
    payload = json.loads(os.environ['STORE_ADDRESS_PAYLOAD'])
    service = support.gmail_service()
    result = (plan(service, payload) if args.command == 'plan-env' else
              supplier_revalidate(service, payload['plan_id']) if args.command == 'supplier-revalidate-env' else
              execute(service, payload['plan_id']))
    print(json.dumps(result, indent=2))
