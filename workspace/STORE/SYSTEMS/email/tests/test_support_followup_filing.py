"""Regressions for retained Sent copies and the separate answered-work queue."""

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
import json
import tempfile
import unittest
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import support, runtime, FakeGmail, mail, customer_message


class FollowupFilingTests(unittest.TestCase):
    def test_delivery_photos_bind_actual_recipient_order_and_attachment(self):
        parent = customer_message('parent', 1000, 'buyer@example.invalid', 'ORD12345 is still missing.')
        body = 'Do you recognise the doorway in the attached photo?'
        order = {'email': 'buyer@example.invalid'}
        with tempfile.TemporaryDirectory() as directory, \
             patch.object(support, 'ALLOWED_ATTACHMENT_ROOT', Path(directory)), \
             patch.object(support.support_shopify, 'order_by_number', return_value=order):
            folder = Path(directory) / 'delivery-photos' / 'ORD12345'
            folder.mkdir(parents=True)
            photo = folder / 'Doorway.png'
            photo.write_bytes(support.base64.b64decode(
                'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aCFkAAAAASUVORK5CYII='))
            def compose(order_number, attachments):
                return support.build_reply_message(parent, body, attachments, delivery_photo_order=order_number)
            message = BytesParser(policy=policy.default).parsebytes(compose('ORD12345', [str(photo)]))
            attached, = message.iter_attachments()
            self.assertEqual((attached.get_content_type(), attached.get_content_disposition(), attached.get_payload(decode=True)),
                             ('image/png', 'attachment', photo.read_bytes()))
            for number, paths in [(None, [str(photo)]), ('ORD12345', []), ('ORD54321', [str(photo)])]:
                with self.subTest(number=number, paths=paths), self.assertRaises(ValueError):
                    compose(number, paths)
            parent['payload']['headers'].append({'name': 'Reply-To', 'value': 'other@example.invalid'})
            with self.assertRaisesRegex(ValueError, 'verified order email'):
                compose('ORD12345', [str(photo)])

    def test_files_only_answered_prefix_without_losing_obligation_or_new_inbound(self):
        parent = customer_message('parent', 1000, 'person@example.invalid', 'Where is it?')
        parent['labelIds'] = ['INBOX']
        sent = customer_message('sent', 2000, support.SUPPORT_EMAIL, 'I will follow up.', sent=True)
        newer = customer_message('new', 3000, 'person@example.invalid', 'Please check again.')
        newer['labelIds'] = ['INBOX']
        messages = [parent, sent, newer]
        service = MagicMock()
        def modify(**kwargs):
            body = kwargs['body']
            for item in messages:
                if item['id'] in body['ids']:
                    item['labelIds'] = list((set(item['labelIds']) | set(body['addLabelIds'])) - set(body['removeLabelIds']))
            return MagicMock(execute=lambda: {})
        service.users().messages().batchModify.side_effect = modify
        service.users().messages().get.side_effect = lambda **kw: MagicMock(
            execute=lambda: next(item for item in messages if item['id'] == kw['id']))
        case = {'message_id': 'parent', 'tracking_reply_message_id': 'sent', 'disposition': 'waiting_tracking'}
        with patch.object(support, 'thread_messages', return_value=messages), \
             patch.object(support.support_cases, 'read', return_value={'cases': {runtime.action_id('thread'): case}}), \
             patch.object(support.support_cases, 'close') as close, \
             patch.object(support, 'label_ids', return_value={'actioned': 'actioned'}), \
             patch.object(support, 'followup_label_id', return_value='followup'):
            result = support.file_tracking_reply(service, 'thread', 'parent', 'sent')
        self.assertTrue(result['followup_retained'])
        self.assertNotIn('INBOX', parent['labelIds'])
        self.assertIn('SENT', sent['labelIds'])
        self.assertIn('followup', sent['labelIds'])
        self.assertEqual(newer['labelIds'], ['INBOX'])
        close.assert_not_called()

    def test_archived_labelled_case_remains_in_scheduled_pending_queue(self):
        parent = customer_message('parent', 1000, 'person@example.invalid', 'Where is it?')
        parent['labelIds'] = ['followup']
        sent = customer_message('sent', 2000, support.SUPPORT_EMAIL, 'I will follow up.', sent=True)
        sent['labelIds'].append('followup')
        service = MagicMock()
        service.users().threads().list().execute.return_value = {}
        case = {'thread_id': 'thread', 'message_id': 'parent', 'tracking_reply_message_id': 'sent',
                'disposition': 'waiting_tracking', 'customer_context_fingerprint': 'current',
                'blocking_reason': 'delivery_update_promised', 'next_action': 'Check tracking'}
        with patch.object(support.support_protection, 'sos_label_ids', return_value=set()), \
             patch.object(support, 'followup_label_id', return_value='followup'), \
             patch.object(support, 'thread_messages', return_value=[parent, sent]), \
             patch.object(support, 'customer_context', return_value={'complete': True, 'fingerprint': 'current'}), \
             patch.object(support.support_cases, 'pending_views', return_value=[case]), \
             patch.object(support.support_cases, 'close') as close:
            for disposition in ['waiting_tracking', 'waiting_customer']:
                if disposition == 'waiting_customer':
                    case.update(disposition=disposition, blocking_reason='delivery_photo_location',
                                clarification_message_id=case.pop('tracking_reply_message_id'))
                with self.subTest(disposition=disposition):
                    result = support.scan_candidates(service, 30, 0)
                    self.assertTrue(result['coverage_complete'])
                    self.assertEqual(result['inbox_thread_ids'], [])
                    self.assertEqual(result['followup_thread_ids'], ['thread'])
                    self.assertEqual(result['pending_cases'][0]['disposition'], disposition)
        close.assert_not_called()

    def test_overdue_exception_requires_the_current_unanswered_sent_question(self):
        parent = customer_message('parent', 1000, 'person@example.invalid', 'Where is it?')
        parent['labelIds'] = ['followup']
        sent = customer_message('sent', 2000, support.SUPPORT_EMAIL, 'Can you confirm the location?', sent=True)
        case = dict(thread_id='thread', message_id='parent', clarification_message_id='sent',
                    disposition='waiting_customer', customer_context_fingerprint='current',
                    blocking_reason='delivery_photo_location', next_action='Check answer',
                    due_at='2025-01-01T00:00:00+00:00')
        service = MagicMock()
        service.users().threads().list().execute.return_value = {}
        history = [parent, sent]
        context = {'complete':True,'fingerprint':'current'}
        with patch.object(support.support_protection, 'sos_label_ids', return_value=set()), \
             patch.object(support, 'followup_label_id', return_value='followup'), \
             patch.object(support, 'thread_messages', return_value=history), \
             patch.object(support, 'customer_context', return_value=context), \
             patch.object(support.support_cases, 'pending_views', return_value=[case]):
            def pending():
                return support.scan_candidates(service, 30, 0)['pending_cases'][0]
            self.assertTrue(pending()['awaiting_verified_clarification'])
            for labels in ([], ['SENT','TRASH'], ['SENT','SPAM'], ['DRAFT']):
                sent['labelIds'] = labels
                self.assertNotIn('awaiting_verified_clarification', pending())
            sent['labelIds'] = ['SENT']
            history.append(customer_message('new', 3000, 'person@example.invalid', 'Yes.'))
            self.assertNotIn('awaiting_verified_clarification', pending())
            history.pop()
            context['fingerprint'] = 'different'
            self.assertEqual(pending()['disposition'], 'recheck')
            history.pop()
            context['fingerprint'] = 'current'
            self.assertNotIn('awaiting_verified_clarification', pending())

    def test_a_trashed_sent_copy_is_not_verified_or_resent(self):
        gmail = FakeGmail()
        get = gmail.get
        def trashed(**kwargs):
            request = get(**kwargs)
            request.value['labelIds'] = ['SENT', 'TRASH']
            return request
        gmail.get = trashed
        with tempfile.TemporaryDirectory() as directory:
            ledger = Path(directory) / 'send.json'
            for _ in range(2):
                with self.assertRaisesRegex(RuntimeError, 'Sent-copy identity verification failed'):
                    runtime.send_verified(gmail, mail(), ['reply', 'parent'], 'thread', ledger)
            self.assertEqual(gmail.sends, 1)
            self.assertEqual(next(iter(json.loads(ledger.read_text())['actions'].values()))['status'], 'accepted_unverified')


if __name__ == '__main__':
    unittest.main()
