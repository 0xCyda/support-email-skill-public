"""No-send tests for SOS exclusions, late labels and queued operational work."""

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
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import support, workflow, whatsapp, customer_message, module
import support_protection as protection


class AngryRefundProtectionTests(unittest.TestCase):
    def setUp(self):
        self.api = MagicMock()
        self.api.users.return_value = self.api
        self.api.labels.return_value.list.return_value.execute.return_value = {'labels': []}
        self.messages = [customer_message('request', 1000, 'person@example.invalid',
            'Since I have not received any reply to my message yesterday, I want to cancel my order.')]
        self.api.threads.return_value.get.return_value.execute.side_effect = lambda **k: {'messages': self.messages}
        self.service = protection.protect_service(self.api, support.owner_refund_review)

    def test_ignored_enquiry_cancellation_is_review_even_after_holding_reply(self):
        self.messages.append(customer_message('reply', 2000, support.SUPPORT_EMAIL,
            'I have asked the warehouse to stop your order.', sent=True))
        candidate, reason = support.candidate_from_thread(self.service, 'thread', self.messages, set())
        self.assertEqual(reason, 'candidate')
        self.assertTrue(candidate['requires_review'])
        self.assertEqual(candidate['review_reason'], 'angry_refund')
        self.assertEqual(candidate['message_id'], 'request')

    def test_fresh_anger_blocks_send_without_blocking_escalation_reads(self):
        with patch.object(support.support_cases, 'read', return_value={'cases': {}}):
            self.assertEqual(len(support.thread_messages(self.service, 'thread')), 1)
            with self.assertRaises(protection.OwnerReviewRequired):
                self.service.users().messages().send(userId='me', body={'threadId': 'thread'}).execute()
        self.api.messages.return_value.send.return_value.execute.assert_not_called()

    def test_review_hold_survives_new_context_and_blocks_filing(self):
        entry = {'thread_id': 'thread', 'customer_context_fingerprint': 'old',
                 'disposition': 'exception', 'blocking_reason': 'angry_refund', 'next_action': 'Owner decides'}
        from support_runtime import action_id
        self.messages[0] = customer_message('new', 3000, 'person@example.invalid', 'Thanks for the update')
        with patch.object(support.support_cases, 'read', return_value={'cases': {action_id('thread'): entry}}):
            self.assertTrue(support.support_cases.view(entry, 'new')['needs_attention'])
            with self.assertRaises(protection.OwnerReviewRequired):
                self.service.users().threads().modify(userId='me', id='thread', body={'removeLabelIds': ['INBOX']}).execute()
        self.api.threads.return_value.modify.return_value.execute.assert_not_called()

    def test_explicit_owner_authorizer_is_send_scoped_and_default_hold_remains(self):
        self.service.owner_authorizer = lambda service, tid, operation: tid == 'thread' and operation == 'send'
        with patch.object(support.support_cases, 'read', return_value={'cases': {}}):
            self.service.users().messages().send(userId='me', body={'threadId': 'thread'}).execute()
            with self.assertRaises(protection.OwnerReviewRequired):
                self.service.users().threads().modify(userId='me', id='thread', body={'removeLabelIds': ['INBOX']}).execute()
        self.api.threads.return_value.modify.return_value.execute.assert_not_called()

    def test_owner_authorizer_cannot_override_sos(self):
        self.service.owner_authorizer = lambda *args: True
        self.api.labels.return_value.list.return_value.execute.return_value = {'labels': [{'id': 'sos', 'name': 'SOS'}]}
        self.messages[0]['labelIds'] = ['INBOX', 'sos']
        with self.assertRaises(protection.ProtectedThreadError):
            self.service.users().messages().send(userId='me', body={'threadId': 'thread'}).execute()
        self.api.messages.return_value.send.return_value.execute.assert_not_called()

    def test_polite_refund_and_quoted_old_anger_do_not_trigger_hint(self):
        for body in ('Please refund my order. Thank you.',
                     'Thank you.\n\nOn Friday Someone wrote:\nI am angry and want a refund.'):
            self.assertFalse(support.owner_refund_review([
                customer_message('new', 3000, 'person@example.invalid', body)]))

    def test_angry_standard_return_is_actionable_without_early_refund_authority(self):
        for body in (
            'The insoles are very disappointing after such a long wait. How do I arrange a return and refund?',
            'I am furious these are uncomfortable. Please tell me how to send them back for a refund.',
            'I am unhappy with these. What steps do I need to take before returning them for a refund?',
        ):
            with self.subTest(body=body):
                self.messages = [customer_message('request', 1000, 'person@example.invalid', body)]
                self.assertTrue(support.standard_return_request(self.messages))
                self.assertFalse(support.owner_refund_review(self.messages))
                with patch.object(support.support_cases, 'read', return_value={'cases': {}}):
                    self.service.users().messages().send(userId='me', body={'threadId': 'thread'}).execute()

    def test_return_words_do_not_release_cancellation_or_dispute_demands(self):
        for body in (
            'I am angry. Cancel my order; I can return it if necessary.',
            'I am disappointed. Refund me without returning anything.',
            'I am angry and refuse to send them back. I want my money back.',
            'I am angry. I want a refund before I return the goods.',
            'I am furious. I will return them but want an immediate refund.',
            'I am angry and want compensation for an injury and a return and refund.',
            'I am unhappy and raised a chargeback. Can I return these for a refund?',
        ):
            with self.subTest(body=body):
                messages = [customer_message('request', 1000, 'person@example.invalid', body)]
                self.assertFalse(support.standard_return_request(messages))
                self.assertTrue(support.owner_refund_review(messages))

    def test_standard_return_still_requires_postage_evidence_before_payment(self):
        refund = module('standard_return_payment_guard_test', 'support-refund-workflow.py')
        self.messages = [customer_message('request', 1000, 'person@example.invalid',
            'I am disappointed. How do I arrange a return and refund?')]
        record = {'thread_id': 'thread', 'message_id': 'request', 'receipt_message_id': 'request',
                  'mode': 'full_bundle', 'status': 'planned'}
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(refund, 'STATE', Path(folder) / 'refund.json'), \
             patch.object(refund, 'read', return_value={'actions': {'plan': record}}), \
             patch.object(refund, 'enabled'), \
             patch.object(refund.shopify, 'graphql') as payment, \
             patch.object(refund, 'atomic_json') as journal, \
             patch.object(support.support_cases, 'read', return_value={'cases': {}}):
            with self.assertRaisesRegex(RuntimeError, 'Exact reviewed customer return-postage evidence required'):
                refund.execute(self.service, 'plan')
        payment.assert_not_called()
        journal.assert_not_called()

    def test_exact_reviewed_standard_return_hold_can_be_reclassified(self):
        from support_runtime import action_id, atomic_json
        cases = support.support_cases
        self.messages = [customer_message('request', 1000, 'person@example.invalid',
            'I am disappointed. How do I arrange a return and refund?')]
        self.messages[0]['labelIds'] = ['INBOX']
        entry = {'thread_id': 'thread', 'message_id': 'request', 'customer_context_fingerprint': 'current',
                 'disposition': 'exception', 'blocking_reason': 'angry_refund', 'next_action': 'Owner decides'}
        payload = {'thread_id': 'thread', 'message_id': 'request',
                   'customer_context_fingerprint': 'current', 'reviewed_standard_return': True}
        with tempfile.TemporaryDirectory() as folder, patch.object(cases, 'STATE', Path(folder) / 'case.json'), \
             patch.object(support, 'check_customer_context', return_value={'complete': True, 'fingerprint': 'current'}):
            atomic_json(cases.STATE, {'cases': {action_id('thread'): entry}})
            result = support.release_standard_return_case(self.service, payload)
            self.assertEqual(result['status'], 'standard_return_reclassified')
            self.assertEqual(cases.read()['cases'], {})
            for changed in ({'message_id': 'older'}, {'customer_context_fingerprint': 'older'},
                            {'blocking_reason': 'policy_exception'}):
                atomic_json(cases.STATE, {'cases': {action_id('thread'): {**entry, **changed}}})
                with self.assertRaises(RuntimeError):
                    support.release_standard_return_case(self.service, payload)
                self.assertIn(action_id('thread'), cases.read()['cases'])

    def test_return_reclassification_preserves_sos_and_current_message_guards(self):
        self.messages = [customer_message('request', 1000, 'person@example.invalid',
            'I am disappointed. How do I arrange a return and refund?')]
        self.messages[0]['labelIds'] = ['INBOX', 'owner-sos']
        self.api.labels.return_value.list.return_value.execute.return_value = {'labels': [{'id': 'owner-sos', 'name': 'SOS'}]}
        payload = {'thread_id': 'thread', 'message_id': 'request',
                   'customer_context_fingerprint': 'current', 'reviewed_standard_return': True}
        with patch.object(support.support_cases, 'release_standard_return') as release:
            with self.assertRaises(protection.ProtectedThreadError):
                support.release_standard_return_case(self.service, payload)
            self.messages[0]['labelIds'] = ['INBOX']
            with self.assertRaises(RuntimeError):
                support.release_standard_return_case(self.service, {**payload, 'message_id': 'older'})
            release.assert_not_called()

    def test_routine_state_updates_cannot_release_owner_hold(self):
        from support_runtime import action_id, atomic_json
        cases = support.support_cases
        entry = {'thread_id': 'thread', 'message_id': 'request', 'customer_context_fingerprint': 'old',
                 'disposition': 'exception', 'blocking_reason': 'angry_refund', 'next_action': 'Owner decides'}
        with tempfile.TemporaryDirectory() as folder, patch.object(cases, 'STATE', Path(folder) / 'case.json'):
            atomic_json(cases.STATE, {'cases': {action_id('thread'): entry}})
            with self.assertRaises(RuntimeError):
                cases.record({**entry, 'disposition': 'waiting_customer', 'blocking_reason': 'clarification'})
            cases.close('thread')
            self.assertEqual(cases.read()['cases'][action_id('thread')]['blocking_reason'], 'angry_refund')
            cases.close('thread', outside_inbox=True)
            self.assertEqual(cases.read()['cases'], {})

    def test_planned_refund_blocks_before_payment_or_journal_write(self):
        refund = module('angry_refund_guard_test', 'support-refund-workflow.py')
        record = {'thread_id': 'thread', 'message_id': 'request', 'status': 'planned'}
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(refund, 'STATE', Path(folder) / 'refund.json'), \
             patch.object(refund, 'read', return_value={'actions': {'plan': record}}), \
             patch.object(refund, 'enabled'), \
             patch.object(refund.shopify, 'graphql') as payment, \
             patch.object(refund, 'atomic_json') as journal, \
             patch.object(support.support_cases, 'read', return_value={'cases': {}}):
            with self.assertRaises(protection.OwnerReviewRequired):
                refund.execute(self.service, 'plan')
        payment.assert_not_called()
        journal.assert_not_called()


