"""Send queued size-change prompts or scan replies in __WAREHOUSE_CHAT__.

Run only through the persistent Work Browser Harness:
    WINDOWS_CHROME_DAEMON=windows-support python3 scripts/windows_chrome_harness.py < STORE/SYSTEMS/email/size-change-whatsapp.py

Set STORE_SIZE_CHANGE_WHATSAPP_MODE to `send` or `scan`.
"""

from __future__ import annotations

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

import hashlib
import json
import os
import re
import tempfile
import time
import sys
import importlib.util
import subprocess
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HELPER_ROOT = Path(_public_support.expand("__SUPPORT_WORKSPACE__/STORE/SYSTEMS/email"))
sys.path.insert(0, str(HELPER_ROOT))
from support_runtime import atomic_json, file_lock, same_message_lines
from support_protection import ProtectedThreadError
from support_warehouse_inquiries import guard_question_send
import support_thinner_profile as thinner


GROUP_NAME = _public_support.expand("__WAREHOUSE_CHAT__")
STATE_PATH = Path(_public_support.expand("__SUPPORT_WORKSPACE__/STORE/SYSTEMS/email/size-change-whatsapp-sent.json"))
DRAFT_RECOVERY_PATH = HELPER_ROOT / "warehouse-composer-draft.json"
WA_SESSION = None


def wa_cdp(method, **params):
    """Never use the daemon's mutable active-tab pointer for warehouse work."""
    if not WA_SESSION:
        raise RuntimeError("WhatsApp target is not bound")
    return cdp(method, session_id=WA_SESSION, **params)


def js(expression):
    result = wa_cdp("Runtime.evaluate", expression=expression, returnByValue=True,
                    awaitPromise=True)
    if result.get("exceptionDetails"):
        raise RuntimeError("WhatsApp DOM evaluation failed")
    return result.get("result", {}).get("value")


def click_at_xy(x, y):
    for event in ("mousePressed", "mouseReleased"):
        wa_cdp("Input.dispatchMouseEvent", type=event, x=x, y=y,
               button="left", clickCount=1)


def type_text(text):
    wa_cdp("Input.insertText", text=text)


def press_key(key):
    if key != "Enter":
        raise ValueError("Warehouse sender only supports Enter")
    for event in ("keyDown", "keyUp"):
        wa_cdp("Input.dispatchKeyEvent", type=event, key="Enter", code="Enter",
               windowsVirtualKeyCode=13, nativeVirtualKeyCode=13,
               **({"text": "\r"} if event == "keyDown" else {}))


MODE = os.environ.get("STORE_SIZE_CHANGE_WHATSAPP_MODE", "scan").strip().lower()
if MODE not in {"send", "scan", "both", "preflight"}:
    raise RuntimeError("STORE_SIZE_CHANGE_WHATSAPP_MODE must be send, scan, both or preflight")


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_state():
    if not STATE_PATH.exists():
        return {"version": 2, "requests": []}
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state.setdefault("requests", [])
    state["version"] = 2
    return state


def save_state(state):
    atomic_json(STATE_PATH, state)


def whatsapp_tab():
    return next((tab["targetId"] for tab in list_tabs(include_chrome=False) if tab.get("url", "").startswith("https://web.whatsapp.com/")), None)


def cleanup_whatsapp_tab(tab, session, *, preserve_reference=False):
    """Close only our target; retain uncertain drafts with an explicit failure."""
    try:
        if session:
            result = cdp("Runtime.evaluate", session_id=session,
                         expression="Boolean(document.querySelector('#main footer [contenteditable=\"true\"]')?.innerText?.trim())",
                         returnByValue=True)
            value = result.get("result", {}).get("value")
            if result.get("exceptionDetails") or not isinstance(value, bool):
                raise RuntimeError("Composer state unverified")
            if value:
                if not preserve_reference or session != WA_SESSION or not DRAFT_RECOVERY_PATH.exists():
                    raise RuntimeError("Unsent composer retained")
                record = json.loads(DRAFT_RECOVERY_PATH.read_text())
                if (record.get('group') != GROUP_NAME or record.get('status') != 'restored'
                        or not re.fullmatch(r'(ORD\d+)\1*', record.get('text', ''))
                        or composer_snapshot() != {'text': record['text'], 'plain': True}):
                    raise RuntimeError('Unverified draft retained')
                # This exact bare reference was already captured and restored.
                # Keep it in WhatsApp and durably mark it recoverable BEFORE
                # closing our page. A later sender restores it if the app did
                # not persist it; arbitrary/rich/changed drafts still stop.
                record.update(status='parked', parked_for_tab_cleanup_at=now_iso())
                atomic_json(DRAFT_RECOVERY_PATH, record)
        close_tab(tab)
        if any(t.get("targetId") == tab for t in cdp("Target.getTargets")["targetInfos"]):
            raise RuntimeError("Owned target still open")
    except Exception as exc:
        print(json.dumps({"status": "blocked", "errors": 1,
                          "error_code": "task_tab_cleanup_unverified", "retryable": False}))
        raise RuntimeError("Owned WhatsApp tab cleanup unverified; inspect before retry") from exc
    finally:
        if session:
            try:
                cdp("Target.detachFromTarget", sessionId=session)
            except Exception:
                pass  # Closing the target already detaches its session.


