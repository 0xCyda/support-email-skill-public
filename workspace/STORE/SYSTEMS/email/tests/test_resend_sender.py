"""Exercise the real resend orchestration with no browser or external sends."""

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
import ast
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from support_runtime import atomic_json, same_message_lines


class ResendSenderTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'resends.json'
        self.prompt = 'Please Resend ORD12345\nReplacement delivery details:\nRobin Example\n18 Example St\nSampletown, IA 51012\nUS'
        self.proof = {'id': 'outgoing-id', 'authored': self.prompt, 'outgoing': True,
            'incoming': False, 'accepted': True, 'pending': False, 'pre': '[time] Owner: ', 'full': self.prompt}
        self.save({'status': 'planned', 'prompt': self.prompt})
        self.closed = Mock()
        self.cdp = Mock(side_effect=lambda method, **kw:
            {'targetId': 'owned'} if method == 'Target.createTarget' else {'sessionId': 'bound'})
        self.preserve = Mock(return_value=contextlib.nullcontext())
        self.send = Mock(side_effect=self.perform_send)
        self.ns = dict(os=os, json=json, RESENDS=self.path, _root=Path(self.tmp.name),
            file_lock=lambda path: contextlib.nullcontext(), cdp=self.cdp, wa_cdp=Mock(),
            cleanup_whatsapp_tab=self.closed, wait_until_logged_in=Mock(return_value=True),
            dismiss_notification_prompt=Mock(), open_group=Mock(), wait=Mock(),
            visible_messages=Mock(return_value=[]), is_outgoing=lambda m: m.get('outgoing') is True,
            search_order=Mock(return_value=False), validate=Mock(),
            preserve_order_reference_draft=self.preserve, send_line=self.send,
            same_message_lines=same_message_lines,
            atomic_json=atomic_json, now_iso=lambda: '2026-12-21T09:00:00+00:00', GROUP_NAME=_public_support.expand('__WAREHOUSE_CHAT__'))
        tree = ast.parse((ROOT / 'delay-resend-whatsapp.py').read_text())
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'main_resend']
        exec(compile(tree, 'delay-resend-whatsapp.py', 'exec'), self.ns)

    def save(self, record):
        atomic_json(self.path, {'requests': {'ORD12345': record}})

    def record(self):
        return json.loads(self.path.read_text())['requests']['ORD12345']

    def perform_send(self, prompt, before_send, *, rendered_linebreaks=False):
        self.assertTrue(rendered_linebreaks)
        before_send()
        self.assertEqual(self.record()['status'], 'send_unknown')
        self.assertEqual(prompt, self.prompt)
        return self.proof

    def run_sender(self, find_tab=None):
        with patch.dict(os.environ, STORE_RESEND_ORDER='ORD12345'), contextlib.redirect_stdout(io.StringIO()):
            self.ns['main_resend'](find_tab)

    def test_multiline_send_is_journalled_before_enter_and_stores_accepted_proof(self):
        self.run_sender()
        self.assertEqual(self.record()['status'], 'warehouse_accepted')
        self.assertEqual(self.record()['outgoing_message'], self.proof)
        self.assertEqual(self.ns['validate'].call_count, 2)
        self.preserve.assert_called_once()
        self.closed.assert_called_once_with('owned', 'bound', preserve_reference=True)
        self.assertNotIn('Target.activateTarget', [c.args[0] for c in self.cdp.call_args_list])

    def test_preexisting_tab_is_reused_detached_not_closed_or_navigated(self):
        self.run_sender(lambda: 'existing')
        self.closed.assert_not_called()
        self.assertFalse(any(c.args[0] == 'Target.createTarget' for c in self.cdp.call_args_list))
        self.assertFalse(any(c.args[0] == 'Page.navigate' for c in self.ns['wa_cdp'].call_args_list))
        self.cdp.assert_any_call('Target.detachFromTarget', sessionId='bound')

    def test_exact_prior_accepted_message_is_adopted_without_another_send(self):
        self.ns['visible_messages'].return_value = [self.proof]
        self.run_sender()
        self.send.assert_not_called()
        self.assertEqual(self.record()['outgoing_message'], self.proof)

    def test_rendered_blank_lines_reconcile_unknown_send_and_keep_raw_proof(self):
        proof = {**self.proof, 'authored': self.prompt.replace('\n', '\n\n')}
        self.save({'status': 'send_unknown', 'prompt': self.prompt})
        self.ns['visible_messages'].return_value = [proof]
        self.run_sender()
        self.send.assert_not_called()
        self.assertEqual(self.record()['outgoing_message'], proof)

    def test_different_prior_resend_or_unknown_attempt_never_retries(self):
        for status, duplicate in (('planned', True), ('send_unknown', False)):
            with self.subTest(status=status):
                self.save({'status': status, 'prompt': self.prompt})
                self.ns['search_order'].return_value = duplicate
                with self.assertRaisesRegex(RuntimeError, 'reconcile without sending'):
                    self.run_sender()
                self.send.assert_not_called()
                self.assertNotIn('outgoing_message', self.record())

    def test_incoming_or_pending_text_is_not_accepted_send_evidence(self):
        for proof in ({**self.proof, 'outgoing': False, 'incoming': True},
                      {**self.proof, 'pending': True}, {**self.proof, 'accepted': False}):
            with self.subTest(proof=proof):
                self.save({'status': 'send_unknown', 'prompt': self.prompt})
                self.ns['visible_messages'].return_value = [proof]
                with self.assertRaisesRegex(RuntimeError, 'reconcile without sending'):
                    self.run_sender()
                self.send.assert_not_called()

    def test_send_failure_retains_unknown_journal_and_still_cleans_up(self):
        def fail(prompt, before_send, **kwargs):
            before_send()
            raise RuntimeError('send acceptance unverified')
        self.send.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, 'acceptance unverified'):
            self.run_sender()
        self.assertEqual(self.record()['status'], 'send_unknown')
        self.assertNotIn('outgoing_message', self.record())
        self.closed.assert_called_once_with('owned', 'bound', preserve_reference=True)

    def test_human_draft_is_not_sent_or_journalled_as_an_attempt(self):
        self.preserve.side_effect = RuntimeError('protected human draft')
        with self.assertRaisesRegex(RuntimeError, 'protected human draft'):
            self.run_sender()
        self.send.assert_not_called()
        self.assertEqual(self.record()['status'], 'planned')

    def test_existing_accepted_journal_does_not_open_a_browser(self):
        self.save({'status': 'warehouse_accepted', 'prompt': self.prompt, 'outgoing_message': self.proof})
        self.run_sender()
        self.cdp.assert_not_called()
        self.send.assert_not_called()


