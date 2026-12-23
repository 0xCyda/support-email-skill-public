"""No-send checks for reviewed unsubscribe disposal and its preservation guards."""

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
import io
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

from test_support_hardening import support, customer_message


class UnsubscribeDisposalTests(TestCase):
    def setUp(self):
        self.service = MagicMock()
        self.parent = customer_message('current', 2000, 'person@example.invalid', 'Please unsubscribe me.')
        self.parent['labelIds'] = ['INBOX', 'UNREAD']
        self.prior = customer_message('campaign', 1000, support.SUPPORT_EMAIL, 'An earlier offer.', sent=True)
        self.messages = [self.prior, self.parent]
        self.context = {'complete': True, 'fingerprint': 'reviewed', 'threads': []}
        self.trashed = []
        self.fail_verification = False
        def trash(*, userId, id):
            def execute():
                self.trashed.append(id)
                if not self.fail_verification:
                    self.parent['labelIds'] = ['TRASH', 'UNREAD']
                return self.parent
            return SimpleNamespace(execute=execute)
        self.service.users().messages().trash.side_effect = trash
        self.service.users().messages().get().execute.side_effect = lambda: self.parent
        for target, name, value in [
            (support, 'gmail_service', lambda: self.service),
            (support, 'parse_args', lambda: SimpleNamespace(command='unsubscribe-trash-env')),
            (support, 'thread_lock', lambda _: nullcontext()),
            (support, 'thread_messages', lambda *a: self.messages),
            (support, 'check_customer_context', lambda *a: self.context),
            (support.support_protection, 'assert_thread_actionable', MagicMock()),
        ]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)

    def payload(self, quote='Please unsubscribe me.'):
        return {'thread_id': 'thread', 'message_id': 'current',
                'expected_customer_email': 'person@example.invalid',
                'expected_body': support.authored_body(support.extract_body(self.parent['payload']),
                                                       support.header_map(self.parent))[0],
                'expected_intent': support.resolved_intent(self.parent, self.messages),
                'customer_context_fingerprint': 'reviewed', 'unsubscribe_only_reviewed': True,
                'unsubscribe_request_quote': quote}

    def execute(self, payload):
        stream = io.StringIO()
        with patch.dict('os.environ', {'STORE_UNSUBSCRIBE_TRASH_PAYLOAD': json.dumps(payload)}), \
             patch('sys.stdout', stream):
            self.assertEqual(support.main(), 0)
        self.service.users().messages().send.assert_not_called()
        self.service.users().drafts().create.assert_not_called()
        return json.loads(stream.getvalue())

    def test_only_current_message_trashed_no_reply_and_repeat_is_read_only(self):
        payload = self.payload()
        original_sent_labels = list(self.prior['labelIds'])
        self.assertEqual(self.execute(payload)['status'], 'moved_to_trash')
        self.assertEqual(self.execute(payload)['status'], 'already_trashed')
        self.assertEqual(self.trashed, ['current'])
        self.assertEqual(self.prior['labelIds'], original_sent_labels)
        self.service.users().threads().trash.assert_not_called()

    def test_footer_quoted_history_and_inherited_subject_are_not_requests(self):
        for body in ['Thank you.\n\nUnsubscribe: https://example.invalid/unsubscribe',
                     'Where is my order?\n\nOn Mon, someone wrote:\n> Please unsubscribe me.',
                     'No, do not unsubscribe me.']:
            with self.subTest(body=body):
                self.parent = customer_message('current', 2000, 'person@example.invalid', body)
                self.parent['labelIds'] = ['INBOX']
                self.messages = [self.prior, self.parent]
                with self.assertRaises(RuntimeError):
                    self.execute(self.payload('Please unsubscribe me.' if 'On Mon' in body else 'Unsubscribe'))
        self.assertEqual(self.trashed, [])

    def test_changed_body_context_new_message_and_draft_preserved(self):
        payload = self.payload()
        with self.assertRaises(RuntimeError):
            self.execute({**payload, 'expected_body': 'Old body'})
        self.context['fingerprint'] = 'changed'
        with self.assertRaises(RuntimeError):
            self.execute(payload)
        self.context['fingerprint'] = 'reviewed'
        self.messages.append(customer_message('new', 3000, 'person@example.invalid', 'Please help with my refund.'))
        with self.assertRaises(RuntimeError):
            self.execute(payload)
        self.messages.pop()
        draft = customer_message('draft', 3000, support.SUPPORT_EMAIL, 'Owner draft')
        draft['labelIds'] = ['DRAFT']
        self.messages.append(draft)
        with self.assertRaises(RuntimeError):
            self.execute(payload)
        self.assertEqual(self.trashed, [])

    def test_review_protection_and_saved_trash_are_required(self):
        with self.assertRaises(ValueError):
            self.execute({**self.payload(), 'unsubscribe_only_reviewed': False})
        support.support_protection.assert_thread_actionable.side_effect = support.support_protection.ProtectedThreadError('SOS')
        with self.assertRaises(support.support_protection.ProtectedThreadError):
            self.execute(self.payload())
        self.assertEqual(self.trashed, [])
        support.support_protection.assert_thread_actionable.side_effect = None
        self.fail_verification = True
        with self.assertRaisesRegex(RuntimeError, 'not verified'):
            self.execute(self.payload())

    def test_single_word_body_and_first_authored_subject(self):
        for body in ['UNSUBSCRIBE!', '']:
            with self.subTest(body=body):
                self.parent = customer_message('current', 2000, 'person@example.invalid', body)
                self.parent['labelIds'] = ['INBOX']
                self.parent['payload']['headers'] = [h for h in self.parent['payload']['headers']
                                                       if h['name'].lower() not in {'subject', 'in-reply-to', 'references'}]
                self.parent['payload']['headers'].append({'name': 'Subject', 'value': 'UNSUBSCRIBE!'})
                self.messages = [self.parent]
                self.assertEqual(self.execute(self.payload('UNSUBSCRIBE!'))['status'], 'moved_to_trash')

    def test_phone_signature_samsung_quote_and_apple_mail_opt_out(self):
        cases = [
            ('Unsubscribe\n\nSent from my iPhone', 'Unsubscribe'),
            (_public_support.expand('Unsubscribe\n-------- Original message --------From: Owner at __STORE_NAME__ <__SUPPORT_EMAIL__> '
             'Date: 30/11/26 To: person@example.invalid Subject: Prior offer\nOld campaign'), 'Unsubscribe'),
            ('Apple Mail sent this email to unsubscribe from the message “Unsubscribe”.',
             'Apple Mail sent this email to unsubscribe from the message “Unsubscribe”.'),
        ]
        for body, quote in cases:
            with self.subTest(body=body):
                self.parent = customer_message('current', 2000, 'person@example.invalid', body)
                self.parent['labelIds'] = ['INBOX']
                self.parent['payload']['headers'].append({'name': 'Auto-Submitted', 'value': 'auto-generated'})
                self.messages = [self.parent]
                self.assertTrue(support.is_unsubscribe_only(self.parent, self.messages))
                self.assertIsNotNone(support.candidate_from_thread(self.service, 'thread', self.messages, set())[0])
                self.assertEqual(self.execute(self.payload(quote))['status'], 'moved_to_trash')

    def test_standalone_request_blocks_both_reply_and_draft_but_mixed_case_stays(self):
        payload = {'thread_id': 'thread', 'message_id': 'current', 'body': 'A reply',
                   'send_authorized': True, 'resolution_status': 'verified', 'escalation_required': False}
        for sender in (support._send_reply, support._create_draft):
            with self.assertRaisesRegex(RuntimeError, 'without a reply or draft'):
                sender(self.service, payload)
        for body in ['Please unsubscribe me and refund my order.',
                     'Where is my order?\nUnsubscribe: https://example.invalid/unsubscribe',
                     'Do not unsubscribe me.']:
            mixed = customer_message('current', 2000, 'person@example.invalid', body)
            self.assertFalse(support.is_unsubscribe_only(mixed, [mixed]))