def recover_other_window_notice():
    """Recover only WhatsApp's exact inter-window notice, never login/consent."""
    point = js(r'''(()=>{
      if(location.origin!=='https://web.whatsapp.com'||document.querySelector('#pane-side'))return null;
      const text=(document.body?.innerText||'').trim().replace(/\s+/g,' ');
      if(text!=='WhatsApp is open in another window. Click "Use here" to use WhatsApp in this window. Close Use here')return null;
      const buttons=[...document.querySelectorAll('button')].filter(e=>e.innerText.trim()==='Use here');
      if(buttons.length!==1)return null;
      const e=buttons[0],r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
      return r.width>0&&r.height>0&&x>0&&x<innerWidth&&y>0&&y<innerHeight&&e.contains(document.elementFromPoint(x,y))?{x,y}:null;
    })()''')
    if point:
        click_at_xy(point['x'], point['y'])
        return True
    return False


def dismiss_notification_prompt():
    """Decline only the identified optional desktop-notification prompt."""
    point = js(r'''(()=>{
      if(location.origin!=='https://web.whatsapp.com')return null;
      const dialogs=[...document.querySelectorAll('[role="dialog"]')];
      if(dialogs.length!==1)return null;
      const d=dialogs[0];
      if(d.innerText.trim().split('\n')[0]!=='Get notifications for WhatsApp')return null;
      const buttons=[...d.querySelectorAll('button,[role="button"]')].filter(e=>e.innerText.trim()==='Not now');
      if(buttons.length!==1)return null;
      const e=buttons[0],r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
      return r.width>0&&r.height>0&&x>0&&x<innerWidth&&y>0&&y<innerHeight&&e.contains(document.elementFromPoint(x,y))?{x,y}:null;
    })()''')
    if point:
        click_at_xy(point['x'], point['y'])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if not js("[...document.querySelectorAll('[role=\"dialog\"]')].some(e=>e.innerText.trim().split('\\n')[0]==='Get notifications for WhatsApp')"):
                return True
            wait(.1)
        raise RuntimeError('Notification prompt dismissal unverified')
    return False


def wait_until_logged_in(timeout_seconds=30):
    deadline = time.monotonic() + timeout_seconds
    recovered = False
    while time.monotonic() < deadline:
        if js("Boolean(document.querySelector('#pane-side, [aria-label=\"Chats\"], [aria-label=\"New chat\"]'))"):
            return True
        if not recovered:
            recovered = recover_other_window_notice()
        wait(0.5)
    return False


def group_is_open():
    return js(f'''(()=>{{const root=document.querySelector('#main');if(!root)return false;
      if(location.origin!=='https://web.whatsapp.com')return false;
      const modern=root.querySelector('header [data-testid="conversation-info-header-chat-title"]');
      if(modern && modern.textContent.trim()!=={json.dumps(GROUP_NAME)})return false;
      const title=Array.from(root.querySelectorAll('header [title]')).some(e=>e.getAttribute('title')==={json.dumps(GROUP_NAME)});
      const exact=root.querySelector({json.dumps('[aria-label="Type a message to group ' + GROUP_NAME + '"]')});
      return Boolean((modern||title||exact)&&root.querySelector('footer [contenteditable="true"][role="textbox"]'));}})()''')


def group_targets():
    # WhatsApp can leave a stable, partially clipped title after its intro/layout
    # transition. Click the visible part of the actual chat row, not the title's
    # full bounding box. A hit test also rejects overlays intercepting the click.
    return js(f'''(()=>{{
      const pane=document.querySelector('#pane-side');if(!pane)return {{matches:0,points:[]}};
      const rows=[...new Set(Array.from(pane.querySelectorAll('span[title], [data-testid="cell-frame-title"]'))
        .filter(e=>(e.getAttribute('title')||e.textContent||'').trim()==={json.dumps(GROUP_NAME)})
        .map(e=>e.closest('[data-testid="cell-frame-container"]')||e.closest('[role="row"]')||e))];
      const p=pane.getBoundingClientRect();
      const points=rows.map(e=>{{const r=e.getBoundingClientRect();
        const left=Math.max(0,p.left,r.left),right=Math.min(innerWidth,p.right,r.right);
        const top=Math.max(0,p.top,r.top),bottom=Math.min(innerHeight,p.bottom,r.bottom);
        if(right<=left||bottom<=top)return null;
        const x=(left+right)/2,y=(top+bottom)/2,hit=document.elementFromPoint(x,y);
        return hit&&e.contains(hit)?{{x,y}}:null;
      }}).filter(Boolean);
      return {{matches:rows.length,points}};
    }})()''')