class ReshipSearchTests(unittest.TestCase):
    def test_manual_reshipment_in_exact_order_search_is_a_duplicate(self):
        from test_support_hardening import whatsapp
        def js(expression):
            if 'Boolean(document.querySelector' in expression:
                return False
            if 'document.activeElement' in expression:
                return True
            if 'rows:' in expression:
                return {'empty': False, 'rows': ['ORD12345 please reship to the confirmed name']}
            return None
        with patch.object(whatsapp, 'group_is_open', return_value=True), \
             patch.object(whatsapp, 'js', side_effect=js), patch.object(whatsapp, 'wa_cdp') as cdp, \
             patch.object(whatsapp, 'click_at_xy'), patch.object(whatsapp, 'type_text'):
            cdp.side_effect = [{'nodes': [{'role': {'value': 'button'}, 'name': {'value': 'Search'},
                'backendDOMNodeId': 1}]}, {'model': {'content': [0,0,10,0,10,10,0,10]}}]
            self.assertTrue(whatsapp.search_order('ORD12345'))


class RenderedLineTests(unittest.TestCase):
    def test_only_empty_rendered_lines_are_ignored_in_multiline_messages(self):
        expected = 'Please Resend ORD12345\nRobin Example\n18 Example St\nUS'
        self.assertTrue(same_message_lines(expected, expected))
        self.assertTrue(same_message_lines(expected.replace('\n', '\n\n'), expected))
        for actual in (expected.replace('Robin', 'Different'), expected + '\nSend another order',
                       expected.replace('18 Example St', '18  Example St'),
                       expected.replace('ORD12345', 'ORD99999'), expected.replace('\n', '\n \n')):
            with self.subTest(actual=actual):
                self.assertFalse(same_message_lines(actual, expected))
        self.assertFalse(same_message_lines('\nPlease Resend ORD12345\n', 'Please Resend ORD12345'))


