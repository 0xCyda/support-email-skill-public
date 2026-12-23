"""No-send checks for warehouse-originated address selection."""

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
import sys
import unittest
import ast
import contextlib
import io
import json
from types import SimpleNamespace
from pathlib import Path
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location('warehouse_addresses', ROOT / 'warehouse-address-requests.py')
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class WarehouseAddressTests(unittest.TestCase):
    def test_reader_prefers_support_but_can_reuse_an_attached_work_connection(self):
        for codes, expected in [([0], 'windows-support'), ([1, 0], 'windows-work'), ([1, 1], None)]:
            with self.subTest(codes=codes), patch.dict(module.os.environ, {}, clear=True), \
                 patch.object(module.subprocess, 'run', side_effect=[SimpleNamespace(returncode=c) for c in codes]) as probe:
                selected = module.scan_browser_environment()
                self.assertEqual([c.kwargs['env']['WINDOWS_CHROME_DAEMON'] for c in probe.call_args_list],
                                 ['windows-support', 'windows-work'][:len(codes)])
                for call in probe.call_args_list:
                    self.assertEqual(call.args[0], [*module.BROWSER_COMMAND, '--check'])
                    self.assertEqual(call.kwargs['env']['BH_REQUIRE_EXISTING_DAEMON'], '1')
                self.assertEqual(selected['WINDOWS_CHROME_DAEMON'], expected or 'windows-support')
                self.assertEqual(selected.get('BH_REQUIRE_EXISTING_DAEMON'), '1' if expected else None)

    def test_quote_reply_verification_handles_rendered_quote_and_block_breaks(self):
        source = ast.parse((ROOT / 'warehouse-address-reply.py').read_text())
        function = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'visible_messages')
        prompt = 'ORD1 Customer confirmed full delivery address:\n7 Court\nWA 6714'
        original = 'ORD1:Lack of house number.'
        message = {'outgoing': True, 'authored': 'Warehouse\n' + original + '\n' + prompt.replace('\n', '\n\n'),
                   'full': original + '\n' + prompt, 'accepted': True}
        state = {'requests': {'one': {'order_number': 'ORD1', 'source': {'authored': original}}}}
        namespace = dict(json=json, os=SimpleNamespace(environ={'STORE_WAREHOUSE_ADDRESS_REPLY':
                         json.dumps({'request_id': 'one', 'full_address': '7 Court\nWA 6714'})}),
                         ADDRESS_STATE=SimpleNamespace(read_text=lambda: json.dumps(state)),
                         _raw_visible_messages=lambda: [dict(message)], is_outgoing=lambda m: m.get('outgoing'))
        exec(compile(ast.Module(body=[function], type_ignores=[]), 'quoted-read-test', 'exec'), namespace)
        self.assertEqual(namespace['visible_messages']()[0]['authored'], prompt)
        message['full'] = 'Other quote'
        self.assertEqual(namespace['visible_messages']()[0]['authored'], message['authored'])
        message['full'] = original
        message['authored'] += '\nUnexpected extra text'
        self.assertEqual(namespace['visible_messages']()[0]['authored'], message['authored'])

    def history_scan(self, phone_returns_history):
        """Exercise the actual browser loop without browser, mail or state writes."""
        source = ast.parse((ROOT / 'warehouse-address-requests.py').read_text())
        scan = next(n for n in source.body if isinstance(n, ast.FunctionDef) and n.name == 'scan')
        browser = ast.parse(scan.body[0].value.value)
        start = next(i for i, n in enumerate(browser.body)
                     if isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == 'before' for t in n.targets))
        browser.body = browser.body[start:]
        clicks = []
        ticks = iter(range(1000))
        recent = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).strftime('[%H:%M, %d/%m/%Y]')
        def messages():
            stamp = '[10:00, 01/01/2020]' if clicks and phone_returns_history else recent
            return [{'id': 'message', 'pre': stamp}]
        def targets():
            return [{'targetId': 'user', 'type': 'page'}]
        def cdp(method, **kwargs):
            if method == 'Target.getTargets':
                return {'targetInfos': targets()}
            return {'targetId': 'owned', 'sessionId': 'bound'}
        namespace = dict(list_tabs=lambda **kw: targets(), file_lock=lambda p: contextlib.nullcontext(),
                         HELPER_ROOT=ROOT, cdp=cdp,
                         wa_cdp=lambda *a, **kw: None, wait_until_logged_in=lambda: True,
                         open_group=lambda: None, wait=lambda seconds: None, datetime=datetime, timedelta=timedelta,
                         ZoneInfo=ZoneInfo, time=SimpleNamespace(monotonic=lambda: next(ticks)),
                         visible_messages=messages, fingerprint=lambda m: 'message', re=module.re,
                         js=lambda expression: {'x': 10, 'y': 10, 'step': 500},
                         click_at_xy=lambda x, y: clicks.append((x, y)), close_tab=lambda tab: None,
                         json=json)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exec(compile(browser, 'warehouse-history-test', 'exec'), namespace)
        return [json.loads(line) for line in output.getvalue().splitlines()], clicks

    def test_phone_history_requires_observed_lookback_boundary(self):
        for available in (True, False):
            with self.subTest(phone_returns_history=available):
                results, clicks = self.history_scan(available)
                self.assertEqual(results[0]['coverage_complete'], available)
                self.assertTrue(results[0]['history_requested'])
                self.assertEqual(len(clicks), 1)
                self.assertTrue(results[1]['cleanup_verified'])

    def test_exact_incoming_question(self):
        self.assertEqual(module.request_order({'incoming': True, 'authored': 'ORD27994:Please confirm the city and address details.'}), 'ORD27994')

    def test_missing_house_number_and_related_address_defects(self):
        for text in ('ORD63828:Lack of house number.', 'ORD63828 missing apartment number',
                     'ORD63828 invalid postcode', 'ORD63828 street number required',
                     'ORD63828 house no. missing', 'ORD63828 building number needed'):
            with self.subTest(text=text):
                self.assertEqual(module.request_order({'incoming': True, 'authored': text}), 'ORD63828')
        for text in ('ORD63828 lack of stock', 'ORD63828 house number confirmed',
                     'ORD63828 tracking number missing', 'ORD63828 ORD11616 missing house number'):
            with self.subTest(text=text):
                self.assertIsNone(module.request_order({'incoming': True, 'authored': text}))

    def test_unreviewed_customer_answer_cannot_start_warehouse_handoff(self):
        with self.assertRaises(ValueError):
            module.validate_reply({'request_id': 'unreviewed'})

    def test_screenshot_cannot_substitute_for_original_whatsapp_reply_anchor(self):
        state = {'requests': {'one': {'status': 'sent', 'source': {'evidence_type': 'owner_supplied_image'}}}}
        with patch.object(module, 'read_state', return_value=state), patch.object(module, 'support_module') as support:
            with self.assertRaises(RuntimeError):
                module.validate_reply({'request_id': 'one', 'reviewed_full_address_and_current_intent': True})
            support.assert_not_called()

    def test_accepted_quote_reply_is_idempotent_without_browser(self):
        with patch.object(module, 'read_state', return_value={'requests': {'one': {'status': 'warehouse_replied'}}}), patch.object(module.subprocess, 'run') as browser:
            self.assertEqual(module.reply({'request_id': 'one'}), {'status': 'warehouse_replied', 'sends': 0})
            browser.assert_not_called()

    def test_outgoing_or_ambiguous_never_selected(self):
        for message in ({'outgoing': True, 'incoming': True, 'authored': 'ORD27994 confirm address'},
                        {'incoming': True, 'authored': 'ORD27994 ORD58252 confirm address'},
                        {'incoming': False, 'authored': 'ORD27994 confirm address'}):
            self.assertIsNone(module.request_order(message))

    def test_tracking_is_not_address_request(self):
        self.assertIsNone(module.request_order({'incoming': True, 'authored': 'ORD27994 customs completed'}))

    def test_missing_and_old_timestamps_excluded(self):
        self.assertFalse(module.recent_request({'pre': '[10:34, 01/01/2020] Warehouse: '}))
        self.assertFalse(module.recent_request({'pre': 'unknown'}))
        stamp = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).strftime('[%H:%M, %d/%m/%Y] Warehouse: ')
        self.assertTrue(module.recent_request({'pre': stamp}))
        stamp = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).strftime('[%I:%M %p, %d/%m/%Y] Warehouse: ').lower()
        self.assertTrue(module.recent_request({'pre': stamp}))

    def test_review_required_before_network(self):
        with self.assertRaises(ValueError):
            module.send({'request_id': 'unreviewed'})