def wait_for_group_target(timeout_seconds):
    deadline = time.monotonic() + timeout_seconds
    previous, stable = None, 0
    while time.monotonic() < deadline:
        snapshot = group_targets()
        if snapshot["matches"] > 1:
            raise RuntimeError("Multiple exact warehouse chats matched; no chat was selected")
        points = snapshot["points"]
        if snapshot["matches"] == 1 and not points:
            dismiss_whats_new()
        point = tuple(round(points[0][key]) for key in ("x", "y")) if len(points) == 1 else None
        stable = stable + 1 if point is not None and point == previous else 0
        previous = point
        if stable >= 3:
            return points[0]
        wait(0.25)
    return None


def dismiss_whats_new():
    """Close only WhatsApp's identified release-notes overlay, never consent/login."""
    point = js(r'''(()=>{
      if(location.origin!=='https://web.whatsapp.com')return null;
      const dialogs=[...document.querySelectorAll('[role="dialog"]')];
      if(dialogs.length!==1)return null;
      const dialog=dialogs[0];
      const heading=dialog.innerText.trim().split('\n')[0].replace(/\u2019/g,"'");
      if(heading!=="What's new on WhatsApp Web")return null;
      const buttons=[...dialog.querySelectorAll('button[aria-label="Close"]')];
      if(buttons.length!==1)return null;
      const e=buttons[0],r=e.getBoundingClientRect(),x=r.x+r.width/2,y=r.y+r.height/2;
      return r.width>0&&r.height>0&&x>0&&x<innerWidth&&y>0&&y<innerHeight&&e.contains(document.elementFromPoint(x,y))?{x,y}:null;
    })()''')
    if point:
        click_at_xy(point['x'], point['y'])


# The input drops its aria-label/placeholder as soon as a query is entered.
# Its observed search container remains stable and excludes the chat composer.
SEARCH_SELECTOR = '#side [data-testid="chat-list-search-container"] input[role="textbox"]'


def set_chat_search(value):
    selector = json.dumps(SEARCH_SELECTOR)
    focused = js(f'''(()=>{{const e=document.querySelector({selector});if(!e)return false;
      e.focus();e.select();return document.activeElement===e;}})()''')
    if not focused:
        raise RuntimeError("WhatsApp sidebar search focus was not verified")
    if value:
        type_text(value)
    else:
        for event in ("keyDown", "keyUp"):
            wa_cdp("Input.dispatchKeyEvent", type=event, key="Backspace", code="Backspace",
                   windowsVirtualKeyCode=8, nativeVirtualKeyCode=8)
    if js(f"document.querySelector({selector})?.value") != value:
        raise RuntimeError("WhatsApp sidebar search text was not verified")


def open_group():
    if group_is_open():
        return
    original_search = None
    try:
        for use_search in (False, True):
            if use_search:
                original_search = js(f"document.querySelector({json.dumps(SEARCH_SELECTOR)})?.value")
                if original_search is None:
                    raise RuntimeError("Exact warehouse chat unavailable and sidebar search not ready")
                set_chat_search(GROUP_NAME)
            point = wait_for_group_target(12 if use_search else 4)
            if not point:
                continue
            click_at_xy(point["x"], point["y"])
            deadline = time.monotonic() + 12
            while time.monotonic() < deadline:
                if group_is_open():
                    return
                wait(0.25)
        raise RuntimeError("Exact WhatsApp group was not verified after sidebar and search recovery")
    finally:
        # Restore only our own query. Never overwrite a concurrent human edit.
        if original_search is not None and js(f"document.querySelector({json.dumps(SEARCH_SELECTOR)})?.value") == GROUP_NAME:
            set_chat_search(original_search)


def visible_messages():
    raw = js(r'''JSON.stringify(Array.from(document.querySelectorAll('#main [data-pre-plain-text]')).map(e => {
      const container=e.closest('.focusable-list-item')||e.closest('.message-out, .message-in')||e.closest('[data-testid="msg-container"]')||e;
      const labels=Array.from(container.querySelectorAll('[aria-label]')).filter(n=>!n.closest('[data-testid="quoted-message"]')).map(n=>n.getAttribute('aria-label').trim().toLowerCase());
      const accepted=labels.some(s=>['sent','delivered','read'].includes(s))||Boolean(container.querySelector('[data-icon="msg-check"], [data-icon="msg-dblcheck"]'));
      const incoming=Boolean(container.querySelector('[data-icon="tail-in"]'))||container.classList.contains('message-in');
      return {id:e.closest('[data-id]')?.getAttribute('data-id')||container.getAttribute('data-id')||'',
        outgoing:!incoming&&(accepted||Boolean(container.querySelector('[data-icon="tail-out"]'))||container.classList.contains('message-out')), incoming,
        pending:labels.some(s=>['sending','pending','failed'].includes(s))||Boolean(container.querySelector('[data-icon="msg-time"], [data-icon="msg-error"]')),
        accepted,
        pre:e.getAttribute('data-pre-plain-text')||'', authored:(e.innerText||'').trim(), full:(container.innerText||'').trim()};
    }).filter(x=>x.authored))''')
    return resolve_grouped_incoming(json.loads(raw))


