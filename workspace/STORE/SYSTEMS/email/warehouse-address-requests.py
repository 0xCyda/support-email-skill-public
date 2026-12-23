#!/usr/bin/env python3
"""Warehouse-originated address questions. Scan is read-only; sends need review."""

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
from datetime import datetime, timezone
from pathlib import Path
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email import policy

from support_runtime import BROWSER_COMMAND, action_id, atomic_json, browser_environment, file_lock, now_iso, send_verified
import support_shopify
import support_protection

ROOT = Path(__file__).resolve().parent
STATE = ROOT / 'warehouse-address-requests.json'


def request_order(message):
    text = message.get('authored', '')
    orders = set(re.findall(r'(?i)\bORD\d+\b', text))
    address = re.search(r'(?i)\b(address|city|postcode|postal\s+code|zip(?:\s+code)?|street|house\s*(?:number|no\.?|#)|building\s*(?:number|no\.?)|unit\s*(?:number|no\.?)|apartment\s*(?:number|no\.?))\b', text)
    question = re.search(r'(?i)\b(confirm|verify|provide|check|incomplete|incorrect|missing|details|needed|required|lack(?:s|ing)?|invalid|wrong)\b', text)
    if message.get('incoming') is True and not message.get('outgoing') and len(orders) == 1 and address and question:
        return next(iter(orders)).upper()


