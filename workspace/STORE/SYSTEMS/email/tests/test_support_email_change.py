"""Email corrections: exact intent, protected context and non-repeating writes."""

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
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import customer_message, module

workflow = module('email_workflow_test', 'support-email-workflow.py')
support = workflow.support


class EmailCorrectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.service = MagicMock()
        self.request = customer_message('original', 1000, 'person@example.invalid',
            'I typed my email wrong, could you correct it to this email address?')
        self.lookup = customer_message('lookup', 2000, support.SUPPORT_EMAIL,
            "I've located order #ORD12345. Please type the full email address for this order.",
            to='person@example.invalid', sent=True)
        self.parent = customer_message('current', 3000, 'person@example.invalid',
            'The email address is person@example.invalid.')
        self.messages = [self.request, self.lookup, self.parent]
        self.order = {'id': 'gid://shopify/Order/1', 'name': '#ORD12345',
            'email': 'person@example.invald', 'updatedAt': '2026-12-01T01:00:00Z',
            'cancelledAt': None, 'confirmationNumber': 'EXACT123', 'displayFulfillmentStatus': 'FULFILLED'}
        self.evidence = {'order_number': 'ORD12345', 'expected_email': 'person@example.invalid',
            'request_thread_id': 'thread', 'request_message_id': 'original',
            'request_context_fingerprint': 'reviewed'}
        self.context = {'complete': True, 'fingerprint': 'reviewed', 'threads': []}
        self.payload = {'thread_id': 'thread', 'message_id': 'current',
            'customer_context_fingerprint': 'reviewed', 'request_reviewed': True,
            'shopify_email_change': self.evidence}
        for target, name, value in [
            (workflow, 'STATE', Path(temp.name) / 'actions.json'),
            (support, 'thread_messages', lambda *a: self.messages),
            (support, 'check_customer_context', lambda *a: self.context),
            (support, 'customer_context', lambda *a: self.context),
            (support.support_protection, 'assert_thread_actionable', MagicMock()),
            (support.support_drafts, 'owned', MagicMock(return_value=None)),
            (workflow.shopify, 'order_by_number', lambda *a: copy.deepcopy(self.order)),
            (workflow.shopify, 'order_by_id', lambda *a: copy.deepcopy(self.order)),
            (support, 'file_completed_reply', MagicMock(side_effect=self.file_reply)),
        ]:
            mocked = patch.object(target, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def save(self, order_id, email):
        self.assertEqual(order_id, self.order['id'])
        self.order.update(email=email, updatedAt='2026-12-02T01:00:00Z')

    def file_reply(self, *args):
        for message in self.messages:
            message['labelIds'] = [label for label in message.get('labelIds', []) if label != 'INBOX']

    def send(self, service, payload):
        support.verify_shopify_email_completion(service, self.parent, payload['body'], payload['shopify_email_change'])
        self.messages.append(customer_message('confirmation', 4000, support.SUPPORT_EMAIL,
            payload['body'], to='person@example.invalid', sent=True))
        self.context = {'complete': True, 'fingerprint': 'after-send', 'threads': []}
        self.file_reply()
        return {'status': 'sent', 'sent_message_id': 'confirmation', 'emails_sent': 1}

    def test_clarification_uses_original_intent_and_exact_prior_sent_order(self):
        result = workflow.plan(self.service, self.payload)
        self.assertEqual(result['status'], 'planned')
        self.assertEqual(result['mutations'], 0)

    def test_email_mention_without_correction_is_not_authority(self):
        self.request = customer_message('original', 1000, 'person@example.invalid', 'Please track my order.')
        self.messages[0] = self.request
        with self.assertRaisesRegex(ValueError, 'authored correction'):
            workflow.plan(self.service, self.payload)

    def test_unbound_order_is_rejected(self):
        self.messages.remove(self.lookup)
        with self.assertRaisesRegex(RuntimeError, 'exact Shopify order'):
            workflow.plan(self.service, self.payload)

    def test_similar_email_is_not_the_requested_address(self):
        self.evidence['expected_email'] = 'someone@example.invalid'
        with self.assertRaises(ValueError):
            workflow.plan(self.service, self.payload)

    def test_protection_and_drafts_precede_any_save(self):
        with patch.object(support.support_protection, 'assert_thread_actionable', side_effect=RuntimeError('SOS')), \
             patch.object(workflow.shopify, 'update_order_email') as save:
            with self.assertRaisesRegex(RuntimeError, 'SOS'):
                workflow.plan(self.service, self.payload)
            save.assert_not_called()
        with patch.object(support.support_drafts, 'owned', side_effect=RuntimeError('Human-edited draft')):
            with self.assertRaisesRegex(RuntimeError, 'draft'):
                workflow.plan(self.service, self.payload)

    def test_order_race_blocks_write(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        self.order['updatedAt'] = '2026-12-02T00:00:00Z'
        with patch.object(workflow.shopify, 'update_order_email') as save:
            with self.assertRaisesRegex(RuntimeError, 'changed since planning'):
                workflow.execute(self.service, key)
            save.assert_not_called()

    def test_completed_flow_saves_and_sends_once_on_fulfilled_order(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        with patch.object(workflow.shopify, 'update_order_email', side_effect=self.save) as save, \
             patch.object(support, 'send_reply', side_effect=self.send) as send:
            first = workflow.execute(self.service, key)
            again = workflow.execute(self.service, key)
            self.assertEqual(first['emails_sent'], 1)
            self.assertEqual(again['emails_sent'], 0)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(workflow.read()['actions'][key]['status'], 'confirmed')

    def test_lost_write_response_reconciles_without_repeating_mutation(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        def lose_response(*args):
            self.save(*args)
            raise TimeoutError('lost response')
        with patch.object(workflow.shopify, 'update_order_email', side_effect=lose_response) as save, \
             patch.object(support, 'send_reply', side_effect=self.send) as send:
            with self.assertRaises(TimeoutError):
                workflow.execute(self.service, key)
            send.assert_not_called()
            self.assertEqual(workflow.read()['actions'][key]['status'], 'attempting')
            workflow.execute(self.service, key)
            self.assertEqual(save.call_count, 1)

    def test_unknown_unsaved_write_never_repeats(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        with patch.object(workflow.shopify, 'update_order_email', side_effect=TimeoutError('unknown')) as save:
            with self.assertRaises(TimeoutError):
                workflow.execute(self.service, key)
            with self.assertRaisesRegex(RuntimeError, 'reconciliation only'):
                workflow.execute(self.service, key)
            self.assertEqual(save.call_count, 1)

    def test_filing_failure_does_not_mark_complete_or_repeat_save_and_reply(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        def failed_filing(service, payload):
            result = self.send(service, payload)
            self.parent['labelIds'].append('INBOX')
            return {**result, 'status': 'sent_label_failed'}
        with patch.object(workflow.shopify, 'update_order_email', side_effect=self.save) as save, \
             patch.object(support, 'send_reply', side_effect=failed_filing) as send:
            with self.assertRaisesRegex(RuntimeError, 'filing failed'):
                workflow.execute(self.service, key)
            self.assertNotEqual(workflow.read()['actions'][key]['status'], 'confirmed')
            workflow.execute(self.service, key)
            self.assertEqual(save.call_count, 1)
            self.assertEqual(send.call_count, 1)

    def test_new_correspondence_after_save_blocks_confirmation_not_another_edit(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        state = workflow.read()
        state['actions'][key]['status'] = 'verified'
        workflow.atomic_json(workflow.STATE, state)
        self.save(self.order['id'], self.evidence['expected_email'])
        self.context['fingerprint'] = 'new-customer-message'
        with patch.object(workflow.shopify, 'update_order_email') as save, \
             patch.object(support, 'send_reply') as send:
            with self.assertRaisesRegex(RuntimeError, 'Fresh complete customer context'):
                workflow.execute(self.service, key)
            save.assert_not_called()
            send.assert_not_called()

    def test_api_mutation_is_email_only_and_single_attempt(self):
        with patch.object(workflow.shopify, 'graphql', return_value={
                'orderUpdate': {'order': {'id': 'gid://shopify/Order/1'}, 'userErrors': []}}) as api:
            workflow.shopify.update_order_email('gid://shopify/Order/1', 'person@example.invalid')
        self.assertEqual(api.call_args.args[1], {'input': {'id': 'gid://shopify/Order/1', 'email': 'person@example.invalid'}})
        self.assertTrue(api.call_args.kwargs['mutation'])


if __name__ == '__main__':
    unittest.main()