def resolve_grouped_incoming(messages):
    """Recover tail-less incoming bubbles from a separately verified sender.

    The WhatsApp-authored header, not quoted/body text, identifies the sender.
    Never infer acceptance or outgoing direction, and fail closed on conflicts.
    """
    def sender(message):
        match = re.fullmatch(r"\[[^\]]+\]\s+(.+):\s*", message.get('pre', ''))
        return match.group(1).strip() if match else None
    incoming = {sender(m) for m in messages if m.get('incoming') is True and m.get('outgoing') is not True}
    outgoing = {sender(m) for m in messages if m.get('outgoing') is True}
    verified_incoming = incoming - outgoing - {None}
    for message in messages:
        if (not message.get('incoming') and not message.get('outgoing')
                and not message.get('accepted') and not message.get('pending')
                and sender(message) in verified_incoming):
            message['incoming'] = True
            message['direction_source'] = 'same_visible_incoming_sender'
    return messages


def fingerprint(message):
    return hashlib.sha256(f"{message['pre']}\n{message['full']}".encode("utf-8")).hexdigest()


def is_outgoing(message):
    return message.get("outgoing") is True


def compose_text():
    if not group_is_open():
        raise RuntimeError("Exact group identity is not verified")
    return '#main footer [contenteditable="true"][role="textbox"]'


def composer_snapshot():
    selector = compose_text()
    value = js(f'''(()=>{{
      const all=document.querySelectorAll({json.dumps(selector)}),e=all[0],footer=e?.closest('footer');
      if(all.length!==1||!footer)return null;
      const raw=e.innerText,text=raw.trim()?raw:'';
      const plain=[...e.querySelectorAll('*')].every(n=>['P','SPAN'].includes(n.tagName)||(n.tagName==='BR'&&!text.trim()));
      return {{text,plain:plain&&!document.querySelector('[role="dialog"]'),footer:footer.innerText.trim(),
        placeholder:e.getAttribute('aria-placeholder'),
        placeholder_visible:[...footer.querySelectorAll('[aria-hidden="true"]')].some(n=>n.innerText==='Type a message')}};
    }})()''')
    if not isinstance(value, dict) or not isinstance(value.get('text'), str):
        raise RuntimeError('WhatsApp composer state is unverified')
    footer_matches = value.get('footer') == value['text'].strip()
    empty_placeholder = (value['text'] == '' and value.get('footer') == 'Type a message'
                         and value.get('placeholder') == 'Type a message'
                         and value.get('placeholder_visible') is True)
    return {'text': value['text'], 'plain': value.get('plain') is True and (footer_matches or empty_placeholder)}


def replace_plain_composer(expected, replacement):
    """Compare-and-replace only this exact plain draft, using trusted key input."""
    before = composer_snapshot()
    if before != {'text': expected, 'plain': True}:
        raise RuntimeError('Composer changed or contains rich/quoted content; preserve it')
    selector = json.dumps(compose_text())
    focused = js(f'''(()=>{{const e=document.querySelector({selector});e.focus();
      if(document.activeElement!==e||(e.innerText.trim()?e.innerText:'')!=={json.dumps(expected)})return false;
      const r=document.createRange();r.selectNodeContents(e);const s=getSelection();s.removeAllRanges();s.addRange(r);return true;}})()''')
    if not focused:
        raise RuntimeError('Exact composer selection was not verified')
    if replacement:
        type_text(replacement)
    else:
        for event in ('keyDown', 'keyUp'):
            wa_cdp('Input.dispatchKeyEvent', type=event, key='Backspace', code='Backspace',
                   windowsVirtualKeyCode=8, nativeVirtualKeyCode=8)
    if composer_snapshot() != {'text': replacement, 'plain': True}:
        raise RuntimeError('Composer replacement unverified; retained draft journal needs recovery')


def recover_preserved_draft():
    if not DRAFT_RECOVERY_PATH.exists():
        return
    record = json.loads(DRAFT_RECOVERY_PATH.read_text())
    if record.get('status') == 'restored':
        return
    if record.get('group') != GROUP_NAME or not re.fullmatch(r'(ORD\d+)\1*', record.get('text', '')):
        raise RuntimeError('Preserved draft journal needs review')
    current = composer_snapshot()
    if current == {'text': '', 'plain': True}:
        replace_plain_composer('', record['text'])
    elif current != {'text': record['text'], 'plain': True}:
        raise RuntimeError('Unresolved preserved draft; do not overwrite current composer')
    record.update(status='restored', restored_at=now_iso())
    atomic_json(DRAFT_RECOVERY_PATH, record)