def recent_request(message):
    match = re.match(r'\[(\d{1,2}:\d{2}(?:\s*[ap]m)?), (\d{1,2}/\d{1,2}/\d{4})\]', message.get('pre', ''), re.I)
    if not match:
        return False
    from zoneinfo import ZoneInfo
    fmt = '%I:%M %p %d/%m/%Y' if re.search(r'[ap]m', match[1], re.I) else '%H:%M %d/%m/%Y'
    stamp = datetime.strptime(' '.join(match.groups()), fmt).replace(tzinfo=ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__')))
    return 0 <= (datetime.now(timezone.utc)-stamp).total_seconds() <= 7*86400


def support_module():
    spec = importlib.util.spec_from_file_location('support_address_mail', ROOT / 'support-inbox-drafts.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read_state():
    return json.loads(STATE.read_text()) if STATE.exists() else {'requests': {}}


def register_owner_image(payload):
    image = Path(payload['image']).resolve()
    inbound = ROOT.parents[2] / 'media/inbound'
    if not image.is_relative_to(inbound) or not image.is_file():
        raise ValueError('Current owner-supplied inbound image required')
    source = {'authored': payload['text'], 'incoming': True, 'outgoing': False,
              'id': action_id(str(image)), 'evidence_type': 'owner_supplied_image', 'image': str(image)}
    order = request_order(source)
    if not order:
        raise ValueError('Image must contain one exact order/address question')
    key = action_id('warehouse_address', order, source['id'], source['authored'])
    with file_lock(STATE):
        state = read_state()
        state['requests'].setdefault(key, {'order_number': order, 'source': source,
            'status': 'review_required', 'observed_at': now_iso()})
        atomic_json(STATE, state)
    return {'request_id': key}


def scan_browser_environment():
    # This reader pins its own tab. It can share an existing managed Work
    # connection without changing the dedicated lane for any sender.
    primary = browser_environment()
    for daemon in (primary['WINDOWS_CHROME_DAEMON'], 'windows-work'):
        existing = {**primary, 'WINDOWS_CHROME_DAEMON': daemon, 'BH_REQUIRE_EXISTING_DAEMON': '1'}
        try:
            check = subprocess.run([*BROWSER_COMMAND, '--check'], env=existing, timeout=12,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            continue
        if check.returncode == 0:
            return existing
    return primary  # Neither daemon is attached; start the managed support lane.


def scan():
    # Reuse the canonical exact-group and pinned-session readers, not their CLI.
    code = r"""import ast,json
from public_support import settings as _browser_settings
from pathlib import Path
tree=ast.parse(Path("__SUPPORT_WORKSPACE__/STORE/SYSTEMS/email/size-change-whatsapp.py").read_text())
tree.body=[n for n in tree.body if not (isinstance(n,ast.Expr) and isinstance(n.value,ast.Call) and isinstance(n.value.func,ast.Name) and n.value.func.id=="main")]
exec(compile(tree,"size-change-whatsapp.py","exec"),globals())
from datetime import timedelta
before=[t['targetId'] for t in cdp('Target.getTargets')['targetInfos'] if t['type']=='page']
with file_lock(HELPER_ROOT / '.work-browser'):
    tab=cdp('Target.createTarget',url='about:blank',background=True)['targetId']
    try:
        WA_SESSION=cdp('Target.attachToTarget',targetId=tab,flatten=True)['sessionId']
        wa_cdp('Page.navigate',url='https://web.whatsapp.com/')
        wa_cdp('Emulation.setFocusEmulationEnabled',enabled=True)
        if not wait_until_logged_in():raise RuntimeError('WhatsApp login unavailable')
        open_group()
        wait(2)
        cutoff=datetime.now(ZoneInfo(__import__('public_support').settings()['timezone']))-timedelta(days=7)
        found={}
        complete=False
        history_requested=False
        deadline=time.monotonic()+110
        for attempt in range(120):
            if time.monotonic()>=deadline:break
            messages=visible_messages()
            for m in messages:found[m['id'] or fingerprint(m)]=m
            dates=[]
            for m in messages:
                match=re.match(r'\[(\d{1,2}:\d{2}(?:\s*[ap]m)?), (\d{1,2}/\d{1,2}/\d{4})\]',m['pre'],re.I)
                if match:
                    fmt='%I:%M %p %d/%m/%Y' if re.search(r'[ap]m',match[1],re.I) else '%H:%M %d/%m/%Y'
                    dates.append(datetime.strptime(' '.join(match.groups()),fmt).replace(tzinfo=ZoneInfo(__import__('public_support').settings()['timezone'])))
            if dates and min(dates)<cutoff:
                complete=True
                break
            # Local history can end inside the lookback. Scrolling alone cannot
            # fetch phone history: activate the exact visible native control once.
            older=js('''(()=>{const buttons=[...document.querySelectorAll('#main button')].filter(e=>e.innerText.trim()==='Click here to get older messages from your phone.');if(buttons.length!==1)return null;const e=buttons[0],r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;return r.width>0&&r.height>0&&y>0&&y<innerHeight&&e.contains(document.elementFromPoint(x,y))?{x,y}:null;})()''')
            if older and not history_requested:
                click_at_xy(older['x'],older['y'])
                history_requested=True
                wait(2)
                continue
            point=js('''(()=>{const nodes=[...document.querySelectorAll('#main *')].filter(e=>e.scrollHeight>e.clientHeight+100&&['auto','scroll'].includes(getComputedStyle(e).overflowY));const e=nodes.sort((a,b)=>b.clientHeight-a.clientHeight)[0];if(!e)return null;const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,step:Math.min(600,r.height*.75)};})()''')
            if not point:break
            wa_cdp('Input.dispatchMouseEvent',type='mouseMoved',x=point['x'],y=point['y'])
            wa_cdp('Input.dispatchMouseEvent',type='mouseWheel',x=point['x'],y=point['y'],deltaY=-point['step'],deltaX=0)
            wait(.75)
        print(json.dumps({'messages':list(found.values()),'coverage_complete':complete,'lookback_days':7,'history_requested':history_requested}))
    finally:
        try:
            if WA_SESSION:
                wa_cdp('Emulation.setFocusEmulationEnabled',enabled=False)
        finally:
            close_tab(tab)
        remaining=[t['targetId'] for t in cdp('Target.getTargets')['targetInfos'] if t['type']=='page']
        print(json.dumps({'cleanup_verified':tab not in remaining and all(t in remaining for t in before)}))
"""
    code = _public_support.expand(code)
    result = subprocess.run(BROWSER_COMMAND, input=code, text=True, capture_output=True,
                            env=scan_browser_environment(), timeout=180)
    if result.returncode:
        raise RuntimeError('Warehouse address scan failed: ' + (result.stderr or result.stdout)[-3000:])
    values = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
    observed = next(v for v in values if 'messages' in v)
    if not any(v.get('cleanup_verified') for v in values):
        raise RuntimeError('Warehouse address scan cleanup unverified')
    candidates = []
    with file_lock(STATE):
        state = read_state()
        for message in observed['messages']:
            order = request_order(message)
            if not order or not recent_request(message):
                continue
            key = action_id('warehouse_address', order, message['id'] or message['pre'], message['authored'])
            record = state['requests'].setdefault(key, {'order_number': order, 'source': message, 'status': 'review_required'})
            record['observed_at'] = now_iso()
            prior = next((r for r in state['requests'].values() if r.get('order_number') == order and r.get('status') in {'sent', 'warehouse_replied'}), None)
            if prior and record.get('status') not in {'sent', 'warehouse_replied'}:
                record.update(status=prior['status'], sent_message_id=prior['sent_message_id'],
                              gmail_thread_id=prior.get('gmail_thread_id'), next_action=prior.get('next_action'))
            if record['status'] not in {'sent', 'warehouse_replied'}:
                candidates.append({'request_id': key, **record,
                    'related_warehouse_messages': [m for m in observed['messages'] if order in m['authored'].upper()]})
        atomic_json(STATE, state)
    replies = customer_replies()
    return {'status': 'ok' if observed['coverage_complete'] else 'partial',
            'coverage_complete': observed['coverage_complete'], 'lookback_days': 7,
            'cleanup_verified': True, 'candidates': candidates, 'customer_replies': replies,
            'observed_count': len(observed['messages'])}


def customer_replies():
    """Current customer answers, including requests older than the WA lookback."""
    support = support_module()
    service = support.gmail_service()
    protected = support_protection.protected_thread_ids(service)
    candidates, seen = [], set()
    for key, record in read_state()['requests'].items():
        tid = record.get('gmail_thread_id')
        if record.get('status') != 'sent' or not tid or tid in seen:
            continue
        seen.add(tid)
        # SOS is exclusion-only, never an address-follow-up candidate.
        if tid in protected:
            continue
        messages = support.thread_messages(service, tid)
        if not any('INBOX' in m.get('labelIds', []) for m in messages):
            continue  # Never resurrect unrelated archived completed work.
        question = next((m for m in messages if m['id'] == record.get('sent_message_id')), None)
        if not question:
            raise RuntimeError('Address question unavailable; retain waiting state')
        replies = [m for m in messages if not support.from_support(m) and not support.is_draft(m)
                   and support.message_timestamp(m) > support.message_timestamp(question)]
        if not replies:
            continue
        latest = max(replies, key=support.message_timestamp)
        if any(support.from_support(m) and not support.is_draft(m)
               and support.message_timestamp(m) > support.message_timestamp(latest) for m in messages):
            continue  # A subsequent verified support resolution needs no new handoff.
        context = support.customer_context(service, support.customer_identity(latest), {tid: messages})
        candidates.append({'request_id': key, 'order_number': record['order_number'],
            'source': record['source'], 'thread_id': tid, 'message_id': latest['id'],
            'authored_answer': support.authored_body(support.extract_body(latest['payload']), support.header_map(latest))[0],
            'customer_context': context, 'next_action': 'Review full address and current intent; reply-env quotes the exact original incoming warehouse message. No unquoted standalone handoff or duplicate address edit.'})
    return candidates


def prepare(request_id):
    record = read_state()['requests'][request_id]
    checked = datetime.fromisoformat(record['observed_at'])
    if (datetime.now(timezone.utc)-checked).total_seconds() > 1200:
        raise RuntimeError('Refresh the warehouse scan before review/send')
    if not request_order(record['source']):
        raise RuntimeError('Exact incoming address request required')
    order = support_shopify.order_by_number(record['order_number'])
    if order.get('cancelledAt'):
        raise RuntimeError('Cancelled order requires exception review, not a processing email')
    address = (order.get('email') or '').strip().lower()
    if not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", address):
        raise RuntimeError('Verified checkout email missing')
    support = support_module()
    service = support.gmail_service()
    context = support.customer_context(service, address)
    # Context deliberately omits SOS bodies. Check protected IDs independently.
    protected = support_protection.protected_thread_ids(service)
    for tid in protected:
        metadata = service.users().threads().get(userId='me', id=tid, format='metadata', metadataHeaders=['From','To']).execute()
        if any(address in json.dumps(m.get('payload', {}).get('headers', [])).lower() for m in metadata.get('messages', [])):
            raise RuntimeError('Customer has an owner-managed SOS conversation')
    for thread in context['threads']:
        support_protection.assert_thread_actionable(service, thread['thread_id'])
        if any(m['is_draft'] or m['body_truncated'] or m['intent_truncated'] or m['content_security'].get('suspected_prompt_injection') for m in thread['messages']):
            raise RuntimeError('Protected draft, truncated context or unsafe content requires review')
        if thread['earlier_messages_omitted']:
            raise RuntimeError('Read complete related history before using this sender')
    return record, order, context, support, service


def send(payload):
    if payload.get('reviewed_no_prior_request_or_confirmed_address') is not True:
        raise ValueError('Review full direct/form/Sent context for already requested or supplied address')
    with file_lock(STATE):
        record, order, context, support, service = prepare(payload['request_id'])
        if payload.get('customer_context_fingerprint') != context['fingerprint']:
            raise RuntimeError('Customer context changed; review before send')
        if record['status'] in {'sent', 'warehouse_replied'}:
            return {'status': 'already_sent', 'sent_message_id': record['sent_message_id']}
        number = record['order_number']
        address = order['email'].strip().lower()
        name = (order.get('customer') or {}).get('firstName') or (order.get('shippingAddress') or {}).get('firstName')
        greeting = f'Hi {name},' if name and re.fullmatch(r"[^\d<>@\n]{1,50}", name) else 'Hello,'
        body = (f'{greeting}\n\nCould you please confirm your correct full delivery address for order #{number} so we can process and fulfil your order?\n\n'
            'Please include your house or building number, street address (and unit or apartment number, if applicable), suburb or city, state or province, postcode or ZIP code, and country.\n\n'
                'Reply to this email with the full address and we can take it from there.')
        message = MIMEMultipart('alternative')
        message['From'] = _public_support.expand('__STORE_NAME__ <__SUPPORT_EMAIL__>')
        message['To'] = address
        message['Subject'] = f'Please confirm your full address for #{number}'
        signed = support.ensure_support_signature(body)
        message.attach(MIMEText(signed, 'plain', 'utf-8'))
        message.attach(MIMEText(support.build_html_reply(signed), 'html', 'utf-8'))
        def recheck():
            _, fresh, current, _, _ = prepare(payload['request_id'])
            if fresh['email'].strip().lower() != address or current['fingerprint'] != context['fingerprint']:
                raise RuntimeError('Order/customer changed immediately before send')
        sent = send_verified(service, message.as_bytes(policy=policy.SMTP),
                             ['warehouse_address_request', number], before_send=recheck)
        saved = service.users().messages().get(userId='me', id=sent['id'], format='minimal').execute()
        state = read_state()
        state['requests'][payload['request_id']].update(status='sent', sent_message_id=sent['id'],
            gmail_thread_id=saved['threadId'], sent_at=now_iso(), next_action='Await customer full address; quote-reply to the original incoming warehouse request with the reviewed customer answer. No duplicate standalone instruction.')
        atomic_json(STATE, state)
        return {'status': sent['status'], 'sent_message_id': sent['id'], 'thread_id': saved['threadId'], 'emails_sent': sent['emails_sent']}


def validate_reply(payload):
    if payload.get('reviewed_full_address_and_current_intent') is not True:
        raise ValueError('Review the complete full address and current intent before handoff')
    record = read_state()['requests'][payload['request_id']]
    if record.get('status') != 'sent' or record['source'].get('evidence_type') == 'owner_supplied_image':
        raise RuntimeError('Live original warehouse message and sent customer question required')
    if not record['source'].get('id') or not request_order(record['source']):
        raise RuntimeError('Exact original incoming warehouse message required')
    support = support_module()
    service = support.gmail_service()
    tid = record['gmail_thread_id']
    support_protection.assert_thread_actionable(service, tid)
    messages = support.thread_messages(service, tid)
    parent = next((m for m in messages if m['id'] == payload['message_id']), None)
    question = next((m for m in messages if m['id'] == record['sent_message_id']), None)
    if (not parent or not question or support.from_support(parent) or support.is_draft(parent)
            or support.message_timestamp(parent) <= support.message_timestamp(question)):
        raise RuntimeError('Exact customer answer after our address question required')
    if any(not support.is_draft(m) and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
        raise RuntimeError('Later message requires fresh address review')
    support.support_drafts.owned(service, messages, parent['id'])
    context = support.check_customer_context(service, parent, tid, messages, payload.get('customer_context_fingerprint'))
    order = support_shopify.order_by_number(record['order_number'])
    if order.get('cancelledAt') or support.customer_identity(parent) != (order.get('email') or '').lower():
        raise RuntimeError('Checkout customer or active order changed')
    authored = support.authored_body(support.extract_body(parent['payload']), support.header_map(parent))[0]
    answer = payload.get('full_address', '')
    if not isinstance(answer, str) or not answer.strip() or answer not in authored or len(answer) > 1500:
        raise ValueError('Full address must be copied exactly from the reviewed current customer answer')
    if not re.search(r'\d', answer) or re.search(r'https?://|[<>]', answer):
        raise ValueError('Review a literal house-number address, not links or markup')
    return {'request_id': payload['request_id'], 'order_number': record['order_number'],
            'source': record['source'], 'gmail_thread_id': tid, 'message_id': parent['id'],
            'customer_context_fingerprint': context['fingerprint'],
            'prompt': f"{record['order_number']} Customer confirmed full delivery address:\n{answer.strip()}"}


def reply(payload):
    if read_state()['requests'][payload['request_id']].get('status') == 'warehouse_replied':
        return {'status': 'warehouse_replied', 'sends': 0}
    validate_reply(payload)
    env = browser_environment(STORE_WAREHOUSE_ADDRESS_REPLY=json.dumps(payload))
    source = (ROOT / 'warehouse-address-reply.py').read_text()
    result = subprocess.run(BROWSER_COMMAND, input=source, capture_output=True, text=True, env=env, timeout=180)
    if result.returncode:
        diagnostic = ROOT.parents[2] / 'logs/email-support/warehouse-address-reply-diagnostic.json'
        atomic_json(diagnostic, {'request_id': payload['request_id'], 'checked_at': now_iso(),
                                'exit_code': result.returncode, 'stderr': result.stderr[-12000:],
                                'stdout': result.stdout[-12000:]})
        raise RuntimeError('Quoted warehouse address handoff unverified; preserve journal and reconcile, never blindly resend')
    values = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
    return next(v for v in values if v.get('status') == 'warehouse_replied')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['scan', 'review', 'send-env', 'register-owner-image-env', 'customer-replies', 'reply-env', 'reply-revalidate-env'])
    parser.add_argument('--request-id')
    args = parser.parse_args()
    if args.command == 'scan':
        result = scan()
    elif args.command == 'review':
        record, order, context, _, _ = prepare(args.request_id)
        result = {'request': record, 'order': order, 'customer_context': context}
    elif args.command == 'register-owner-image-env':
        result = register_owner_image(json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_IMAGE']))
    elif args.command == 'customer-replies':
        result = {'customer_replies': customer_replies()}
    elif args.command == 'reply-env':
        result = reply(json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_REPLY']))
    elif args.command == 'reply-revalidate-env':
        result = validate_reply(json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_REPLY']))
    else:
        result = send(json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_PAYLOAD']))
    print(json.dumps(result))


if __name__ == '__main__':
    main()
