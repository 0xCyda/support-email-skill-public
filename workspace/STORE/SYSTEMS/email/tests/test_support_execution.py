"""New execution paths tested with synthetic mail and fake Shopify, never live sends."""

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
import base64
import copy
import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch, Mock
from test_support_hardening import module, Request, FakeGmail, customer_message, mail, support, workflow, health
import support_drafts as drafts
import support_cases as cases
import support_shopify as shopify
import support_runtime as runtime

address = module('address_test', 'support-address-workflow.py')
refund = module('refund_test', 'support-refund-preview.py')


class DraftApi:
    def __init__(self, gmail): self.gmail = gmail
    def get(self, userId, id, format): return Request(copy.deepcopy(self.gmail.draft_items[id]))
    def send(self, userId, body):
        def perform():
            self.gmail.draft_items.pop(body['id'])
            return self.gmail.send(userId=userId, body=body['message']).execute()
        return Request(callback=perform)


class DraftGmail(FakeGmail):
    def __init__(self):
        super().__init__()
        self.draft_items = {'d1': {'id': 'd1', 'message': {'id': 'draft1', 'threadId': 'abc',
            'raw': base64.urlsafe_b64encode(mail()).decode()}}}
    def drafts(self): return DraftApi(self)


class Isolated(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for obj, attr, name in [(drafts, 'STATE', 'drafts.json'), (cases, 'STATE', 'cases.json'),
                                (address, 'STATE', 'addresses.json'), (runtime, 'MAIL_LEDGER', 'sends.json'),
                                (workflow, 'STATE_PATH', 'warehouse.json')]:
            p = patch.object(obj, attr, Path(self.tmp.name) / name)
            p.start()
            self.addCleanup(p.stop)


class DraftTests(Isolated):
    def test_owner_rejected_send_requires_fresh_authority_to_retry(self):
        from support_protection import ProtectedGmail, OwnerReviewRequired
        g = FakeGmail()
        with patch.object(g, 'send', side_effect=OwnerReviewRequired('local guard')):
            with self.assertRaises(OwnerReviewRequired):
                runtime.send_verified(g, mail(), ['owner-action'], 'abc')
        with self.assertRaisesRegex(RuntimeError, 'unknown'):
            runtime.send_verified(g, mail(), ['owner-action'], 'abc')
        protected = ProtectedGmail(g)
        protected.owner_authorizer = lambda svc, tid, op: tid == 'abc' and op in (None, 'send')
        with patch('support_protection.assert_thread_actionable'):
            result = runtime.send_verified(protected, mail(), ['owner-action'], 'abc')
        self.assertEqual(result['emails_sent'], 1)
        self.assertEqual(g.sends, 1)
        entry = next(iter(json.loads(runtime.MAIL_LEDGER.read_text())['actions'].values()))
        self.assertEqual(len(entry['rejected_attempts']), 1)

    def test_only_untouched_owned_draft_resumes(self):
        g = DraftGmail()
        messages = [{'id': 'draft1', 'labelIds': ['DRAFT']}]
        with self.assertRaisesRegex(RuntimeError, 'Unowned'):
            drafts.owned(g, messages, 'parent')
        drafts.remember(g, 'd1', 'parent', 'missing_fact')
        self.assertEqual(drafts.owned(g, messages, 'parent')['blocker'], 'missing_fact')
        with self.assertRaisesRegex(RuntimeError, 'stale'):
            drafts.owned(g, messages, 'new-parent')
        g.draft_items['d1']['message']['raw'] = base64.urlsafe_b64encode(b'Human edit').decode()
        with self.assertRaisesRegex(RuntimeError, 'Human-edited'):
            drafts.owned(g, messages, 'parent')

    def test_draft_send_lost_response_reconciles_without_resend(self):
        g = DraftGmail()
        g.lose_response = True
        with self.assertRaises(TimeoutError):
            runtime.send_verified(g, mail(), ['draft-action'], 'abc', draft_id='d1')
        self.assertEqual(g.draft_items, {})
        result = runtime.send_verified(g, mail(), ['draft-action'], 'abc', draft_id='d1')
        self.assertEqual(result['emails_sent'], 0)
        self.assertEqual(g.sends, 1)

    def test_last_moment_edit_stops_send_before_intent(self):
        g = DraftGmail()
        drafts.remember(g, 'd1', 'parent', 'fact')
        record = drafts.read()['drafts']['d1']
        g.draft_items['d1']['message']['id'] = 'human-edit-id'
        with self.assertRaisesRegex(RuntimeError, 'changed'):
            runtime.send_verified(g, mail(), ['draft-action'], 'abc', draft_id='d1',
                                 before_send=lambda: drafts.assert_unchanged(g, record))
        self.assertEqual(g.sends, 0)
        self.assertFalse(runtime.MAIL_LEDGER.exists())


class AddressTests(Isolated):
    def setUp(self):
        super().setUp()
        self.parent = customer_message('in1', 1000, 'person@example.invalid', 'Please change my postcode to 03201.')
        self.parent['payload']['headers'].append({'name': 'Message-ID', 'value': '<parent@example.invalid>'})
        self.order = {'id': 'gid://shopify/Order/1', 'name': '#ORD1', 'email': 'person@example.invalid',
            'customer': {'email': 'profile@example.invalid'}, 'updatedAt': 'v1', 'cancelledAt': None,
            'displayFulfillmentStatus': 'UNFULFILLED', 'displayFinancialStatus': 'PAID', 'fulfillments': [],
            'shippingAddress': {'address1': 'Original Street', 'city': 'Town', 'countryCode': 'AU', 'zip': 'old'}}
        self.order['lineItems'] = {'nodes': [{'id': 'physical', 'requiresShipping': True,
            'currentQuantity': 2, 'unfulfilledQuantity': 2}], 'pageInfo': {'hasNextPage': False}}
        self.payload = {'thread_id': 'abc', 'message_id': 'in1', 'order_number': 'ORD1', 'request_reviewed': True,
                        'customer_context_fingerprint': 'facts1', 'changes': {'zip': '03201'}}
        for obj, name, value in [(address.support, 'thread_messages', lambda *_: [self.parent]),
                                  (address.support, 'file_completed_reply', lambda *a: {'archived': True}),
                                  (address.support, 'check_customer_context', lambda *a: None),
                                  (shopify, 'order_by_number', lambda *_: copy.deepcopy(self.order)),
                                  (shopify, 'order_by_id', lambda *_: copy.deepcopy(self.order))]:
            p = patch.object(obj, name, side_effect=value)
            p.start()
            self.addCleanup(p.stop)

    def make_plan(self): return address.plan(None, self.payload)['plan_id']

    def test_unfulfilled_update_preserves_all_unspecified_fields(self):
        ident = self.make_plan()
        def mutate(_, target): self.order['shippingAddress'] = target
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, \
             patch.object(address, 'send_verified', return_value={'id': 'sent', 'emails_sent': 1}) as send:
            result = address.execute(None, ident)
        self.assertTrue(result['address_verified'])
        self.assertEqual(self.order['shippingAddress']['address1'], 'Original Street')
        self.assertEqual(self.order['shippingAddress']['zip'], '03201')
        save.assert_called_once()
        send.assert_called_once()

    def test_fulfillment_race_blocks_mutation(self):
        ident = self.make_plan()
        self.order['displayFulfillmentStatus'] = 'PARTIALLY_FULFILLED'
        self.order['lineItems']['nodes'][0]['unfulfilledQuantity'] = 1
        with patch.object(shopify, 'update_address') as save, patch.object(address, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'allocation missing'):
                address.execute(None, ident)
        save.assert_not_called()
        send.assert_not_called()

    def test_fulfillment_during_write_blocks_confirmation_and_retry(self):
        ident = self.make_plan()
        def mutate(_, target):
            self.order['shippingAddress'] = target
            self.order['displayFulfillmentStatus'] = 'FULFILLED'
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, patch.object(address, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'Fulfilment changed'): address.execute(None, ident)
            with self.assertRaisesRegex(RuntimeError, 'Fulfilment changed'): address.execute(None, ident)
            save.assert_called_once()
        send.assert_not_called()

    def test_lost_save_reconciles_from_target_never_mutates_twice(self):
        ident = self.make_plan()
        def mutate(_, target):
            self.order['shippingAddress'] = target
            raise TimeoutError('lost response')
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, \
             patch.object(address, 'send_verified', return_value={'id': 'sent', 'emails_sent': 1}) as send:
            with self.assertRaises(TimeoutError): address.execute(None, ident)
            send.assert_not_called()
            address.execute(None, ident)
            self.assertEqual(save.call_count, 1)

    def test_unknown_write_old_value_never_retried(self):
        ident = self.make_plan()
        with patch.object(shopify, 'update_address', side_effect=TimeoutError) as save:
            with self.assertRaises(TimeoutError): address.execute(None, ident)
            with self.assertRaisesRegex(RuntimeError, 'outcome unknown'): address.execute(None, ident)
            self.assertEqual(save.call_count, 1)

    def test_readback_mismatch_cannot_confirm(self):
        ident = self.make_plan()
        with patch.object(shopify, 'update_address'), patch.object(address, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'Saved address differs'): address.execute(None, ident)
        send.assert_not_called()

    def test_already_correct_does_not_mutate(self):
        self.order['shippingAddress']['zip'] = '03201'
        ident = self.make_plan()
        with patch.object(shopify, 'update_address') as save, patch.object(address, 'send_verified', return_value={'id': 'sent', 'emails_sent': 1}):
            address.execute(None, ident)
        save.assert_not_called()

    def test_identity_unrequested_fields_and_changed_order_block(self):
        with self.assertRaisesRegex(ValueError, 'Only explicit'):
            address.plan(None, {**self.payload, 'changes': {'billingAddress': 'X'}})
        with self.assertRaisesRegex(ValueError, 'absent'):
            address.plan(None, {**self.payload, 'changes': {'zip': '9999'}})
        ident = self.make_plan()
        self.order['updatedAt'] = 'v2'
        with patch.object(shopify, 'update_address') as save:
            with self.assertRaisesRegex(RuntimeError, 'Order changed'): address.execute(None, ident)
        save.assert_not_called()
        self.order['email'] = 'another@example.invalid'
        with self.assertRaisesRegex(RuntimeError, 'Order reference'): address.plan(None, self.payload)


class RecoveryTests(Isolated):
    def test_legacy_completion_closes_operation_without_hiding_new_question(self):
        parent = customer_message('a', 1000, 'person@example.invalid', 'Change size please')
        sent = customer_message('b', 2000, support.SUPPORT_EMAIL, 'Your size change has been completed.', to='person@example.invalid', sent=True)
        followup = customer_message('c', 3000, 'person@example.invalid', 'What about my other order?')
        record = {'gmail_thread_id': 'abc', 'gmail_message_id': 'a', 'status': 'reconciliation_required',
                  'reconciliation_previous_status': 'direct_sent', 'whatsapp_message_fingerprint': 'proof'}
        service = Mock()
        service.users().messages().get().execute.return_value = sent
        with patch.object(workflow, 'load_state', return_value={'requests': [record]}), patch.object(workflow, 'save_state'), \
             patch.object(workflow.support, 'gmail_service', return_value=service), patch.object(workflow, 'thread_messages', return_value=[parent, sent, followup]), \
             patch.object(workflow.support, 'check_customer_context'), patch.object(workflow, 'live_order_for', return_value={'order_email': 'person@example.invalid'}):
            result = workflow.reconcile_verified({'thread_id': 'abc', 'message_id': 'a', 'resolution_message_id': 'b',
                'customer_context_fingerprint': 'facts', 'same_case_resolution_reviewed': True,
                'resolution_text': 'Your size change has been completed.'})
        self.assertEqual(record['status'], 'customer_notified')
        self.assertTrue(result['preserve_new_inbound'])
        self.assertEqual(result['status'], 'workflow_reconciled')
        self.assertEqual(result['emails_sent'], 0)

    def test_changed_related_thread_blocks_notification(self):
        parent = customer_message('a', 1000, 'person@example.invalid', 'Change size please')
        record = {'gmail_thread_id': 'abc', 'gmail_message_id': 'a', 'status': 'awaiting_reply', 'whatsapp_message_fingerprint': 'proof'}
        context = {'complete': True, 'fingerprint': 'new-context', 'threads': [
            {'thread_id': 'other', 'messages': [{'message_id': 'resolution', 'internal_date_ms': 2000, 'is_draft': False}]}]}
        with patch.object(workflow, 'original_parent', return_value=(parent, [parent])), \
             patch.object(workflow.support, 'customer_context', return_value=context), patch.object(workflow, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'Related conversation changed'):
                workflow._send_existing_or_new(None, record, _public_support.expand('Hi Person,\n\nWe are still checking.\n\nRegards,\n__SIGNATURE_NAME__'))
        send.assert_not_called()

    def test_context_review_never_rolls_back_warehouse_progress(self):
        record = {'gmail_thread_id': 'abc', 'gmail_message_id': 'a', 'status': 'direct_sent',
                  'reconciliation_previous_status': 'queued_direct'}
        with patch.object(workflow, 'load_state', return_value={'requests': [record]}), patch.object(workflow, 'save_state'), \
             patch.object(workflow.support, 'gmail_service'), patch.object(workflow, 'original_parent', return_value=({}, [])), \
             patch.object(workflow.support, 'check_customer_context'):
            workflow.review_pending({'thread_id': 'abc', 'message_id': 'a', 'same_case_still_unresolved': True, 'customer_context_fingerprint': 'fresh'})
        self.assertEqual(record['status'], 'direct_sent')

    def test_receipt_or_reply_does_not_prove_replacement_allocation(self):
        order = {'line_items_complete': True, 'line_items': [{'title': 'SampleProduct Insoles', 'variant_title': 'M US6 / W US7', 'quantity': 3}]}
        self.assertEqual(workflow.order_allocation(order), {'US6': 3})
        order['line_items'][0]['variant_title'] = 'Unknown size'
        with self.assertRaisesRegex(RuntimeError, 'explicit verification'): workflow.order_allocation(order)

    def test_later_support_answer_blocks_regressive_waiting_ack(self):
        parent = customer_message('a', 1000, 'person@example.invalid', 'Change size please')
        sent = customer_message('b', 2000, support.SUPPORT_EMAIL, 'The change was completed.', to='person@example.invalid', sent=True)
        record = {'gmail_thread_id': 'abc', 'gmail_message_id': 'a', 'status': 'awaiting_reply',
                  'whatsapp_message_fingerprint': 'proof'}
        with patch.object(workflow, 'original_parent', return_value=(parent, [parent, sent])), \
             patch.object(workflow, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'regressive'):
                workflow._send_existing_or_new(None, record, _public_support.expand('Hi Person,\n\nWe are still checking.\n\nRegards,\n__SIGNATURE_NAME__'))
        send.assert_not_called()

    def test_pending_queue_is_quarantined_after_new_reply(self):
        parent = customer_message('a', 1000, 'person@example.invalid', 'Change size please')
        parent['labelIds'] = ['INBOX']
        sent = customer_message('b', 2000, support.SUPPORT_EMAIL, 'Completed.', to='person@example.invalid', sent=True)
        state = {'requests': [{'gmail_thread_id': 'abc', 'gmail_message_id': 'a', 'status': 'queued_direct'}]}
        with patch.object(workflow, 'load_state', return_value=state), patch.object(workflow, 'save_state'), \
             patch.object(workflow.support, 'gmail_service'), patch.object(workflow, 'thread_messages', return_value=[parent, sent]), \
             patch.object(workflow.support, 'customer_context', return_value={'complete': True, 'fingerprint': 'fp', 'threads': []}):
            result = workflow.reconcile_pending()
        self.assertEqual(result['needs_review'], 1)
        self.assertEqual(state['requests'][0]['status'], 'reconciliation_required')

    def test_waiting_is_not_an_escalation_until_deadline_or_new_reply(self):
        payload = {'thread_id': 'abc', 'message_id': 'in1', 'customer_context_fingerprint': 'fp1',
                   'disposition': 'waiting_warehouse', 'blocking_reason': 'awaiting_exact_outcome',
                   'next_action': 'check_reply', 'due_at': (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}
        result = cases.record(payload)
        self.assertFalse(result['needs_attention'])
        entry = cases.read()['cases'][runtime.action_id('abc')]
        self.assertEqual(cases.view(entry, 'fp2')['disposition'], 'recheck')
        entry['due_at'] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        self.assertTrue(cases.view(entry, 'fp1')['needs_attention'])
        cases.close('abc')
        self.assertEqual(cases.read()['cases'], {})

    def test_dependency_hold_requires_fresh_failed_attempt_and_recovery(self):
        payload = {'thread_id': 'abc', 'message_id': 'in1', 'customer_context_fingerprint': 'fp1',
                   'disposition': 'blocked_dependency', 'blocking_reason': 'lookup unavailable', 'next_action': 'retry'}
        with self.assertRaisesRegex(ValueError, 'actual dependency_attempt'):
            cases.record(payload)
        payload['dependency_attempt'] = {'operation': 'order lookup', 'failure': 'HTTP 503',
            'recovery': 'bounded read retry also failed', 'checked_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}
        with self.assertRaisesRegex(ValueError, 'current run'):
            cases.record(payload)
        payload['dependency_attempt']['checked_at'] = datetime.now(timezone.utc).isoformat()
        self.assertTrue(cases.record(payload)['needs_attention'])
        self.assertEqual(cases.read()['cases'][runtime.action_id('abc')]['dependency_attempt']['failure'], 'HTTP 503')

    def test_exact_order_email_is_valid_even_when_profile_differs(self):
        self.assertTrue(shopify.identity_matches('checkout@example.invalid', {'email': 'checkout@example.invalid', 'customer': {'email': 'profile@example.invalid'}}))
        self.assertFalse(shopify.identity_matches('third@example.invalid', {'email': 'checkout@example.invalid'}))


class RefundTests(Isolated):
    def test_money_currency_and_prior_refund_checks(self):
        data, suggestion = self.data()
        payload = {'order_number': 'ORD1', 'line_items': [{'line_item_id': 'line1', 'quantity': 2}], 'refund_shipping': False}
        with patch.object(shopify, 'order_by_number', return_value={'id': data['id']}), \
             patch.object(refund, 'snapshot', return_value=data), \
             patch.object(shopify, 'graphql', side_effect=lambda *a, **kw: {'order': {'updatedAt': 'v1', 'suggestedRefund': suggestion}}):
            suggestion['amountSet']['presentmentMoney']['amount'] = '100'
            with self.assertRaisesRegex(RuntimeError, 'exceeds'): refund.preview(payload)
            suggestion['amountSet']['presentmentMoney']['amount'] = '59'
            suggestion['amountSet']['presentmentMoney']['currencyCode'] = 'USD'
            with self.assertRaisesRegex(RuntimeError, 'currency'): refund.preview(payload)
            suggestion['amountSet']['presentmentMoney']['currencyCode'] = 'AUD'
            data['refunds'] = [{'id': 'prior-refund'}]
            data['totalRefundedSet'] = {'presentmentMoney': {'amount': '1', 'currencyCode': 'AUD'}}
            suggestion['suggestedTransactions'][0]['parentTransaction']['status'] = 'PENDING'
            result = refund.preview(payload)
            self.assertIn('prior_refund_requires_reconciliation', result['blockers'])
            self.assertIn('original_payment_not_verified', result['blockers'])
            self.assertFalse(result['execution_enabled'])

    def data(self):
        money = lambda amount: {'presentmentMoney': {'amount': amount, 'currencyCode': 'AUD'}}
        data = {'id': 'gid://shopify/Order/1', 'updatedAt': 'v1', 'presentmentCurrencyCode': 'AUD',
                'refundable': True, 'refunds': [], 'disputes': [], 'totalOutstandingSet': money('0'),
                'lineItems': {'nodes': [{'id': 'line1', 'refundableQuantity': 2}], 'pageInfo': {'hasNextPage': False}}}
        suggestion = {'amountSet': money('59'), 'maximumRefundableSet': money('68.95'),
                      'suggestedTransactions': [{'amountSet': money('59'), 'parentTransaction': {'id': 'capture1', 'status': 'SUCCESS', 'kind': 'CAPTURE'}}]}
        return data, suggestion

    def test_preview_cannot_enable_execution_and_only_calls_query(self):
        data, suggestion = self.data()
        payload = {'order_number': 'ORD1', 'line_items': [{'line_item_id': 'line1', 'quantity': 2}], 'refund_shipping': False}
        with patch.object(shopify, 'order_by_number', return_value={'id': data['id']}), \
             patch.object(refund, 'snapshot', return_value=data), \
             patch.object(shopify, 'graphql', return_value={'order': {'updatedAt': 'v1', 'suggestedRefund': suggestion}}) as query:
            result = refund.preview(payload)
        self.assertFalse(result['execution_enabled'])
        self.assertEqual(result['mutations'], 0)
        self.assertIn('refund_policy_not_finalised', result['blockers'])
        self.assertTrue(query.call_args.args[0].startswith('query'))
        self.assertEqual(query.call_args.args[1]['lines'][0]['restockType'], 'NO_RESTOCK')

    def test_duplicate_and_over_refunded_lines_block_before_calculation(self):
        data, _ = self.data()
        with patch.object(shopify, 'order_by_number', return_value={'id': data['id']}), patch.object(refund, 'snapshot', return_value=data), patch.object(shopify, 'graphql') as query:
            for lines in [[{'line_item_id': 'line1', 'quantity': 3}], [{'line_item_id': 'line1', 'quantity': 1}] * 2]:
                with self.assertRaises(ValueError): refund.preview({'order_number': 'ORD1', 'line_items': lines, 'refund_shipping': False})
            query.assert_not_called()