@contextmanager
def preserve_order_reference_draft():
    """Suspend only a bare ORD reference; never discard or send a human draft.

    The caller holds .work-browser for the complete capture/send/restore cycle.
    An interruption retains the original in a private, atomic recovery journal.
    Any changed composer or non-reference draft remains a hard stop.
    """
    recover_preserved_draft()
    original = composer_snapshot()
    if not original['text'].strip():
        yield
        return
    # An observed restored draft contained the same reference twice. Preserve
    # that exact text too, without normalising it or accepting arbitrary notes.
    if not original['plain'] or not re.fullmatch(r'(ORD\d+)\1*', original['text']):
        raise RuntimeError('Protected WhatsApp draft is not a bare order reference; leave it untouched')
    record = {'version': 1, 'group': GROUP_NAME, 'text': original['text'],
              'status': 'captured', 'captured_at': now_iso()}
    atomic_json(DRAFT_RECOVERY_PATH, record)
    try:
        replace_plain_composer(record['text'], '')
        record.update(status='parked')
        atomic_json(DRAFT_RECOVERY_PATH, record)
        yield
    finally:
        # Never replace a newly typed human draft or an unverified send's text.
        recover_preserved_draft()


def send_line(line, before_send, *, rendered_linebreaks=False):
    guard_question_send(line)
    selector = compose_text()
    raw = js(f'''(()=>{{const e=document.querySelector({json.dumps(selector)});if(!e)return null;const r=e.getBoundingClientRect();return JSON.stringify({{x:r.x+r.width/2,y:r.y+r.height/2}})}})()''')
    if not raw:
        raise RuntimeError("WhatsApp group compose box is unavailable")
    point = json.loads(raw)
    if js(f"(document.querySelector({json.dumps(selector)})?.innerText||'').trim()"):
        raise RuntimeError("WhatsApp composer contains existing text; leave it untouched")
    js(f"document.querySelector({json.dumps(selector)}).focus()")
    if not js(f"document.activeElement === document.querySelector({json.dumps(selector)})"):
        raise RuntimeError("WhatsApp compose focus was not verified")
    type_text(line)
    typed = js(f"(document.querySelector({json.dumps(selector)})?.innerText||'').trim()")
    if typed != line:
        raise RuntimeError("WhatsApp compose verification failed before send")
    if not group_is_open():
        raise RuntimeError("Group changed before send; no Enter key was issued")
    before_send()
    press_key("Enter")
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        matches = [message for message in visible_messages() if is_outgoing(message)
                   and (same_message_lines(message.get('authored'), line) if rendered_linebreaks else message.get('authored') == line)
                   and message.get("accepted") and not message.get("pending")]
        if matches:
            return matches[-1]
        wait(0.25)
    raise RuntimeError("Outgoing WhatsApp line was not visibly verified")


class HandoffValidationError(RuntimeError):
    pass


def revalidate_queued(record):
    # Browser Harness has its own Python environment; keep Google API dependencies
    # in the established system-python helper, inheriting the same protected route.
    env = os.environ.copy()
    env["STORE_SIZE_CHANGE_VALIDATE_PAYLOAD"] = json.dumps(record)
    result = subprocess.run(["python3", str(HELPER_ROOT / "size-change-workflow.py"), "revalidate-env"],
        capture_output=True, text=True, env=env, timeout=100)
    if result.returncode:
        try:
            error_code = json.loads(result.stdout).get('error_code')
        except (ValueError, AttributeError):
            error_code = None
        if error_code in {'upsell_size_mismatch', 'order_financial_review_required', 'thinner_size_unavailable'}:
            raise HandoffValidationError(error_code)
        raise RuntimeError("Fresh Gmail/Shopify handoff verification failed; review or retry the read-only revalidate-env check")
    return json.loads(result.stdout)


def search_order(key, *, include_profile=False, include_system_error=False):
    """Check previous replacement instructions in the exact group's order search."""
    if not group_is_open() or not re.fullmatch(r"ORD\d+", key):
        raise RuntimeError("Order search requires the exact group and order")
    drawer = '[data-testid="drawer-right"]'
    if js(f"Boolean(document.querySelector({json.dumps(drawer)})?.innerText.trim())"):
        raise RuntimeError("Existing side panel is in use; leave it untouched")
    buttons = [n for n in wa_cdp("Accessibility.getFullAXTree")["nodes"]
               if n.get("role", {}).get("value") == "button" and n.get("name", {}).get("value") == "Search"]
    if len(buttons) != 1:
        raise RuntimeError("Exact in-chat search unavailable")
    box = wa_cdp("DOM.getBoxModel", backendNodeId=buttons[0]["backendDOMNodeId"])["model"]["content"]
    click_at_xy(sum(box[0::2]) / 4, sum(box[1::2]) / 4)
    field = json.dumps(drawer + ' input[aria-label="Search"]')
    try:
        deadline = time.monotonic() + 12
        while not js(f"(()=>{{const e=document.querySelector({field}); if(!e || e.value)return false; e.focus();return document.activeElement===e}})()"):
            if time.monotonic() >= deadline:
                raise RuntimeError("Empty in-chat search field unavailable")
            wait(.25)
        type_text(key)
        pattern = r"re-?send|re-?ship|replacement|new order"
        if include_profile:
            pattern += r"|exchange"
        if include_system_error:
            pattern += r"|\b\d+\s*[xX]\s*US\s*\d+\b"
        while time.monotonic() < deadline:
            result = js(f'''(()=>{{const d=document.querySelector({json.dumps(drawer)});
              if(!d||document.querySelector({field})?.value!=={json.dumps(key)})return null;
              return {{empty:d.querySelector('[data-testid="search-no-messages-container"]')?.innerText.trim()==='No messages found',
                rows:[...d.querySelectorAll('[data-testid="last-msg-status"][title]')].map(e=>e.title)}}}})()''')
            if result:
                rows = [r for r in result["rows"] if re.search(r"\b" + re.escape(key) + r"\b", r, re.I)]
                if rows:
                    return any(re.search(pattern, row, re.I) or (include_profile and thinner.PROFILE.search(row)) for row in rows)
                if result["empty"]:
                    return False
            wait(.25)
        raise RuntimeError("Warehouse order search completion unverified")
    finally:
        js(f"""document.querySelector({json.dumps(drawer + ' button[aria-label="Close"]')})?.click()""")


