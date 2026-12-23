"""Exact-group journalled resend sender. Consumer: support-delay-resend.py execute."""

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
RESENDS = _root / 'delay-resends.json'


def validate(key):
    result = subprocess.run(['python3', str(_root / 'support-delay-resend.py'), 'revalidate', key],
                            capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError('Fresh resend intent/order/security verification failed: ' + result.stderr[-1200:])


def main_resend(find_tab=None):
    global WA_SESSION
    WA_SESSION = None
    key = os.environ['STORE_RESEND_ORDER']
    with file_lock(RESENDS), file_lock(_root / '.work-browser'):
        state = json.loads(RESENDS.read_text())
        record = state['requests'][key]
        if record.get('outgoing_message'):
            return
        tab = find_tab() if find_tab else None
        owned_tab = tab is None
        if owned_tab:
            tab = cdp('Target.createTarget', url='about:blank', background=True)['targetId']
        try:
            WA_SESSION = cdp('Target.attachToTarget', targetId=tab, flatten=True)['sessionId']
            wa_cdp('Emulation.setFocusEmulationEnabled', enabled=True)
            if owned_tab:
                wa_cdp('Page.navigate', url='https://web.whatsapp.com/')
            if not wait_until_logged_in(): raise RuntimeError('WhatsApp login unavailable')
            dismiss_notification_prompt()
            open_group()
            wait(2)
            messages = visible_messages()
            exact = [m for m in messages if is_outgoing(m) and same_message_lines(m['authored'], record['prompt'])
                     and m.get('accepted') and not m.get('pending')]
            if exact:
                proof = exact[-1]
            else:
                duplicate = search_order(key)
                messages = visible_messages()
                exact = [m for m in messages if is_outgoing(m) and same_message_lines(m['authored'], record['prompt'])
                         and m.get('accepted') and not m.get('pending')]
                if exact:
                    proof = exact[-1]
                elif duplicate or record['status'] == 'send_unknown':
                    raise RuntimeError('Possible prior resend; reconcile without sending again')
                else:
                    validate(key)
                    def before_send():
                        validate(key)
                        record.update(status='send_unknown', attempted_at=now_iso())
                        atomic_json(RESENDS, state)
                    with preserve_order_reference_draft():
                        proof = send_line(record['prompt'], before_send, rendered_linebreaks=True)
            record.update(status='warehouse_accepted', outgoing_message=proof,
                          warehouse_accepted_at=now_iso(), group=GROUP_NAME)
            atomic_json(RESENDS, state)
            print(json.dumps({'status': 'warehouse_accepted'}))
        finally:
            if WA_SESSION:
                try:
                    wa_cdp('Emulation.setFocusEmulationEnabled', enabled=False)
                except Exception:
                    pass
            if owned_tab:
                if WA_SESSION:
                    cleanup_whatsapp_tab(tab, WA_SESSION, preserve_reference=True)
                else:
                    cleanup_whatsapp_tab(tab, WA_SESSION)
            elif WA_SESSION:
                cdp('Target.detachFromTarget', sessionId=WA_SESSION)


main_resend(whatsapp_tab)
