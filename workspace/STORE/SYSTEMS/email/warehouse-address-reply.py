"""Quoted customer-address handoff. Consumer: warehouse-address-requests.py reply-env.

Executed only inside the persistent Work Browser Harness. Unknown sends reconcile
from the exact outgoing body AND original quote; they are never blindly retried.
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
from pathlib import Path

_root = Path(_public_support.expand('__SUPPORT_WORKSPACE__/STORE/SYSTEMS/email'))
exec((_root / 'size-change-whatsapp.py').read_text().rsplit('\nmain()', 1)[0], globals())
ADDRESS_STATE = _root / 'warehouse-address-requests.json'
_raw_visible_messages = visible_messages


def visible_messages():
    """WhatsApp includes the quote and extra block breaks in authored innerText."""
    messages = _raw_visible_messages()
    payload = json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_REPLY'])
    record = json.loads(ADDRESS_STATE.read_text())['requests'][payload['request_id']]
    prompt = f"{record['order_number']} Customer confirmed full delivery address:\n{payload['full_address'].strip()}"
    lines = lambda text: [line.strip() for line in text.splitlines() if line.strip()]
    expected = lines(prompt)
    for message in messages:
        actual = lines(message['authored'])
        if (is_outgoing(message) and record['source']['authored'] in message.get('full', '')
                and actual[-len(expected):] == expected):
            message['raw_authored'] = message['authored']
            message['authored'] = prompt
    return messages


def revalidate():
    result = subprocess.run(['python3', str(_root / 'warehouse-address-requests.py'), 'reply-revalidate-env'],
                            capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError('Fresh customer address/intent/protection verification failed')
    return json.loads(result.stdout)


def scroll_history():
    point = js('''(()=>{const nodes=[...document.querySelectorAll('#main *')].filter(e=>e.scrollHeight>e.clientHeight+100&&['auto','scroll'].includes(getComputedStyle(e).overflowY));const e=nodes.sort((a,b)=>b.clientHeight-a.clientHeight)[0];if(!e)return null;const r=e.getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2,step:Math.min(600,r.height*.75)};})()''')
    if not point:
        raise RuntimeError('Warehouse history scroll target unavailable')
    wa_cdp('Input.dispatchMouseEvent', type='mouseWheel', x=point['x'], y=point['y'], deltaY=-point['step'], deltaX=0)
    wait(.5)


def quoted_reply_main():
    global WA_SESSION
    payload = json.loads(os.environ['STORE_WAREHOUSE_ADDRESS_REPLY'])
    key = payload['request_id']
    with file_lock(ADDRESS_STATE), file_lock(_root / '.work-browser'):
        state = json.loads(ADDRESS_STATE.read_text())
        record = state['requests'][key]
        if record.get('status') == 'warehouse_replied':
            print(json.dumps({'status': 'warehouse_replied', 'sends': 0}))
            return
        checked = revalidate()
        prior = record.get('warehouse_reply')
        if prior and prior['checked'] != checked:
            raise RuntimeError('Existing warehouse reply intent changed; reconcile before any send')
        tab = cdp('Target.createTarget', url='about:blank', background=True)['targetId']
        try:
            WA_SESSION = cdp('Target.attachToTarget', targetId=tab, flatten=True)['sessionId']
            wa_cdp('Page.navigate', url='https://web.whatsapp.com/')
            cdp('Target.activateTarget', targetId=tab)
            if not wait_until_logged_in():
                raise RuntimeError('Warehouse login unavailable')
            open_group()
            wait(2)
            original = checked['source']
            prompt = checked['prompt']
            evidence = None
            for _ in range(100):
                messages = visible_messages()
                accepted = [m for m in messages if is_outgoing(m) and m['authored'] == prompt
                            and m.get('accepted') and not m.get('pending')
                            and original['authored'] in m.get('full', '')]
                if prior and accepted:
                    evidence = accepted[-1]
                    break
                matches = [m for m in messages if m['id'] == original['id']
                           and m.get('incoming') and m['authored'] == original['authored']]
                if matches and not prior:
                    break
                scroll_history()
            else:
                raise RuntimeError('Exact original message or prior quoted send not found; no send')
            if not evidence:
                if prior:
                    raise RuntimeError('Prior quoted send unknown; manual reconciliation required')
                selector = '[data-id=' + json.dumps(original['id']) + ']'
                js(f"document.querySelector({json.dumps(selector)})?.scrollIntoView({{block:'center'}})")
                wait(.3)
                point = js(f'''(()=>{{const row=document.querySelector({json.dumps(selector)});const e=row?.querySelector('[data-pre-plain-text]');if(!e)return null;const r=e.getBoundingClientRect();const top=Math.max(0,r.top),bottom=Math.min(innerHeight,r.bottom);return r.width&&bottom>top?{{x:r.x+r.width/2,y:(top+bottom)/2}}:null;}})()''')
                if not point:
                    raise RuntimeError('Original message not reachable')
                for event in ('mousePressed', 'mouseReleased'):
                    wa_cdp('Input.dispatchMouseEvent', type=event, button='right', clickCount=1, **point)
                wait(.3)
                reply = js('''(()=>{const a=[...document.querySelectorAll('[role="menuitem"], [role="button"]')].filter(e=>e.innerText.trim()==='Reply'&&e.getBoundingClientRect().height);if(a.length!==1)return null;const r=a[0].getBoundingClientRect();return {x:r.x+r.width/2,y:r.y+r.height/2};})()''')
                if not reply:
                    raise RuntimeError('Exact native Reply action unavailable')
                click_at_xy(reply['x'], reply['y'])
                wait(.3)
                def check_quote():
                    return js("(document.querySelector('#main footer')?.innerText||'')").find(original['authored']) >= 0
                if not check_quote():
                    raise RuntimeError('Original quote not verified in composer; no send')
                def before_send():
                    if revalidate() != checked or not check_quote():
                        raise RuntimeError('Customer answer or original quote changed')
                    record['warehouse_reply'] = {'status': 'send_unknown', 'checked': checked, 'attempted_at': now_iso()}
                    atomic_json(ADDRESS_STATE, state)
                evidence = send_line(prompt, before_send)
                if original['authored'] not in evidence.get('full', ''):
                    raise RuntimeError('Sent reply quote unverified; preserve unknown intent')
            record.update(status='warehouse_replied', warehouse_replied_at=now_iso(),
                          next_action='Customer full-address answer delivered as a quote-reply to the original warehouse request; no Shopify address edit claimed.')
            record['warehouse_reply'].update(status='accepted', evidence=evidence)
            atomic_json(ADDRESS_STATE, state)
            print(json.dumps({'status': 'warehouse_replied', 'sends': 0 if prior else 1}))
        finally:
            cleanup_whatsapp_tab(tab, WA_SESSION)


quoted_reply_main()
