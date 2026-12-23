"""No-send checks for session recovery and lossless bare-reference drafts."""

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
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, ROOT / filename)
    module = importlib.util.module_from_spec(spec)
    tree = ast.parse((ROOT / filename).read_text())
    tree.body = [n for n in tree.body if not (isinstance(n, ast.Expr)
        and isinstance(n.value, ast.Call) and isinstance(n.value.func, ast.Name)
        and n.value.func.id == 'main')]
    exec(compile(tree, filename, 'exec'), module.__dict__)
    return module


wa = load('whatsapp_recovery_test', 'size-change-whatsapp.py')
flow = load('size_clock_test', 'size-change-workflow.py')


class DraftRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'draft.json'
        self.text, self.plain, self.edits = 'ORD123456', True, []
        self.stack = contextlib.ExitStack()
        self.stack.enter_context(patch.object(wa, 'DRAFT_RECOVERY_PATH', self.path))
        self.stack.enter_context(patch.object(wa, 'composer_snapshot', side_effect=self.snapshot))
        self.stack.enter_context(patch.object(wa, 'replace_plain_composer', side_effect=self.replace))

    def tearDown(self):
        self.stack.close()
        self.temp.cleanup()

    def snapshot(self):
        return {'text': self.text, 'plain': self.plain}

    def replace(self, expected, replacement):
        self.assertEqual(self.snapshot(), {'text': expected, 'plain': True})
        self.assertEqual(json.loads(self.path.read_text())['text'], 'ORD123456')
        self.edits.append((expected, replacement))
        self.text = replacement

    def journal(self, status='parked', **extra):
        wa.atomic_json(self.path, {'version': 1, 'group': wa.GROUP_NAME,
            'text': 'ORD123456', 'status': status, **extra})

    def test_bare_reference_is_saved_before_clear_and_restored_exactly(self):
        with wa.preserve_order_reference_draft():
            self.assertEqual(self.text, '')
            self.assertEqual(json.loads(self.path.read_text())['status'], 'parked')
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.text, 'ORD123456')
        self.assertEqual(json.loads(self.path.read_text())['status'], 'restored')
        self.assertEqual(self.edits, [('ORD123456', ''), ('', 'ORD123456')])

    def test_send_failure_still_restores_original(self):
        with self.assertRaisesRegex(RuntimeError, 'send failed'):
            with wa.preserve_order_reference_draft():
                raise RuntimeError('send failed')
        self.assertEqual(self.text, 'ORD123456')

    def test_human_edit_during_send_is_not_overwritten(self):
        with self.assertRaisesRegex(RuntimeError, 'do not overwrite'):
            with wa.preserve_order_reference_draft():
                self.text = 'New human draft'
        self.assertEqual(self.text, 'New human draft')
        self.assertEqual(json.loads(self.path.read_text())['text'], 'ORD123456')
        self.assertNotEqual(json.loads(self.path.read_text())['status'], 'restored')

    def test_unknown_send_text_is_not_cleared_or_sent(self):
        self.journal()
        self.text = 'ORD86129 2x US10'
        with self.assertRaisesRegex(RuntimeError, 'do not overwrite'):
            wa.recover_preserved_draft()
        self.assertEqual(self.edits, [])

    def test_crash_after_clear_restores_from_private_journal(self):
        self.journal('captured')
        self.text = ''
        wa.recover_preserved_draft()
        self.assertEqual(self.text, 'ORD123456')
        self.assertEqual(json.loads(self.path.read_text())['status'], 'restored')

    def test_crash_before_clear_does_not_replace_existing_draft(self):
        self.journal('captured')
        wa.recover_preserved_draft()
        self.assertEqual(self.edits, [])

    def test_unrelated_new_draft_after_completed_restore_is_untouched(self):
        self.journal('restored')
        self.text = 'A new note'
        wa.recover_preserved_draft()
        self.assertEqual(self.text, 'A new note')
        self.assertEqual(self.edits, [])

    def test_wrong_group_journal_blocks_before_input(self):
        self.journal(group='Another group')
        with self.assertRaisesRegex(RuntimeError, 'needs review'):
            wa.recover_preserved_draft()
        self.assertEqual(self.edits, [])

    def test_non_reference_and_multiline_drafts_stay_protected(self):
        for text in ('Please send ORD123456', 'ORD123456 2x US10', 'ORD123456\n', 'ORD123456\nORD654321'):
            with self.subTest(text=text):
                self.text = text
                with self.assertRaisesRegex(RuntimeError, 'leave it untouched'):
                    with wa.preserve_order_reference_draft():
                        self.fail('Protected draft reached sender')
        self.assertEqual(self.edits, [])

    def test_rich_or_quoted_reference_stays_protected(self):
        self.plain = False
        with self.assertRaisesRegex(RuntimeError, 'leave it untouched'):
            with wa.preserve_order_reference_draft():
                self.fail('Rich draft reached sender')
        self.assertEqual(self.edits, [])

    def test_empty_composer_has_no_preservation_side_effect(self):
        self.text = ''
        with wa.preserve_order_reference_draft():
            pass
        self.assertFalse(self.path.exists())
        self.assertEqual(self.edits, [])