def send_queued(state):
    sent_direct = sent_questions = sent_exchanges = duplicates = errors = 0
    non_retryable_errors = 0
    validation_codes = set()
    for record in state["requests"]:
        if record.get('gmail_thread_id') in json.loads(os.environ.get('STORE_SOS_THREAD_IDS', '[]')):
            continue
        if os.environ.get("STORE_SIZE_CHANGE_ORDER") and record.get("order_number") != os.environ["STORE_SIZE_CHANGE_ORDER"]:
            continue
        if record.get("status") not in {"queued_direct", "queued_question", "queued_exchange", "queued_upsell", "whatsapp_send_unknown"}:
            continue
        try:
            unknown = record["status"] == "whatsapp_send_unknown"
            if not unknown:
                checked = revalidate_queued(record)
                if checked.get('status') == 'protected_sos':
                    continue
                record.update(checked)
                save_state(state)
            prompt = record.get("whatsapp_prompt", "")
            profile = record.get("mode") == "thinner"
            if profile:
                if prompt != thinner.instruction(record["order_number"], record["full_order_requirements"]):
                    raise RuntimeError("Invalid thinner-version warehouse instruction")
            elif not re.fullmatch(r"(?:ORD\d+ \d+x US\d+(?: \+ \d+x US\d+)*|Can #ORD\d+ be changed to \d+x US\d+(?: \+ \d+x US\d+)*\?|Exchange ORD\d+: send \d+x US\d+(?: \+ \d+x US\d+)*|ORD\d+ 1X US\d+ Please)", prompt):
                raise RuntimeError("Queued WhatsApp prompt failed the strict format check")
            since = record.get("whatsapp_attempted_at") or (record["requested_at"] if profile else record.get("queued_at"))
            existing = [m for m in visible_messages() if (unknown or profile) and is_outgoing(m) and m.get("authored") == prompt
                        and m.get("accepted") and not m.get("pending") and message_after(m, since)]
            if existing:
                delivered = existing[-1]
                duplicates += 1
            elif unknown:
                raise RuntimeError("Previous warehouse send outcome is unknown; do not resend without reconciliation")
            elif profile and search_order(record["order_number"], include_profile=True):
                raise HandoffValidationError("prior_replacement_needs_reconciliation")
            elif (record.get('system_error_source') == 'shop_size_correction'
                  and search_order(record['order_number'], include_system_error=True)):
                raise HandoffValidationError('prior_replacement_needs_reconciliation')
            else:
                def before_send():
                    if revalidate_queued(record).get('status') == 'protected_sos':
                        raise ProtectedThreadError('SOS thread is owner-managed')
                    record.update(status="whatsapp_send_unknown", whatsapp_attempted_at=now_iso())
                    save_state(state)
                delivered = send_line(prompt, before_send)
            record["whatsapp_message_fingerprint"] = fingerprint(delivered)
            record["whatsapp_message_id"] = delivered.get("id", "")
            record["whatsapp_sent_at"] = record.get("whatsapp_attempted_at") or now_iso()
            record["status"] = {"direct": "direct_sent", "question": "awaiting_reply", "exchange": "exchange_sent", "thinner": "exchange_sent", "upsell": "upsell_sent"}[record["mode"]]
            record.pop("last_error", None)
            if not existing:
                sent_direct += record["mode"] == "direct"
                sent_questions += record["mode"] == "question"
                sent_exchanges += record["mode"] in {"exchange", "upsell", "thinner"}
        except ProtectedThreadError:
            continue
        except HandoffValidationError as exc:
            errors += 1
            non_retryable_errors += 1
            validation_codes.add(str(exc))
            record['last_error'] = str(exc)
        except Exception as exc:
            errors += 1
            record["last_error"] = str(exc)
        save_state(state)
    result = {"status": "partial" if errors else "ok", "direct_sent": sent_direct, "questions_sent": sent_questions, "exchanges_sent": sent_exchanges, "duplicates_verified": duplicates, "errors": errors}
    if non_retryable_errors:
        result.update(error_code=next(iter(validation_codes)) if len(validation_codes) == 1 else 'handoff_review_required',
                      retryable=errors > non_retryable_errors)
    return result


def response_text(message, prompt):
    text = message.get("authored", "").strip()
    if prompt in text:
        text = text.split(prompt, 1)[1].strip()
    text = re.sub(r"(?i)^(?:you|owner|warehouse|\+?\d[\d ]+)[\s\n:,-]*", "", text).strip()
    return text


