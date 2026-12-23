"""No-send warehouse enquiry evidence and customer hold regressions."""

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
import copy
import ast
import json
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import support_warehouse_inquiries as inquiry


class WarehouseEnquiryTests(unittest.TestCase):
    def test_delay_questions_stop_before_composer_or_send_journal(self):
        from test_support_hardening import whatsapp
        for prompt in ('ORD12345 is delayed, please investigate and advise',
                       'Please check ORD12345. Tracking is stuck.',
                       'Please investigate overdue ORD12345',
                       'Please check dispatch status for ORD12345',
                       'When was ORD12345 shipped?'):
            with self.subTest(prompt=prompt), patch.object(whatsapp, 'compose_text') as compose:
                before_send = unittest.mock.Mock()
                with self.assertRaisesRegex(RuntimeError, 'disabled'):
                    whatsapp.send_line(prompt, before_send)
                compose.assert_not_called()
                before_send.assert_not_called()

    def test_other_warehouse_actions_and_existing_read_evidence_remain_allowed(self):
        for prompt in ('ORD12345 2x US10',
                       'Can #ORD12345 be changed to 2x US10?',
                       'Exchange ORD12345: send 2x US10',
                       'Please check ORD12345 for missing socks',
                       'Is it possible to change address/redirect #ORD12345?',
                       'Please check ORD12345. Tracking is at the wrong city.',
                       'Can the delayed ORD12345 be redirected to the new address?'):
            with self.subTest(prompt=prompt):
                inquiry.guard_question_send(prompt)
        self.record['whatsapp_prompt'] = 'ORD12345 is delayed, please investigate and advise'
        self.record['outgoing_message']['authored'] = self.record['whatsapp_prompt']
        self.record['whatsapp_message_fingerprint'] = inquiry.fingerprint(self.record['outgoing_message'])
        self.assertTrue(inquiry.verified_question(self.record))

    def test_acknowledgement_requires_exact_reviewed_body_and_accepted_question(self):
        self.record.update(response_action='send_verified_followup', acknowledgement_body='We asked dispatch.')
        with patch.object(inquiry, 'read', return_value={'requests': [self.record]}):
            inquiry.guard_customer_send('thread', 'inbound', acknowledgement_body='We asked dispatch.')
            for change in ({'acknowledgement_body': 'Different'}, {'response_action': 'draft_only'}, {'status': 'send_unknown'}):
                original = self.record.copy()
                self.record.update(change)
                with self.assertRaises(RuntimeError):
                    inquiry.guard_customer_send('thread', 'inbound', acknowledgement_body='We asked dispatch.')
                self.record.clear(); self.record.update(original)
            self.record['outgoing_message']['accepted'] = False
            with self.assertRaises(RuntimeError):
                inquiry.guard_customer_send('thread', 'inbound', acknowledgement_body='We asked dispatch.')

    def setUp(self):
        self.message = {'pre': '[5:03 am, 16/09/2026] Owner: ',
                        'full': 'Please check ORD12345 for missing socks\n5:03 am',
                        'authored': 'Please check ORD12345 for missing socks',
                        'outgoing': True, 'incoming': False, 'accepted': True, 'pending': False}
        self.record = {'group': inquiry.GROUP, 'status': 'awaiting_reply', 'order_number': 'ORD12345',
                       'gmail_thread_id': 'thread', 'gmail_message_id': 'inbound',
                       'whatsapp_prompt': self.message['authored'], 'outgoing_message': self.message,
                       'whatsapp_message_fingerprint': inquiry.fingerprint(self.message),
                       'response_action': 'draft_only'}

    def test_only_exact_accepted_outgoing_evidence_permits_waiting(self):
        self.assertTrue(inquiry.verified_question(self.record))
        for field, value in [('pending', True), ('accepted', False), ('incoming', True),
                             ('outgoing', False), ('authored', 'different question'), ('full', 'edited')]:
            record = copy.deepcopy(self.record)
            record['outgoing_message'][field] = value
            self.assertFalse(inquiry.verified_question(record), field)
        with patch.object(inquiry, 'read', return_value={'requests': [self.record]}):
            self.assertTrue(inquiry.has_verified_question('thread', 'inbound'))
            self.assertFalse(inquiry.has_verified_question('thread', 'new-inbound'))

    def test_read_does_not_infer_outcome_from_unassociated_acknowledgement(self):
        ack = {'incoming': True, 'outgoing': False, 'authored': 'will check', 'full': 'will check'}
        result = inquiry.observe(self.record, [self.message, ack])
        self.assertEqual(result['status'], 'reply_review_required')
        reply = result['incoming_after_question'][0]
        self.assertFalse(reply['exact_order_mentioned'])
        self.assertFalse(reply['exact_question_quoted'])
        self.assertNotIn('outcome', result)
        self.assertEqual(self.record['status'], 'awaiting_reply')

    def test_missing_anchor_never_attaches_other_chat_reply(self):
        reply = {'incoming': True, 'outgoing': False, 'full': 'ORD12345 sent separately'}
        result = inquiry.observe(self.record, [reply])
        self.assertEqual(result['status'], 'anchor_not_verified')
        self.assertEqual(result['incoming_after_question'], [])

    def test_separate_latest_window_is_joined_only_after_exact_anchor_and_chronology(self):
        reply = {'pre': '[9:40 am, 23/09/2026] Warehouse: ', 'incoming': True,
                 'outgoing': False, 'authored': 'ORD12345 update', 'full': 'ORD12345 update'}
        result = inquiry.observe_snapshots(self.record, [[reply], [self.message]])
        self.assertTrue(result['anchor_visible'])
        self.assertEqual(len(result['incoming_after_question']), 1)
        self.assertTrue(result['incoming_after_question'][0]['separate_window_chronology_verified'])
        self.assertNotIn('outcome', result)
        self.assertEqual(inquiry.observe_snapshots(self.record, [[reply]])['status'], 'anchor_not_verified')
        for stamp in ('[9:40 am, 15/09/2026] Warehouse: ',
                      '[5:03 am, 16/09/2026] Warehouse: ',
                      '[9:40 am, 05/06/2026] Warehouse: ', 'unknown'):
            wrong = {**reply, 'pre': stamp}
            self.assertEqual(inquiry.observe_snapshots(self.record, [[wrong], [self.message]])['incoming_after_question'], [])

    def test_multiple_search_hits_are_navigated_before_rejecting_anchor(self):
        source = Path(__file__).resolve().parents[1] / 'warehouse-inquiry-check.py'
        tree = ast.parse(source.read_text())
        code = next(n.value.value for n in ast.walk(tree) if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == 'code' for t in n.targets))
        function = next(n for n in ast.parse(code).body if isinstance(n, ast.FunctionDef) and n.name == 'search_question')
        class Clock:
            now = 0
            def monotonic(self): return self.now
            def wait(self, seconds): self.now += seconds
        clock = Clock()
        clicked = []
        rows = [{'title': 'ORD12345 update', 'x': 20, 'y': 20, 'width': 100},
                {'title': 'Please check ORD12345 ...', 'x': 40, 'y': 40, 'width': 100}]
        def cdp(method, **kwargs):
            if method == 'Accessibility.getFullAXTree':
                return {'nodes': [{'role': {'value': 'textbox'}, 'name': {'value': 'Search'}, 'backendDOMNodeId': 1}]}
            if method == 'DOM.getBoxModel': return {'model': {'content': [0, 0, 10, 0, 10, 10, 0, 10]}}
            return {}
        namespace = {'wa_cdp': cdp, 'click_at_xy': lambda x, y: clicked.append((x, y)),
                     'wait': clock.wait, 'time': clock, 'json': json, 're': re, 'search_limits': [],
                     'js': lambda expression: json.dumps(rows),
                     'visible_messages': lambda: [self.message] if clicked[-1] == (40, 40) else []}
        exec(compile(ast.Module(body=[function], type_ignores=[]), str(source), 'exec'), namespace)
        snapshots = namespace['search_question'](self.record)
        self.assertIn((20, 20), clicked)
        self.assertIn((40, 40), clicked)
        self.assertTrue(inquiry.observe_snapshots(self.record, snapshots)['anchor_visible'])
        rows.extend({'title': f'ORD12345 update {i}', 'x': 60+i, 'y': 60+i, 'width': 100} for i in range(11))
        namespace['search_question'](self.record)
        self.assertEqual(namespace['search_limits'], ['ORD12345'])

    def test_failure_counts_distinguish_matching_direction_and_cleanup(self):
        reply = {'incoming': False, 'outgoing': False, 'full': 'ORD12345 update'}
        view = inquiry.observe(self.record, [self.message, reply])
        failures = inquiry.observation_failures([view, inquiry.observe(self.record, [])], False)
        self.assertEqual(failures, {'warehouse_question_not_verified': 1,
                                   'warehouse_reply_direction_unverified': 1,
                                   'warehouse_cleanup_unverified': 1})

    def test_unknown_direction_is_reviewed_not_silently_lost_or_confirmed(self):
        message = {'incoming': False, 'outgoing': False, 'full': 'ORD12345 sent separately'}
        result = inquiry.observe(self.record, [self.message, message])
        self.assertEqual(result['status'], 'reply_review_required')
        self.assertFalse(result['incoming_after_question'][0]['direction_verified'])
        self.assertNotIn('outcome', result)

    def test_exact_order_boundaries_and_quoted_question_are_distinguished(self):
        replies = [{'incoming': True, 'outgoing': False, 'full': 'ORD123456 was sent'},
                   {'incoming': True, 'outgoing': False, 'full': self.message['authored'] + '\nSent separately'}]
        result = inquiry.observe(self.record, [self.message, *replies])
        self.assertFalse(result['incoming_after_question'][0]['exact_order_mentioned'])
        self.assertTrue(result['incoming_after_question'][1]['exact_question_quoted'])

    def test_waiting_and_draft_only_followups_cannot_use_ordinary_send(self):
        with patch.object(inquiry, 'read', return_value={'requests': [self.record]}):
            with self.assertRaisesRegex(RuntimeError, 'awaits'):
                inquiry.guard_customer_send('thread', 'inbound')
            inquiry.guard_customer_send('other', 'inbound')
            inquiry.guard_customer_send('thread', 'new-inbound')
            self.record['status'] = 'followup_drafted'
            with self.assertRaisesRegex(RuntimeError, 'draft'):
                inquiry.guard_customer_send('thread', 'inbound')

    def test_bundle_question_blocks_even_an_otherwise_verified_acknowledgement(self):
        self.record.update(bundle_route='question', status='awaiting_reply',
                           response_action='send_verified_followup', acknowledgement_body='We will check.')
        with patch.object(inquiry, 'read', return_value={'requests': [self.record]}), \
                patch.object(inquiry, 'verified_question', return_value=True):
            with self.assertRaisesRegex(RuntimeError, 'no customer acknowledgement'):
                inquiry.guard_customer_send('thread', 'inbound', acknowledgement_body='We will check.')


if __name__ == '__main__':
    unittest.main()
