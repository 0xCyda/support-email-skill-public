"""Address-only supplier handoff, run by support-address-workflow via Work Harness.

Reuses exact-group/send primitives without weakening the size-change parser.
Its separate intent journal forbids blind retries after an unknown send.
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
ADDRESS_JOURNAL = _root / 'support-address-whatsapp.json'


def revalidate_address(plan_id):
    env = os.environ.copy()
    env['STORE_ADDRESS_PAYLOAD'] = json.dumps({'plan_id': plan_id})
    result = subprocess.run(['python3', str(_root / 'support-address-workflow.py'), 'supplier-revalidate-env'],
                            env=env, capture_output=True, text=True, timeout=90)
    if result.returncode:
        raise RuntimeError('Fresh address request/order verification failed; no supplier send')
    return json.loads(result.stdout)


def address_main():
    global WA_SESSION
    WA_SESSION = None
    plan_id = os.environ['STORE_ADDRESS_PLAN_ID']
    with file_lock(ADDRESS_JOURNAL), file_lock(_root / '.work-browser'):
        state = json.loads(ADDRESS_JOURNAL.read_text()) if ADDRESS_JOURNAL.exists() else {'actions': {}}
        record = state['actions'].get(plan_id)
        if record and record.get('status') == 'accepted':
            print(json.dumps({'status': 'accepted', 'sends': 0}))
            return
        if record and record.get('status') != 'send_unknown':
            raise RuntimeError('Unrecognised address-send journal state')
        checked = None if record else revalidate_address(plan_id)
        prompt = record['prompt'] if record else checked['prompt']
        tab = cdp('Target.createTarget', url='about:blank', background=True)['targetId']
        try:
            WA_SESSION = cdp('Target.attachToTarget', targetId=tab, flatten=True)['sessionId']
            wa_cdp('Page.navigate', url='https://web.whatsapp.com/')
            cdp('Target.activateTarget', targetId=tab)
            if not wait_until_logged_in():
                raise RuntimeError('WhatsApp login readiness unverified')
            open_group()
            wait(3)
            observed = visible_messages()
            if record:
                matches = [m for m in observed if is_outgoing(m) and m.get('authored') == prompt
                           and m.get('accepted') and not m.get('pending')
                           and message_after(m, record['attempted_at'])]
                if not matches:
                    raise RuntimeError('Previous address send unknown; reconcile chat history, do not resend')
                evidence = matches[-1]
            else:
                # A matching manual instruction needs review, not another send.
                if any(is_outgoing(m) and checked['order_number'] in m.get('authored', '')
                       and 'address' in m.get('authored', '').lower() for m in observed):
                    raise RuntimeError('Existing order address message found; reconcile before sending')

                def before_send():
                    fresh = revalidate_address(plan_id)
                    if fresh != checked:
                        raise RuntimeError('Address handoff facts changed')
                    state['actions'][plan_id] = {'status': 'send_unknown', 'prompt': prompt,
                                                'attempted_at': now_iso()}
                    atomic_json(ADDRESS_JOURNAL, state)

                evidence = send_line(prompt, before_send)
            state['actions'][plan_id].update(status='accepted', evidence=evidence, verified_at=now_iso())
            atomic_json(ADDRESS_JOURNAL, state)
            print(json.dumps({'status': 'accepted', 'sends': 0 if record else 1}))
        finally:
            cleanup_whatsapp_tab(tab, WA_SESSION)


address_main()