def classify_reply(value):
    lowered = value.casefold().replace("’", "'")
    if interception_tracking(value):
        return "confirmed"
    if "?" in lowered or re.search(r"\b(?:will|would|could|should|can|please|checking|check|pending|not yet|not done|not changed|not updated|not completed|wait|maybe|tomorrow|if|but|however|think|hope|possibly|may|might|seems|unsure|try|soon|awaiting)\b", lowered):
        return None
    negative = re.search(r"\b(?:cannot|can't|cant|unable|too late|not possible|already shipped|already sent)\b", lowered)
    completed = re.search(r"\b(?:done|changed|updated|completed)\b", lowered)
    if negative and completed:
        return None
    if negative:
        return "declined"
    if re.search(r"\b(?:not|no|never|haven't|hasn't|isn't|wasn't|wasnt|haven’t|without|yet)\b", lowered):
        return None
    confirmation = re.sub(r"(?i)(?<![a-z0-9])#?ord\d+(?![a-z0-9])", "", lowered)
    confirmation = re.sub(r"\bto\s+(?:\d+\s*x\s*)?(?:us|au)\s*\d+(?:\.\d+)?\b", "", confirmation)
    confirmation = re.sub(r"[.,!:;\s]+", " ", confirmation).strip()
    if completed and re.fullmatch(r"(?:yes )?(?:(?:we have|i have|we've|i've|it has been|has been|both pairs have been) )?(?:done|changed|updated|completed)(?: successfully)?", confirmation):
        return "confirmed"
    return None


def interception_tracking(value):
    """Completed interception plus a new consignment, never a future promise."""
    match = re.fullmatch(
        r"\s*New\s+TN\s*[:=]\s*(YT\d{16})\s*[.\n\r ]+"
        r"The previous package has already been intercepted\.?\s*",
        value, re.IGNORECASE,
    )
    return match.group(1).upper() if match else None


def message_after(message, iso_time):
    """Ambiguous locale dates fail closed; minute-resolution cannot order same-minute replies."""
    lower = datetime.fromisoformat(iso_time.replace("Z", "+00:00"))
    match = re.match(r"\[([^\]]+)\]", message.get("pre", ""))
    if not match:
        return False
    parsed = set()
    stamp = match[1].replace("\u202f", " ").replace("\u200e", "")
    for fmt in ("%H:%M, %d/%m/%Y", "%H:%M, %m/%d/%Y", "%I:%M %p, %d/%m/%Y", "%I:%M %p, %m/%d/%Y", "%H:%M, %d/%m/%y", "%H:%M, %m/%d/%y"):
        try:
            t = datetime.strptime(stamp, fmt).replace(tzinfo=ZoneInfo(_public_support.expand("__SUPPORT_TIMEZONE__")))
        except ValueError:
            continue
        if lower.replace(second=0, microsecond=0) <= t <= datetime.now(timezone.utc):
            parsed.add(t)
    return len(parsed) == 1


def scan_replies(state):
    messages = visible_messages()
    confirmed = declined = ambiguous = 0
    for record in state["requests"]:
        if record.get('gmail_thread_id') in json.loads(os.environ.get('STORE_SOS_THREAD_IDS', '[]')):
            continue
        if record.get("status") != "awaiting_reply":
            continue
        prompt = record.get("whatsapp_prompt", "")
        order = record.get("order_number", "")
        candidates = []
        # Require the exact outgoing question anchor in the inspected history.
        anchors = [i for i, m in enumerate(messages) if is_outgoing(m) and (
            (record.get("whatsapp_message_id") and m.get("id") == record["whatsapp_message_id"])
            or fingerprint(m) == record.get("whatsapp_message_fingerprint"))]
        if not anchors or not record.get("whatsapp_sent_at"):
            record["review_reason"] = "question_anchor_not_visible"
            ambiguous += 1
            continue
        for message in messages[anchors[-1] + 1:]:
            if not message.get("incoming") or is_outgoing(message):
                continue
            authored = message.get("authored", "")
            full = message.get("full", authored)
            orders = set(re.findall(r"(?i)(?<![A-Z0-9])#?(ORD\d+)(?![A-Z0-9])", full))
            if {n.upper() for n in orders} != {order.upper()} or not message_after(message, record["whatsapp_sent_at"]):
                continue
            reply = response_text(message, prompt)
            repeated = sum(r.get("order_number") == order and r.get("whatsapp_prompt") == prompt for r in state["requests"]) > 1
            if repeated and message.get("quoted_message_id") != record.get("whatsapp_message_id"):
                candidates.append((message, "repeated request revision; check required"))
                continue
            mentioned_sizes = [re.sub(r"\s", "", s.upper()) for s in re.findall(r"(?i)\bUS\s*\d+(?:\.\d+)?\b", full)]
            requirements = record.get("full_order_requirements") or [{"quantity": record["quantity"], "warehouse_size": record["warehouse_size"]}]
            expected_sizes = [item["warehouse_size"] for item in requirements]
            if mentioned_sizes and set(mentioned_sizes) != set(expected_sizes):
                candidates.append((message, "conflicting size; check required"))
                continue
            quantities = [int(q) for q in re.findall(r"(?i)\b(\d+)\s*(?:x|pairs?)\b", full)]
            expected_quantities = [item["quantity"] for item in requirements]
            if quantities and sorted(quantities) != sorted(expected_quantities):
                candidates.append((message, "conflicting quantity; check required"))
                continue
            if not reply or reply == authored and reply.strip().casefold() == prompt.casefold():
                continue
            candidates.append((message, reply))
        if not candidates:
            continue
        message, reply = candidates[-1]
        outcome = classify_reply(reply)
        if not outcome:
            record["last_ambiguous_reply_fingerprint"] = fingerprint(message)
            ambiguous += 1
            continue
        record["status"] = outcome
        record["whatsapp_reply_fingerprint"] = fingerprint(message)
        record["whatsapp_reply_at"] = now_iso()
        record["reply_validation_version"] = 2
        tracking = interception_tracking(reply)
        if tracking:
            record["outcome_tracking_number"] = tracking
        save_state(state)
        confirmed += outcome == "confirmed"
        declined += outcome == "declined"
    return {"status": "ok", "confirmed": confirmed, "declined": declined, "ambiguous": ambiguous}


