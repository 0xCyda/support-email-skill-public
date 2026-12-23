#!/usr/bin/env python3
"""Read registered warehouse enquiries on Work. Never sends WhatsApp or email."""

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
import subprocess
import sys
from pathlib import Path

import support_warehouse_inquiries as inquiries
from support_runtime import BROWSER_COMMAND, browser_environment

ROOT = Path(__file__).resolve().parent


def main():
    pending = [r for r in inquiries.read()['requests'] if r.get('status') == 'awaiting_reply']
    if not pending:
        print(json.dumps({'status': 'ok', 'pending': 0, 'sends': 0}))
        return
    spec = importlib.util.spec_from_file_location('support', ROOT / 'support-inbox-drafts.py')
    support = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(support)
    service = support.gmail_service()
    active, contexts = [], []
    for record in pending:
        try:
            messages = support.thread_messages(service, record['gmail_thread_id'])
        except support.support_protection.ProtectedThreadError:
            continue
        if not any('INBOX' in m.get('labelIds', []) for m in messages):
            contexts.append({'gmail_thread_id': record['gmail_thread_id'], 'status': 'outside_inbox_skip'})
            continue
        if not inquiries.verified_question(record):
            raise RuntimeError('Registered warehouse question lacks accepted outgoing evidence')
        parent = next(m for m in messages if m['id'] == record['gmail_message_id'])
        context = support.customer_context(service, support.customer_identity(parent), {record['gmail_thread_id']: messages})
        if not context.get('complete'):
            raise RuntimeError('Warehouse enquiry Gmail context is incomplete')
        contexts.append({'gmail_thread_id': record['gmail_thread_id'],
                         'status': 'unchanged' if context['fingerprint'] == record['customer_context_fingerprint'] else 'context_changed_recheck',
                         'customer_context_fingerprint': context['fingerprint']})
        active.append(record)
    if not active:
        print(json.dumps({'status': 'ok', 'pending': 0, 'sends': 0, 'contexts': contexts}))
        return
    # Reuse the maintained exact-group, pinned-tab and accepted-message readers.
    # Only remove the top-level CLI invocation, as the existing no-send tests do.
    code = r'''import ast, json
from pathlib import Path
tree=ast.parse(Path("__SUPPORT_WORKSPACE__/STORE/SYSTEMS/email/size-change-whatsapp.py").read_text())
tree.body=[n for n in tree.body if not (isinstance(n,ast.Expr) and isinstance(n.value,ast.Call) and isinstance(n.value.func,ast.Name) and n.value.func.id=="main")]
exec(compile(tree,"size-change-whatsapp.py","exec"),globals())
import support_warehouse_inquiries as inquiry_store
records=json.loads(os.environ["STORE_INQUIRY_CHECK_RECORDS"])
search_limits=[]
def search_question(record):
    # Search is navigation only. The existing exact accepted-message fingerprint
    # remains the authority for attaching any reply to this enquiry.
    nodes=wa_cdp("Accessibility.getFullAXTree")["nodes"]
    fields=[n for n in nodes if n.get("role",{}).get("value")=="textbox" and n.get("name",{}).get("value")=="Search"]
    if not fields:
        buttons=[n for n in nodes if n.get("role",{}).get("value")=="button" and n.get("name",{}).get("value")=="Search"]
        if len(buttons)!=1:return []
        q=wa_cdp("DOM.getBoxModel",backendNodeId=buttons[0]["backendDOMNodeId"])["model"]["content"]
        click_at_xy(sum(q[0::2])/4,sum(q[1::2])/4)
        wait(0.5)
        nodes=wa_cdp("Accessibility.getFullAXTree")["nodes"]
        fields=[n for n in nodes if n.get("role",{}).get("value")=="textbox" and n.get("name",{}).get("value")=="Search"]
    if len(fields)!=1:return []
    q=wa_cdp("DOM.getBoxModel",backendNodeId=fields[0]["backendDOMNodeId"])["model"]["content"]
    click_at_xy(sum(q[0::2])/4,sum(q[1::2])/4)
    for event in ("keyDown","keyUp"):
        wa_cdp("Input.dispatchKeyEvent",type=event,key="a",code="KeyA",modifiers=2,windowsVirtualKeyCode=65)
    wa_cdp("Input.insertText",text=record["order_number"])
    deadline=time.monotonic()+15
    while time.monotonic()<deadline:
        rows=json.loads(js('JSON.stringify(Array.from(document.querySelectorAll(\'[data-testid="last-msg-status"][title]\')).map(e=>{const r=e.getBoundingClientRect();return {title:e.getAttribute("title"),x:r.x+r.width/2,y:r.y+r.height/2,width:r.width};}))'))
        rows=[r for r in rows if r["width"]>0 and re.search(r"(?<![A-Za-z0-9])"+re.escape(record["order_number"])+r"(?![A-Za-z0-9])",r["title"])]
        exact=[r for r in rows if r["title"].strip()==record["whatsapp_prompt"]]
        # Several hits are normal: the question, quoted answers and follow-ups.
        # Navigate each bounded candidate; none becomes evidence until observe
        # independently verifies the accepted original question in the chat.
        choices=exact+[r for r in rows if r not in exact]
        if choices:
            if len(choices)>12:
                search_limits.append(record["order_number"])
            snapshots=[]
            for row in choices[:12]:
                click_at_xy(row["x"],row["y"])
                until=time.monotonic()+3
                previous=None
                while time.monotonic()<until:
                    wait(0.4)
                    observed=visible_messages()
                    signature=[(m.get("pre"),m.get("authored")) for m in observed]
                    if signature==previous:
                        snapshots.append(observed)
                        break
                    previous=signature
                else:
                    snapshots.append(observed)
            return snapshots
        wait(0.5)
    return []
with file_lock(HELPER_ROOT / ".work-browser"):
    before=[t["targetId"] for t in cdp("Target.getTargets")["targetInfos"] if t["type"]=="page"]
    tab=cdp("Target.createTarget",url="about:blank",background=True)["targetId"]
    try:
        WA_SESSION=cdp("Target.attachToTarget",targetId=tab,flatten=True)["sessionId"]
        wa_cdp("Page.navigate",url="https://web.whatsapp.com/")
        cdp("Target.activateTarget",targetId=tab)
        if not wait_until_logged_in():raise RuntimeError("WhatsApp readiness not verified")
        open_group()
        wait(3)
        messages=visible_messages()
        snapshots=[messages]
        if any(not inquiry_store.observe(r,messages)["anchor_visible"] for r in records):
            # Work may initially contain only the newest local message. Fetch
            # older history through WhatsApp's own exact observed control once.
            nodes=wa_cdp("Accessibility.getFullAXTree")["nodes"]
            buttons=[n for n in nodes if n.get("role",{}).get("value")=="button"
                     and n.get("name",{}).get("value")=="Click here to get older messages from your phone."]
            if len(buttons)==1:
                box=wa_cdp("DOM.getBoxModel",backendNodeId=buttons[0]["backendDOMNodeId"])["model"]["content"]
                click_at_xy(sum(box[0::2])/4,sum(box[1::2])/4)
                deadline=time.monotonic()+20
                while time.monotonic()<deadline:
                    messages=visible_messages()
                    snapshots.append(messages)
                    if all(inquiry_store.observe(r,messages)["anchor_visible"] for r in records):
                        break
                    wait(0.5)
        for record in records:
            # Search even when an old anchor is loaded: newer answers may be in
            # another virtualized window. Preserve every verified chat view.
            snapshots.extend(search_question(record))
        results=[inquiry_store.observe_snapshots(record,snapshots) for record in records]
        print(json.dumps({"status":"partial" if any(r["status"]=="anchor_not_verified" for r in results) else "ok","sends":0,"requests":results,"search_limit_count":len(search_limits)}))
    finally:
        close_tab(tab)
        deadline=time.monotonic()+3
        while any(t["targetId"]==tab for t in cdp("Target.getTargets")["targetInfos"]) and time.monotonic()<deadline:
            wait(0.1)
        remaining=[t["targetId"] for t in cdp("Target.getTargets")["targetInfos"] if t["type"]=="page"]
        print(json.dumps({"cleanup_verified":tab not in remaining and all(t in remaining for t in before)}))
'''
    code = _public_support.expand(code)
    env = browser_environment(STORE_INQUIRY_CHECK_RECORDS=json.dumps(active))
    result = subprocess.run(BROWSER_COMMAND, input=code, text=True, capture_output=True,
                            env=env, timeout=180)
    if result.returncode:
        # Preserve bounded harness diagnostics for recovery, never in the
        # customer-facing or Discord summary.
        sys.stderr.write((result.stderr or result.stdout)[-8000:] + '\n')
        raise RuntimeError('Warehouse enquiry read failed; preserve questions and do not resend')
    observations = [json.loads(line) for line in result.stdout.splitlines() if line.startswith('{')]
    result_data = next(item for item in observations if 'requests' in item)
    result_data.update(contexts=contexts, pending=len(active),
                       cleanup_verified=any(o.get('cleanup_verified') is True for o in observations))
    result_data['failure_counts'] = inquiries.observation_failures(result_data['requests'], result_data['cleanup_verified'])
    if result_data.get('search_limit_count', 0):
        result_data['failure_counts']['warehouse_search_incomplete'] = result_data['search_limit_count']
    result_data['status'] = 'partial' if result_data['failure_counts'] else 'ok'
    print(json.dumps(result_data))
    if result_data['status'] != 'ok' or not result_data['cleanup_verified']:
        raise RuntimeError('Warehouse enquiry read needs review; no messages were sent')


if __name__ == '__main__':
    main()