class ComposerSnapshotTests(unittest.TestCase):
    def check(self, **changes):
        value = {'text': '', 'plain': True, 'footer': 'Type a message',
                 'placeholder': 'Type a message', 'placeholder_visible': True, **changes}
        with patch.object(wa, 'compose_text', return_value='#exact-composer'), \
                patch.object(wa, 'js', return_value=value):
            return wa.composer_snapshot()

    def test_observed_empty_placeholder_is_not_a_quote_or_draft(self):
        self.assertEqual(self.check(), {'text': '', 'plain': True})

    def test_empty_without_placeholder_remains_valid(self):
        self.assertTrue(self.check(footer='', placeholder_visible=False)['plain'])

    def test_exact_reference_footer_remains_valid(self):
        self.assertTrue(self.check(text='ORD123456', footer='ORD123456')['plain'])

    def test_quote_or_extra_footer_text_still_blocks(self):
        self.assertFalse(self.check(footer='A quoted message\nType a message')['plain'])

    def test_placeholder_must_be_exact_and_observed(self):
        self.assertFalse(self.check(placeholder_visible=False)['plain'])
        self.assertFalse(self.check(placeholder='Some other content')['plain'])

    def test_rich_content_or_dialog_never_becomes_plain(self):
        self.assertFalse(self.check(plain=False)['plain'])


class SessionRecoveryTests(unittest.TestCase):
    def test_only_exact_notification_prompt_is_declined(self):
        with patch.object(wa, 'js', side_effect=[{'x': 100, 'y': 200}, False]), \
                patch.object(wa, 'click_at_xy', create=True) as click:
            self.assertTrue(wa.dismiss_notification_prompt())
            click.assert_called_once_with(100, 200)

    def test_other_dialog_is_never_dismissed(self):
        with patch.object(wa, 'js', return_value=None), \
                patch.object(wa, 'click_at_xy', create=True) as click:
            self.assertFalse(wa.dismiss_notification_prompt())
            click.assert_not_called()

    def test_observed_exact_notice_uses_one_verified_point(self):
        with patch.object(wa, 'js', return_value={'x': 100, 'y': 200}), \
                patch.object(wa, 'click_at_xy', create=True) as click:
            self.assertTrue(wa.recover_other_window_notice())
            click.assert_called_once_with(100, 200)

    def test_no_exact_notice_means_no_recovery_click(self):
        with patch.object(wa, 'js', return_value=None), \
                patch.object(wa, 'click_at_xy', create=True) as click:
            self.assertFalse(wa.recover_other_window_notice())
            click.assert_not_called()

    def test_ready_session_needs_no_recovery(self):
        with patch.object(wa, 'js', return_value=True), \
                patch.object(wa, 'recover_other_window_notice') as recover:
            self.assertTrue(wa.wait_until_logged_in())
            recover.assert_not_called()

    def test_recovery_click_not_repeated_while_session_loads(self):
        with patch.object(wa, 'js', side_effect=[False, False, True]), \
                patch.object(wa, 'recover_other_window_notice', return_value=True) as recover, \
                patch.object(wa, 'wait', create=True):
            self.assertTrue(wa.wait_until_logged_in())
            recover.assert_called_once_with()


class RevalidationClockTests(unittest.TestCase):
    def check_mode(self, request):
        from datetime import datetime
        record = {'gmail_thread_id': 'thread', 'gmail_message_id': 'message',
            'order_number': 'ORD123456', 'requested_at': request,
            'customer_context_fingerprint': 'context', 'quantity': 1,
            'warehouse_size': 'US10', 'mode': 'direct',
            'full_order_requirements': [{'quantity': 1, 'warehouse_size': 'US10'},
                                         {'quantity': 1, 'warehouse_size': 'US7'}]}
        parent = {'id': 'message'}
        lines = [{'quantity': 2, 'shopify_quantity': 2, 'unfulfilled_quantity': 0}]
        with contextlib.ExitStack() as stack:
            for target, name, value in [
                (flow.support.support_protection, 'assert_thread_actionable', None),
                (flow, 'original_parent', (parent, [parent])),
                (flow.support, 'from_support', False),
                (flow.support, 'check_customer_context', {'complete': True}),
                (flow.support, 'message_timestamp', datetime.fromisoformat(request).timestamp() * 1000),
                (flow, 'live_order_for', {'line_items_complete': True}),
                (flow.support, 'order_request_matches', True),
                (flow, 'validate_handoff_finances', None),
                (flow, 'physical_sampleproduct_lines', lines),
                (flow.support, 'header_map', {}),
                (flow.support, 'extract_body', ''),
                (flow.support, 'authored_body', ('Change second pair to mens AU9', None)),
                (flow, 'guard_existing_bare_size', None),
                (flow, 'physical_fulfillment_times', ['2026-12-14T01:49:16+00:00']),
                (flow, 'weekend_direct_window', False),
            ]:
                stack.enter_context(patch.object(target, name, return_value=value))
            cutoff = stack.enter_context(patch.object(flow, 'guard_amendment_age'))
            checked = flow.revalidate_record(None, record)
            cutoff.assert_called_once()
            return checked

    def test_delayed_retry_preserves_timely_request_direct_route(self):
        self.assertEqual(self.check_mode('2026-12-14T07:05:54+00:00')['mode'], 'direct')

    def test_request_received_after_24_hours_remains_question_route(self):
        self.assertEqual(self.check_mode('2026-12-15T07:05:54+00:00')['mode'], 'question')


if __name__ == '__main__':
    unittest.main()