class SOSProtectionTests(unittest.TestCase):
    def setUp(self):
        self.api = MagicMock()
        self.api.users.return_value = self.api
        self.api.labels.return_value.list.return_value.execute.return_value = {'labels': [{'id': 'owner-sos', 'name': 'SOS'}]}
        self.messages = [customer_message('old', 1000, 'person@example.invalid', 'Earlier request'),
                         customer_message('new', 2000, 'person@example.invalid', 'Please change the size')]
        self.messages[0]['labelIds'] = ['owner-sos', 'INBOX']
        self.api.threads.return_value.get.return_value.execute.side_effect = lambda **k: {'messages': self.messages}
        self.api.messages.return_value.get.return_value.execute.return_value = {'id': 'old', 'threadId': 'thread'}
        self.api.drafts.return_value.get.return_value.execute.return_value = {'message': {'threadId': 'thread'}}
        self.service = protection.protect_service(self.api)

    def test_any_sos_message_protects_new_replies_and_candidate(self):
        candidate, reason = support.candidate_from_thread(self.service, 'thread', self.messages, {'owner-sos'})
        self.assertIsNone(candidate)
        self.assertEqual(reason, 'protected_sos')
        with self.assertRaises(protection.ProtectedThreadError):
            support.thread_messages(self.service, 'thread')

    def test_scanner_excludes_sos_from_work_and_escalation_membership(self):
        class Batch:
            def __init__(self): self.items = []
            def add(self, request, request_id, callback): self.items.append((request, request_id, callback))
            def execute(self):
                for request, key, callback in self.items:
                    callback(key, request.execute(), None)
        self.api.threads.return_value.list.return_value.execute.return_value = {'threads': [{'id': 'thread'}]}
        self.api.new_batch_http_request.side_effect = Batch
        with patch.object(support.support_cases, 'pending_views', return_value=[]):
            result = support.scan_candidates(self.service, 100, 0)
        self.assertTrue(result['coverage_complete'])
        self.assertEqual(result['candidate_count'], 0)
        self.assertEqual(result['review_queue'], [])
        self.assertEqual(result['inbox_thread_ids'], [])
        self.assertEqual(result['protected_sos_count'], 1)

    def test_every_mail_mutation_and_draft_send_is_blocked(self):
        for kind, action, arguments in (
            ('messages', 'send', {'body': {'threadId': 'thread', 'raw': 'unused'}}),
            ('messages', 'modify', {'id': 'old', 'body': {'removeLabelIds': ['INBOX']}}),
            ('messages', 'trash', {'id': 'old'}),
            ('messages', 'batchModify', {'body': {'ids': ['old'], 'addLabelIds': ['UNREAD']}}),
            ('messages', 'delete', {'id': 'old'}),
            ('threads', 'modify', {'id': 'thread', 'body': {'removeLabelIds': ['owner-sos']}}),
            ('drafts', 'create', {'body': {'message': {'threadId': 'thread'}}}),
            ('drafts', 'update', {'id': 'draft', 'body': {'message': {'threadId': 'thread'}}}),
            ('drafts', 'send', {'body': {'id': 'draft'}}),
            ('drafts', 'delete', {'id': 'draft'}),
        ):
            with self.subTest(kind=kind, action=action):
                raw_method = getattr(getattr(self.api, kind).return_value, action)
                raw_method.return_value.execute.reset_mock()
                request = getattr(getattr(self.service.users(), kind)(), action)(userId='me', **arguments)
                with self.assertRaises(protection.ProtectedThreadError):
                    request.execute()
                raw_method.return_value.execute.assert_not_called()

    def test_late_label_and_batch_cannot_bypass_guard(self):
        self.messages[0]['labelIds'] = ['INBOX']
        request = self.service.users().messages().modify(userId='me', id='old', body={'removeLabelIds': ['INBOX']})
        batch = self.service.new_batch_http_request()
        batch.add(request)
        self.messages[0]['labelIds'].append('owner-sos')
        with self.assertRaises(protection.ProtectedThreadError):
            batch.execute()
        self.api.new_batch_http_request.return_value.execute.assert_not_called()

    def test_unprotected_mail_still_works_and_label_failures_fail_closed(self):
        self.messages[0]['labelIds'] = ['INBOX']
        self.service.users().messages().modify(userId='me', id='old', body={'removeLabelIds': ['INBOX']}).execute()
        self.api.messages.return_value.modify.return_value.execute.assert_called_once()
        self.api.labels.return_value.list.return_value.execute.side_effect = TimeoutError('read failed')
        with self.assertRaises(TimeoutError):
            self.service.users().messages().trash(userId='me', id='old').execute()
        self.api.messages.return_value.trash.return_value.execute.assert_not_called()

    def test_refund_execution_stops_before_payment_or_journal_write(self):
        refund = module('sos_refund', 'support-refund-workflow.py')
        record = {'thread_id': 'thread', 'status': 'planned'}
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(refund, 'STATE', Path(folder) / 'refund.json'), \
             patch.object(refund, 'read', return_value={'actions': {'plan': record}}), \
             patch.object(refund.shopify, 'graphql') as payment, \
             patch.object(refund, 'atomic_json') as journal:
            result = refund.execute(self.service, 'plan')
        self.assertEqual(result['status'], 'protected_sos')
        payment.assert_not_called()
        journal.assert_not_called()
        self.assertEqual(record, {'thread_id': 'thread', 'status': 'planned'})

    def test_queued_size_confirmation_is_left_untouched(self):
        record = {'gmail_thread_id': 'thread', 'gmail_message_id': 'new', 'status': 'direct_sent',
                  'auto_send_customer_confirmation': True}
        original = copy.deepcopy(record)
        with patch.object(workflow, 'load_state', return_value={'requests': [record]}), \
             patch.object(workflow.support, 'gmail_service', return_value=self.service), \
             patch.object(workflow, 'save_state') as save, \
             patch.object(workflow, 'send_existing_or_new') as send:
            result = workflow.send_direct_completions()
        self.assertEqual(result['errors'], 0)
        self.assertEqual(record, original)
        send.assert_not_called()
        save.assert_not_called()

    def test_warehouse_protected_result_does_not_send_or_change_queue(self):
        record = {'gmail_thread_id': 'thread', 'status': 'queued_direct'}
        original = copy.deepcopy(record)
        with patch.object(whatsapp, 'revalidate_queued', return_value={'status': 'protected_sos'}), \
             patch.object(whatsapp, 'send_line') as send, patch.object(whatsapp, 'save_state') as save:
            result = whatsapp.send_queued({'requests': [record]})
        self.assertEqual(result['errors'], 0)
        self.assertEqual(record, original)
        send.assert_not_called()
        save.assert_not_called()

    def test_late_sos_blocks_warehouse_before_send_checkpoint(self):
        record = {'gmail_thread_id': 'thread', 'status': 'queued_direct', 'mode': 'direct',
                  'whatsapp_prompt': 'ORD12345 2x US9'}
        original = copy.deepcopy(record)
        def before_delivery(prompt, before_send):
            before_send()
            self.fail('Protected warehouse action must not be delivered')
        with patch.object(whatsapp, 'revalidate_queued', side_effect=[{}, {'status': 'protected_sos'}]), \
             patch.object(whatsapp, 'visible_messages', return_value=[]), \
             patch.object(whatsapp, 'send_line', side_effect=before_delivery), patch.object(whatsapp, 'save_state'):
            result = whatsapp.send_queued({'requests': [record]})
        self.assertEqual(result['errors'], 0)
        self.assertEqual(record, original)