class ResendCaseStateTests(unittest.TestCase):
    def test_dispatch_wait_requires_exact_current_accepted_resend_evidence(self):
        import copy
        from test_support_hardening import support, customer_message
        parent = customer_message('current', 1000, 'customer@example.com', 'Please reship the order')
        payload = {'thread_id': 'thread-a', 'message_id': 'current',
            'customer_context_fingerprint': 'reviewed-current', 'disposition': 'waiting_warehouse'}
        prompt = 'Please Resend ORD12345\nRobin Example\n18 Example St\nUS'
        proof = {'outgoing': True, 'incoming': False, 'accepted': True, 'pending': False,
                 'pre': '[time] Owner: ', 'full': prompt, 'authored': prompt.replace('\n', '\n\n')}
        record = {**payload, 'prompt': prompt, 'status': 'warehouse_accepted',
                  'group': _public_support.expand('__WAREHOUSE_CHAT__'), 'outgoing_message': proof}
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'delay-resends.json'
            with patch.object(support, '__file__', str(Path(folder) / 'support-inbox-drafts.py')), \
                 patch.object(support, 'thread_messages', return_value=[parent]), \
                 patch.object(support, 'check_customer_context'), \
                 patch.object(support.support_warehouse_inquiries, 'has_verified_question', return_value=False), \
                 patch.object(support.support_cases, 'record', return_value={'status': 'recorded'}) as recorder:
                atomic_json(state, {'requests': {'ORD12345': record}})
                self.assertEqual(support.record_case(Mock(), payload), {'status': 'recorded'})
                recorder.assert_called_once_with(payload)
                for change in ({'thread_id': 'other'}, {'message_id': 'older'},
                               {'customer_context_fingerprint': 'stale'}, {'status': 'send_unknown'},
                               {'group': 'Other Group'}, {'prompt': prompt + '\nExtra instruction'},
                               {'outgoing_message': {**proof, 'accepted': False}},
                               {'outgoing_message': {**proof, 'outgoing': False, 'incoming': True}},
                               {'outgoing_message': {**proof, 'pending': True}}):
                    with self.subTest(change=change):
                        recorder.reset_mock()
                        atomic_json(state, {'requests': {'ORD12345': {**record, **change}}})
                        with self.assertRaisesRegex(RuntimeError, 'verified outgoing'):
                            support.record_case(Mock(), payload)
                        recorder.assert_not_called()


class ResendDraftCleanupTests(unittest.TestCase):
    def test_duplicated_reference_is_preserved_losslessly_not_normalised_or_sent(self):
        from test_support_hardening import whatsapp as wa
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'draft.json'
            state = {'text': 'ORD654321ORD654321', 'plain': True}
            original = dict(state)
            def replace(expected, replacement):
                self.assertEqual(state, {'text': expected, 'plain': True})
                state['text'] = replacement
            with patch.object(wa, 'DRAFT_RECOVERY_PATH', path), \
                 patch.object(wa, 'composer_snapshot', side_effect=lambda: dict(state)), \
                 patch.object(wa, 'replace_plain_composer', side_effect=replace):
                with wa.preserve_order_reference_draft():
                    self.assertEqual(state['text'], '')
                    self.assertEqual(json.loads(path.read_text())['text'], original['text'])
                self.assertEqual(state, original)
                self.assertEqual(json.loads(path.read_text())['status'], 'restored')
                state['text'] = 'ORD654321ORD999999'
                with self.assertRaisesRegex(RuntimeError, 'leave it untouched'):
                    with wa.preserve_order_reference_draft():
                        self.fail('Different-reference draft reached sender')

    def test_only_exact_durably_restored_plain_reference_can_close_with_its_tab(self):
        from test_support_hardening import whatsapp as wa
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'draft.json'
            original = {'group': wa.GROUP_NAME, 'status': 'restored', 'text': 'ORD86129'}
            atomic_json(path, original)
            def close(tab):
                self.assertEqual(tab, 'owned')
                self.assertEqual(json.loads(path.read_text())['status'], 'parked')
                self.assertEqual(json.loads(path.read_text())['text'], original['text'])
            def cdp(method, **kwargs):
                return {'result': {'value': True}} if method == 'Runtime.evaluate' else {'targetInfos': []}
            with patch.object(wa, 'DRAFT_RECOVERY_PATH', path), patch.object(wa, 'WA_SESSION', 'bound'), \
                 patch.object(wa, 'cdp', side_effect=cdp, create=True), patch.object(wa, 'close_tab', side_effect=close, create=True) as closer, \
                 patch.object(wa, 'composer_snapshot', return_value={'text': original['text'], 'plain': True}) as snapshot:
                wa.cleanup_whatsapp_tab('owned', 'bound', preserve_reference=True)
                closer.assert_called_once()
                for record, current, session in (
                    ({**original, 'text': 'A human draft'}, {'text': 'A human draft', 'plain': True}, 'bound'),
                    ({**original, 'status': 'captured'}, {'text': original['text'], 'plain': True}, 'bound'),
                    (original, {'text': 'New draft', 'plain': True}, 'bound'),
                    (original, {'text': original['text'], 'plain': False}, 'bound'),
                    (original, {'text': original['text'], 'plain': True}, 'another-session')):
                    with self.subTest(record=record, current=current, session=session):
                        atomic_json(path, record)
                        snapshot.return_value = current
                        closer.reset_mock()
                        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(RuntimeError):
                            wa.cleanup_whatsapp_tab('owned', session, preserve_reference=True)
                        closer.assert_not_called()