def main():
    with file_lock(STATE_PATH), file_lock(HELPER_ROOT / ".work-browser"):
        run_locked()


def run_locked():
    global WA_SESSION
    WA_SESSION = None
    state = load_state()
    protected = set(json.loads(os.environ.get('STORE_SOS_THREAD_IDS', '[]')))
    wanted = set()
    if MODE in {"send", "both"}: wanted.update({"queued_direct", "queued_question", "queued_exchange", "queued_upsell", "whatsapp_send_unknown"})
    if MODE in {"scan", "both"}: wanted.add("awaiting_reply")
    if MODE != "preflight" and not any(r.get("status") in wanted and r.get('gmail_thread_id') not in protected for r in state["requests"]):
        print(json.dumps({"status": "ok", "pending": 0, "errors": 0}))
        return
    tab = whatsapp_tab()
    owned_tab = tab is None
    if tab is None:
        # The harness may reuse an existing blank tab for URL navigation. Create
        # our own blank first so cleanup never closes a pre-existing user tab.
        tab = cdp("Target.createTarget", url="about:blank", background=True)["targetId"]
    stage = "target_attachment"
    try:
        # Keep input session-bound and in the background, including intro layout.
        WA_SESSION = cdp("Target.attachToTarget", targetId=tab, flatten=True)["sessionId"]
        wa_cdp('Emulation.setFocusEmulationEnabled', enabled=True)
        if owned_tab:
            wa_cdp("Page.navigate", url="https://web.whatsapp.com/")
        stage = "login_readiness"
        if not wait_until_logged_in():
            raise RuntimeError("WhatsApp login readiness could not be verified on Work; stop browser retries and escalate")
        stage = "exact_group_verification"
        dismiss_notification_prompt()
        open_group()
        wait(3)  # Let the initial chat history hydrate after the composer appears.
        if MODE == "preflight":
            observed = visible_messages()
            print(json.dumps({"status": "ok", "login_verified": True, "exact_group_verified": True, "sends": 0,
                "visible_message_count": len(observed), "incoming_count": sum(bool(m.get("incoming")) for m in observed),
                "accepted_outgoing_count": sum(is_outgoing(m) and bool(m.get("accepted")) for m in observed)}))
            return
        stage = "guarded_handoff"
        if MODE in {"send", "both"}:
            with preserve_order_reference_draft():
                result = send_queued(state)
        else:
            result = {"status": "ok", "errors": 0}
        if MODE in {"scan", "both"}: result["scan"] = scan_replies(state)
        save_state(state)
        print(json.dumps(result, ensure_ascii=False))
        if result.get("errors"):
            raise RuntimeError("WhatsApp batch incomplete; completed actions checkpointed, pending actions retained")
    except Exception:
        if stage != "guarded_handoff":
            diagnostic = {}
            if stage == "exact_group_verification":
                try:
                    snapshot = group_targets()
                    diagnostic = {"exact_row_matches": snapshot["matches"],
                                  "reachable_row_matches": len(snapshot["points"]),
                                  "exact_group_open": bool(group_is_open())}
                except Exception:
                    diagnostic = {"dom_read_failed": True}
            print(json.dumps({"status": "blocked", "errors": 1, "error_code": stage,
                              "diagnostic": diagnostic}))
        raise
    finally:
        if WA_SESSION:
            try:
                wa_cdp('Emulation.setFocusEmulationEnabled', enabled=False)
            except Exception:
                pass  # A lost target is still reported by the cleanup below.
        if owned_tab:
            cleanup_whatsapp_tab(tab, WA_SESSION)
        elif WA_SESSION:
            cdp("Target.detachFromTarget", sessionId=WA_SESSION)


main()
