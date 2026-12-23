"""Payment lifecycle regressions with fake Shopify and Gmail; never live refunds."""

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
from unittest.mock import patch
from test_support_hardening import module, customer_message, FakeGmail
import support_runtime as runtime

refund = module('refund_workflow_test', 'support-refund-workflow.py')


class ReceiptMetadataTests(unittest.TestCase):
    def test_mobile_photo_binary_mime_is_presence_only(self):
        self.assertTrue(refund.receipt_attachment_present([{
            'filename': 'image-19-11-26-03-08.jpeg',
            'mime_type': 'application/octet-stream', 'size': 168259}]))

    def test_other_binary_files_and_empty_photos_do_not_qualify(self):
        for name, mime, size in [('receipt.exe', 'application/octet-stream', 100),
                ('receipt.jpg.exe', 'application/octet-stream', 100),
                ('receipt.jpg', 'application/x-msdownload', 100),
                ('receipt.jpeg', 'application/octet-stream', 0),
                ('../receipt.jpeg', 'application/octet-stream', 100)]:
            with self.subTest(name=name, mime=mime, size=size):
                self.assertFalse(refund.receipt_attachment_present([
                    {'filename': name, 'mime_type': mime, 'size': size}]))


class BusinessDayClockTests(unittest.TestCase):
    def test_weekends_and_partial_weekdays_do_not_advance_the_clock(self):
        start = refund.datetime.fromisoformat('2026-10-02T12:00:00+08:00')
        for end, expected in [
                ('2026-10-02T18:00:00+08:00', 0),
                ('2026-10-03T12:00:00+08:00', 0),
                ('2026-10-04T12:00:00+08:00', 0),
                ('2026-10-05T11:59:59+08:00', 0),
                ('2026-10-05T12:00:00+08:00', 1),
                ('2026-10-19T12:00:00+08:00', 11),
                ('2026-10-20T12:00:00+08:00', 12)]:
            with self.subTest(end=end):
                self.assertEqual(refund.elapsed_business_days(start, refund.datetime.fromisoformat(end)), expected)

    def test_utc_timestamps_use_awst_weekday_boundaries(self):
        # Sunday in UTC is already Monday in the synthetic +08 timezone.
        start = refund.datetime.fromisoformat('2026-10-04T16:30:00+00:00')
        self.assertEqual(refund.elapsed_business_days(start,
            refund.datetime.fromisoformat('2026-10-05T16:29:59+00:00')), 0)
        self.assertEqual(refund.elapsed_business_days(start,
            refund.datetime.fromisoformat('2026-10-05T16:30:00+00:00')), 1)

    def test_weekend_purchase_starts_counting_on_monday(self):
        self.assertEqual(refund.elapsed_business_days(
            refund.datetime.fromisoformat('2026-10-03T12:00:00+08:00'),
            refund.datetime.fromisoformat('2026-10-05T12:00:00+08:00')), 1)


class RefundTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.config = root / 'config.json'
        self.config.write_text('{"enabled":true}')
        self.parent = customer_message('in1', 1000, 'person@example.invalid', 'Done and sent. Regards, Alex')
        self.messages = [self.parent]
        self.order = {'id': 'gid://shopify/Order/1', 'name': '#ORD1', 'email': 'person@example.invalid', 'customer': {}, 'cancelledAt': None}
        money = lambda amount: {'presentmentMoney': {'amount': amount, 'currencyCode': 'AUD'}}
        self.snapshot = {'id': self.order['id'], 'updatedAt': 'v1', 'refundable': True, 'refunds': [], 'disputes': [], 'presentmentCurrencyCode': 'AUD',
            'lineItems': {'nodes': [{'id': 'line1', 'title': 'SampleProduct Insoles', 'quantity': 1, 'refundableQuantity': 1},
                                  {'id': 'line2', 'title': 'SampleProduct Insoles', 'quantity': 1, 'refundableQuantity': 1}]},
            'totalRefundedSet': money('0'), 'totalReceivedSet': money('68.85'), 'totalShippingPriceSet': money('9.85')}
        self.calculation = {'order_id': self.order['id'], 'order_updated_at': 'v1', 'refund_shipping': False,
            'line_items': [{'lineItemId': 'line1', 'quantity': 1, 'restockType': 'NO_RESTOCK'},
                           {'lineItemId': 'line2', 'quantity': 1, 'restockType': 'NO_RESTOCK'}],
            'blockers': ['refund_policy_not_finalised'],
            'suggestion': {'amountSet': money('59'), 'suggestedTransactions': [{'gateway': 'gateway',
                'amountSet': money('59'), 'parentTransaction': {'id': 'sale1'}}]}}
        self.extra_prices = {}
        self.payload = {'thread_id': 'thread1', 'message_id': 'in1', 'receipt_message_id': 'in1', 'order_number': 'ORD1',
            'customer_context_fingerprint': 'current', 'bundle_pairs': 2, 'eligibility_evidence': 'Reviewed timely agreed return',
            'eligibility_verified': True, 'refund_remedy_verified': True, 'receipt_reviewed': True,
            'full_bundle_return': True, 'no_exceptions': True}
        self.refunds = []
        self.payments = 0
        self.payment_status = 'SUCCESS'
        self.lose_payment = False
        self.save_payment = True
        self.gmail = FakeGmail()
        self.fingerprint = 'current'
        self.files = 0
        for obj, attr, value in [(refund, 'STATE', root / 'refunds.json'), (refund, 'CONFIG', self.config),
                                  (runtime, 'MAIL_LEDGER', root / 'sends.json')]:
            p = patch.object(obj, attr, value); p.start(); self.addCleanup(p.stop)
        for obj, attr, fn in [
            (refund.support, 'gmail_service', lambda: self.gmail),
            (refund.shopify, 'order_by_number', lambda *_: copy.deepcopy(self.order)),
            (refund.preview, 'snapshot', lambda *_: copy.deepcopy(self.snapshot)),
            (refund.preview, 'preview', lambda *_: copy.deepcopy(self.calculation)),
            (refund.shopify, 'graphql', self.graphql),
            (refund.support, 'thread_messages', lambda *_: self.messages),
            (refund.support, 'attachment_metadata', lambda *_: [{'mime_type': 'image/jpeg'}]),
            (refund.support, 'customer_context', lambda *_: {'complete': True, 'fingerprint': self.fingerprint}),
            (refund.support_drafts, 'owned', lambda *_: None),
            (refund.support, 'file_resolved_case', self.file_case)]:
            p = patch.object(obj, attr, side_effect=fn); p.start(); self.addCleanup(p.stop)

    def file_case(self, service, payload):
        # The shared filing guard must freshly verify exact-order references
        # when historical inbound addresses differ from the reply recipient.
        self.assertEqual(payload['order_identity_evidence'], {'order_number': 'ORD1'})
        self.files += 1
        return {'status': 'resolved_case_archived'}

    def test_delivered_return_without_attachment_refunds_and_files_once(self):
        self.parent = customer_message('in1', 1000, 'person@example.invalid',
            'My return was delivered on October 28. What about return postage? Regards, Alex')
        self.messages = [self.parent]
        self.payload.update(mode='delivered_return', return_delivery_reviewed=True,
            return_delivered_quote='My return was delivered on October 28', return_postage_raised=True)
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        self.snapshot['totalReceivedSet']['presentmentMoney']['amount'] = '59'
        with patch.object(refund.support, 'attachment_metadata', return_value=[]):
            plan = refund.plan(self.gmail, self.payload)
            refund.execute(self.gmail, plan['plan_id'])
            refund.execute(self.gmail, plan['plan_id'])
        self.assertEqual(self.payments, 1)
        record = refund.read()['actions'][plan['plan_id']]
        self.assertIn('cannot reimburse return postage', record['confirmation_body'])
        self.assertNotIn('includes the original shipping charge', record['confirmation_body'])
        self.assertTrue(record['filed'])

    def test_three_pairs_and_full_order_paid_socks_are_supported(self):
        self.snapshot['lineItems']['nodes'].append({'id': 'line3', 'title': 'SampleProduct Insoles', 'quantity': 1, 'refundableQuantity': 1})
        self.payload['bundle_pairs'] = 3
        refund.full_bundle(self.payload)
        self.snapshot['lineItems']['nodes'][-1]['title'] = 'Compression Socks'
        self.config.write_text(json.dumps({'enabled': True, 'full_order_return_authority': 'Owner correction'}))
        self.payload.update(mode='full_order_return', no_retained_items_reviewed=True)
        with patch.object(refund.preview, 'preview', return_value=self.calculation) as calculate:
            refund.full_bundle(self.payload)
        selection = calculate.call_args.args[0]
        self.assertFalse(selection['refund_shipping'])
        self.assertEqual(len(selection['line_items']), 3)
        self.snapshot['lineItems']['nodes'][-1]['refundableQuantity'] = 0
        with self.assertRaises(RuntimeError):
            refund.full_bundle(self.payload)
    def test_delivered_return_requires_exact_current_delivery_statement(self):
        self.payload.update(mode='delivered_return', return_delivery_reviewed=True,
            return_delivered_quote='The return arrived', return_postage_raised=False)
        with self.assertRaisesRegex(RuntimeError, 'return-delivery statement'):
            refund.plan(self.gmail, self.payload)
        self.assertEqual(self.payments, 0)

    def test_delivered_return_includes_paid_shipping_not_external_postage(self):
        self.payload.update(mode='delivered_return', return_postage_raised=True)
        self.calculation['suggestion']['amountSet']['presentmentMoney']['amount'] = '68.85'
        money = lambda amount: {'presentmentMoney': {'amount': amount, 'currencyCode': 'AUD'}}
        detail = {'order': {'updatedAt': 'v1', 'suggestedRefund': {'shipping': {
            'amountSet': money('9.85'), 'taxSet': money('0.00')}}}}
        with patch.object(refund.shopify, 'graphql', return_value=detail), patch.object(
                refund.preview, 'preview', return_value=self.calculation) as preview_call:
            _, result = refund.full_bundle(self.payload)
        self.assertTrue(preview_call.call_args.args[0]['refund_shipping'])
        self.assertEqual(result['shipping_input'], {'fullRefund': True})
        self.assertEqual(result['shipping_expected']['subtotal'], '9.85')

    def graphql(self, query, variables, mutation=False):
        if not mutation and 'lineItems(first:250)' in query:
            return {'order': {'lineItems': {'nodes': [
                {'id': i['id'], 'discountedTotalSet': {'presentmentMoney': {'amount': self.extra_prices.get(i['id'], '0'), 'currencyCode': 'AUD'}},
                 'priceAfterAllDiscountsBeforeTaxesSet': {'presentmentMoney': {'amount': self.extra_prices.get(i['id'], '0'), 'currencyCode': 'AUD'}}}
                for i in self.snapshot['lineItems']['nodes']], 'pageInfo': {'hasNextPage': False}}}}
        if not mutation: return {'order': {'updatedAt': self.snapshot['updatedAt'], 'refunds': copy.deepcopy(self.refunds)}}
        self.payments += 1
        self.input = variables['input']
        self.assertIn('@idempotent', query)
        if self.save_payment:
            conn = lambda nodes: {'nodes': nodes, 'pageInfo': {'hasNextPage': False}}
            payment_amount = str(sum((refund.Decimal(t['amount']) for t in self.input['transactions']), refund.Decimal('0')))
            shipping_lines = []
            if self.input['shipping'].get('fullRefund'):
                shipping_lines = [{'subtotalAmountSet': {'presentmentMoney': {'amount': '9.85', 'currencyCode': 'AUD'}},
                    'taxAmountSet': {'presentmentMoney': {'amount': '0.00', 'currencyCode': 'AUD'}}}]
            self.refunds = [{'id': 'refund1', 'note': self.input['note'],
                'totalRefundedSet': {'presentmentMoney': {
                    'amount': '0' if self.payment_status == 'PENDING' else payment_amount, 'currencyCode': 'AUD'}},
                'refundLineItems': conn([{'lineItem': {'id': i['lineItemId']}, 'quantity': i['quantity'],
                                         'restockType': i['restockType']} for i in self.input['refundLineItems']]),
                'refundShippingLines': conn(shipping_lines),
                'transactions': conn([{'id': 'transaction' + str(n), 'status': self.payment_status, 'kind': 'REFUND',
                    'gateway': t['gateway'], 'parentTransaction': {'id': t['parentId']},
                    'amountSet': {'presentmentMoney': {'amount': t['amount'], 'currencyCode': 'AUD'}}}
                    for n, t in enumerate(self.input['transactions'])])}]
        if self.lose_payment: raise TimeoutError('lost payment response')
        return {'refundCreate': {'refund': {'id': 'refund1'}, 'userErrors': []}}

    def plan(self): return refund.plan(self.gmail, self.payload)['plan_id']

    def test_success_exact_payment_and_duplicate_receipt(self):
        key = self.plan()
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['payment_status'], 'SUCCESS')
        self.assertIn('refund for order ORD1.', refund.read()['actions'][key]['confirmation_body'])
        self.assertEqual(self.input['shipping'], {'fullRefund': False, 'amount': '0.00'})
        self.assertFalse(self.input['notify'])
        self.assertEqual(len(self.input['refundLineItems']), 2)
        self.payload['message_id'] = 'another_receipt'
        self.assertEqual(self.plan(), key)
        repeated = refund.execute(self.gmail, key)
        self.assertEqual(repeated['emails_sent'], 0)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_missing_receipt_blocks_payment(self):
        with patch.object(refund.support, 'attachment_metadata', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'return-postage evidence required'): self.plan()
        self.assertEqual(self.payments, 0)

    def test_binary_mime_return_photo_refunds_once_and_files(self):
        self.parent = customer_message('in1', 1000, 'person@example.invalid', 'Sent from myMail for iOS')
        self.messages = [self.parent]
        with patch.object(refund.support, 'attachment_metadata', return_value=[{
                'filename': 'image-19-11-26-03-08.jpeg',
                'mime_type': 'application/octet-stream', 'size': 168259}]):
            key = self.plan()
            refund.execute(self.gmail, key)
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertTrue(refund.read()['actions'][key]['filed'])

    def test_exception_or_partial_return_never_plans(self):
        for flag in ('no_exceptions', 'full_bundle_return', 'eligibility_verified', 'refund_remedy_verified'):
            with self.subTest(flag=flag):
                self.payload[flag] = False
                with self.assertRaises(ValueError): self.plan()
                self.payload[flag] = True

    def test_prior_refund_and_dispute_block_payment(self):
        for field in ('refunds', 'disputes'):
            self.snapshot[field] = [{'id': 'prior'}]
            with self.assertRaises(RuntimeError): self.plan()
            self.snapshot[field] = []

    def old_size_adjustment(self, restock_type='NO_RESTOCK'):
        self.snapshot['refunds'] = [{'id': 'old-adjustment'}]
        self.snapshot['lineItems']['nodes'].append({'id': 'old-line', 'title': 'SampleProduct Insoles',
            'quantity': 2, 'currentQuantity': 0, 'refundableQuantity': 0})
        connection = lambda nodes: {'nodes': nodes, 'pageInfo': {'hasNextPage': False}}
        self.refunds = [{'id': 'old-adjustment', 'note': None,
            'totalRefundedSet': {key: {'amount': '0', 'currencyCode': 'AUD'}
                                for key in ('shopMoney', 'presentmentMoney')},
            'refundLineItems': connection([{'lineItem': {'id': 'old-line'}, 'quantity': 2, 'restockType': restock_type}]),
            'refundShippingLines': connection([]), 'transactions': connection([])}]

    def test_zero_value_size_adjustment_refunds_only_current_pairs_once(self):
        self.old_size_adjustment()
        key = self.plan()
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['payment_status'], 'SUCCESS')
        self.assertEqual([i['lineItemId'] for i in self.input['refundLineItems']], ['line1', 'line2'])
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_zero_value_cancelled_item_removal_refunds_only_current_pairs_once(self):
        self.old_size_adjustment('CANCEL')
        key = self.plan()
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['payment_status'], 'SUCCESS')
        self.assertEqual([i['lineItemId'] for i in self.input['refundLineItems']], ['line1', 'line2'])
        self.assertTrue(all(i['restockType'] == 'NO_RESTOCK' for i in self.input['refundLineItems']))
        self.assertEqual(self.input['transactions'][0]['amount'], '59')
        self.assertFalse(self.input['shipping']['fullRefund'])
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertTrue(refund.read()['actions'][key]['filed'])

    def test_zero_adjustment_rejects_other_or_unknown_restock_types(self):
        for kind in ('RETURN', 'LEGACY_RESTOCK', '', None, 'cancel'):
            with self.subTest(restock_type=kind):
                self.old_size_adjustment(kind)
                with self.assertRaisesRegex(RuntimeError, 'Unverified historical line adjustment'):
                    self.plan()
                self.snapshot['lineItems']['nodes'].pop()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_zero_adjustment_rejects_payment_incomplete_or_active_line_evidence(self):
        self.old_size_adjustment()
        baseline = copy.deepcopy((self.snapshot, self.refunds))
        for kind in ('NO_RESTOCK', 'CANCEL'):
            for problem in ('pending_transaction', 'zero_transaction', 'shipping', 'pagination',
                            'transaction_pagination', 'shipping_pagination', 'active_line',
                            'refundable_line', 'partial_reversal', 'paid_refund', 'shop_paid_refund',
                            'unknown_automation', 'missing_record', 'changed_history', 'missing_line',
                            'zero_quantity', 'boolean_quantity', 'wrong_currency'):
                with self.subTest(restock_type=kind, problem=problem):
                    self.snapshot, self.refunds = copy.deepcopy(baseline)
                    old = self.refunds[0]
                    old['refundLineItems']['nodes'][0]['restockType'] = kind
                    if problem in {'pending_transaction', 'zero_transaction'}:
                        old['transactions']['nodes'] = [{'id': 'tx', 'status': 'PENDING', 'amount': '0' if problem == 'zero_transaction' else '59'}]
                    elif problem == 'shipping': old['refundShippingLines']['nodes'] = [{'id': 'shipping'}]
                    elif problem == 'pagination': old['refundLineItems']['pageInfo']['hasNextPage'] = True
                    elif problem == 'transaction_pagination': old['transactions']['pageInfo']['hasNextPage'] = True
                    elif problem == 'shipping_pagination': old['refundShippingLines']['pageInfo']['hasNextPage'] = True
                    elif problem == 'active_line': self.snapshot['lineItems']['nodes'][-1]['currentQuantity'] = 1
                    elif problem == 'refundable_line': self.snapshot['lineItems']['nodes'][-1]['refundableQuantity'] = 1
                    elif problem == 'partial_reversal': old['refundLineItems']['nodes'][0]['quantity'] = 1
                    elif problem == 'paid_refund': old['totalRefundedSet']['presentmentMoney']['amount'] = '59'
                    elif problem == 'shop_paid_refund': old['totalRefundedSet']['shopMoney']['amount'] = '59'
                    elif problem == 'unknown_automation': old['note'] = _public_support.expand('__STORE_NAME__ auto-return unresolved-key')
                    elif problem == 'missing_record': self.refunds = []
                    elif problem == 'changed_history': self.refunds.append(copy.deepcopy(old))
                    elif problem == 'missing_line': self.snapshot['lineItems']['nodes'].pop()
                    elif problem == 'zero_quantity': old['refundLineItems']['nodes'][0]['quantity'] = 0
                    elif problem == 'boolean_quantity': old['refundLineItems']['nodes'][0]['quantity'] = True
                    elif problem == 'wrong_currency': old['totalRefundedSet']['presentmentMoney']['currencyCode'] = 'USD'
                    with self.assertRaises(RuntimeError): self.plan()
                    self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_zero_adjustment_rechecked_before_payment(self):
        self.old_size_adjustment()
        key = self.plan()
        self.refunds[0]['transactions']['nodes'] = [{'id': 'new-payment'}]
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_cancelled_item_adjustment_rechecked_before_payment(self):
        self.old_size_adjustment('CANCEL')
        key = self.plan()
        self.refunds[0]['transactions']['nodes'] = [{'id': 'new-payment'}]
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_identity_or_human_draft_blocks_payment(self):
        self.order['email'] = 'other@example.invalid'
        with self.assertRaisesRegex(RuntimeError, 'identity'): self.plan()
        self.order['email'] = 'person@example.invalid'
        with patch.object(refund.support_drafts, 'owned', side_effect=RuntimeError('Human draft')):
            with self.assertRaisesRegex(RuntimeError, 'Human'): self.plan()

    def test_order_or_context_change_stops_execution(self):
        key = self.plan()
        self.calculation['order_updated_at'] = 'v2'
        with self.assertRaisesRegex(RuntimeError, 'changed'): refund.execute(self.gmail, key)
        self.calculation['order_updated_at'] = 'v1'
        self.fingerprint = 'new'
        with self.assertRaisesRegex(RuntimeError, 'changed'): refund.execute(self.gmail, key)
        self.assertEqual(self.payments, 0)

    def test_disabled_stops_new_payment(self):
        key = self.plan()
        self.config.write_text('{"enabled":false}')
        with self.assertRaisesRegex(RuntimeError, 'disabled'): refund.execute(self.gmail, key)
        self.assertEqual(self.payments, 0)

    def test_lost_payment_response_reconciles_without_second_refund(self):
        key = self.plan(); self.lose_payment = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        self.assertEqual(self.gmail.sends, 0)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_unknown_payment_never_reissued(self):
        key = self.plan(); self.lose_payment = True; self.save_payment = False
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        with self.assertRaisesRegex(RuntimeError, 'unknown'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 0))

    def test_failed_transaction_cannot_claim_refund(self):
        key = self.plan(); self.payment_status = 'FAILURE'
        with self.assertRaisesRegex(RuntimeError, 'transaction failed'): refund.execute(self.gmail, key)
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 0))

    def test_pending_confirmation_then_settlement_no_repeat(self):
        key = self.plan(); self.payment_status = 'PENDING'
        refund.execute(self.gmail, key)
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn('initiated', body)
        self.assertNotIn('59', body)
        self.assertEqual(len(refund.pending()['pending_refunds']), 1)
        self.refunds[0]['transactions']['nodes'][0]['status'] = 'SUCCESS'
        self.refunds[0]['totalRefundedSet']['presentmentMoney']['amount'] = '59'
        refund.execute(self.gmail, key)
        self.assertEqual(refund.pending()['pending_refunds'], [])
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_lost_confirmation_response_never_resends(self):
        key = self.plan(); self.gmail.lose_response = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_shipping_or_amount_readback_mismatch_blocks_confirmation(self):
        key = self.plan(); self.lose_payment = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        self.refunds[0]['refundShippingLines']['nodes'] = [{'amount': '9.85'}]
        with self.assertRaisesRegex(RuntimeError, 'shipping'): refund.execute(self.gmail, key)
        self.assertEqual(self.gmail.sends, 0)

    def test_name_and_order_reference_accepts_alternate_sender(self):
        self.order.update(email='checkout@example.invalid', customer={'firstName': 'Alex', 'lastName': 'Smith'})
        self.parent['payload']['headers'] = [{'name': 'From', 'value': 'Alex Smith <person@example.invalid>'},
                                             {'name': 'Subject', 'value': 'Return #ORD1'}]
        result = refund.execute(self.gmail, self.plan())
        self.assertEqual(result['payment_status'], 'SUCCESS')
        self.assertEqual(self.payments, 1)

    def test_missing_or_wrong_order_blocks_alternate_sender(self):
        self.order.update(email='checkout@example.invalid', customer={'firstName': 'Alex', 'lastName': 'Smith'})
        for sender, subject in [('Alex Jones', 'Return #ORD10'), ('Alex Smith', 'Return')]:
            self.parent['payload']['headers'] = [{'name': 'From', 'value': sender + ' <person@example.invalid>'},
                                                 {'name': 'Subject', 'value': subject}]
            with self.assertRaisesRegex(RuntimeError, 'identity'): self.plan()
        self.assertEqual(self.payments, 0)

    def test_order_change_after_plan_blocks_payment(self):
        self.order.update(email='checkout@example.invalid', customer={'firstName': 'Alex', 'lastName': 'Smith'})
        self.parent['payload']['headers'] = [{'name': 'From', 'value': 'Alex Smith <person@example.invalid>'},
                                             {'name': 'Subject', 'value': 'Return #ORD1'}]
        key = self.plan()
        self.order['name'] = '#ORD10'
        with self.assertRaisesRegex(RuntimeError, 'identity'): refund.execute(self.gmail, key)
        self.assertEqual(self.payments, 0)

    def test_mixed_product_order_requires_escalation(self):
        self.snapshot['lineItems']['nodes'][0]['title'] = 'Compression socks'
        self.extra_prices['line1'] = '20'
        with self.assertRaisesRegex(RuntimeError, 'Paid non-SampleProduct'): self.plan()

    def test_fully_discounted_gift_does_not_reduce_paid_offer_refund(self):
        self.snapshot['lineItems']['nodes'].append(
            {'id': 'gift', 'title': 'Promotional gift', 'quantity': 1, 'refundableQuantity': 1})
        key = self.plan()
        self.assertEqual(refund.read()['actions'][key]['preview']['suggestion']['amountSet']['presentmentMoney']['amount'], '59')
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual([i['lineItemId'] for i in self.input['refundLineItems']], ['line1', 'line2'])

    def promotional_gift_after_size_adjustment(self, restock_type='NO_RESTOCK'):
        self.old_size_adjustment(restock_type)
        self.snapshot['lineItems']['nodes'].append(
            {'id': 'gift', 'title': 'Promotional gift', 'quantity': 1, 'refundableQuantity': 1})

    def assert_adjusted_offer_refunds_once(self, restock_type):
        self.promotional_gift_after_size_adjustment(restock_type)
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual([i['lineItemId'] for i in self.input['refundLineItems']], ['line1', 'line2'])
        self.assertEqual(self.input['transactions'][0]['amount'], '59')
        self.assertFalse(self.input['shipping']['fullRefund'])
        self.assertTrue(refund.read()['actions'][key]['filed'])

    def test_adjusted_offer_with_free_gift_refunds_current_paid_lines_once(self):
        self.assert_adjusted_offer_refunds_once('NO_RESTOCK')

    def test_cancel_adjusted_offer_with_free_gift_refunds_current_paid_lines_once(self):
        self.assert_adjusted_offer_refunds_once('CANCEL')

    def prior_shipping_refund(self):
        money = lambda amount: {'presentmentMoney': {'amount': amount, 'currencyCode': 'AUD'}}
        connection = lambda nodes: {'nodes': nodes, 'pageInfo': {'hasNextPage': False}}
        self.snapshot['refunds'] = [{'id': 'shipping-refund'}]
        self.snapshot['totalRefundedSet'] = money('9.85')
        self.refunds = [{'id': 'shipping-refund', 'totalRefundedSet': money('9.85'),
            'refundLineItems': connection([]),
            'refundShippingLines': connection([{'subtotalAmountSet': money('9.85'),
                'taxAmountSet': money('0')}]),
            'transactions': connection([{'id': 'shipping-tx', 'status': 'SUCCESS', 'kind': 'REFUND',
                'gateway': 'gateway', 'amountSet': money('9.85'),
                'parentTransaction': {'id': 'sale1', 'kind': 'SALE', 'status': 'SUCCESS'}}])}]

    def test_settled_shipping_refund_preserves_receipt_backed_product_refund(self):
        self.prior_shipping_refund()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual(self.input['transactions'][0]['amount'], '59')
        self.assertFalse(self.input['shipping']['fullRefund'])
        self.assertEqual([i['lineItemId'] for i in self.input['refundLineItems']], ['line1', 'line2'])

    def test_prior_shipping_refund_does_not_remove_postage_evidence_requirement(self):
        self.prior_shipping_refund()
        with patch.object(refund.support, 'attachment_metadata', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'return-postage evidence required'):
                self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_return_history_missing_money_fails_closed(self):
        self.prior_shipping_refund()
        baseline = copy.deepcopy(self.snapshot)
        for field in ('totalRefundedSet', 'totalShippingPriceSet'):
            with self.subTest(field=field):
                self.snapshot = copy.deepcopy(baseline)
                self.snapshot.pop(field)
                with self.assertRaisesRegex(RuntimeError, 'money/currency mismatch'):
                    refund.preview.reconcile_return_refunds(self.snapshot)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_shipping_refund_is_rechecked_before_product_payment(self):
        self.prior_shipping_refund()
        key = self.plan()
        self.refunds[0]['transactions']['nodes'][0]['status'] = 'PENDING'
        with self.assertRaisesRegex(RuntimeError, 'shipping refund'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_shipping_reconciliation_rejects_paid_products_unsettled_and_incomplete_history(self):
        self.prior_shipping_refund()
        baseline = copy.deepcopy((self.snapshot, self.refunds))
        for problem in ('product_line', 'missing_shipping', 'missing_transaction', 'pending',
                        'wrong_kind', 'missing_parent', 'wrong_parent', 'wrong_currency',
                        'transaction_amount', 'shipping_amount', 'order_total', 'partial_shipping',
                        'negative_amount', 'duplicate_transaction', 'duplicate_refund', 'missing_refund',
                        'changed_history', 'line_pagination', 'shipping_pagination', 'transaction_pagination'):
            with self.subTest(problem=problem):
                self.snapshot, self.refunds = copy.deepcopy(baseline)
                old = self.refunds[0]
                tx = old['transactions']['nodes'][0]
                if problem == 'product_line': old['refundLineItems']['nodes'] = [{'quantity': 1}]
                elif problem == 'missing_shipping': old['refundShippingLines']['nodes'] = []
                elif problem == 'missing_transaction': old['transactions']['nodes'] = []
                elif problem == 'pending': tx['status'] = 'PENDING'
                elif problem == 'wrong_kind': tx['kind'] = 'SALE'
                elif problem == 'missing_parent': tx['parentTransaction'] = None
                elif problem == 'wrong_parent': tx['parentTransaction']['status'] = 'PENDING'
                elif problem == 'wrong_currency': tx['amountSet']['presentmentMoney']['currencyCode'] = 'USD'
                elif problem == 'transaction_amount': tx['amountSet']['presentmentMoney']['amount'] = '9'
                elif problem == 'shipping_amount': old['refundShippingLines']['nodes'][0]['subtotalAmountSet']['presentmentMoney']['amount'] = '9'
                elif problem == 'order_total': self.snapshot['totalRefundedSet']['presentmentMoney']['amount'] = '10'
                elif problem == 'partial_shipping': self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '10'
                elif problem == 'negative_amount': tx['amountSet']['presentmentMoney']['amount'] = '-9.85'
                elif problem == 'duplicate_transaction': old['transactions']['nodes'].append(copy.deepcopy(tx))
                elif problem == 'duplicate_refund': self.refunds.append(copy.deepcopy(old))
                elif problem == 'missing_refund': self.refunds = []
                elif problem == 'changed_history': old['id'] = 'another-refund'
                elif problem == 'line_pagination': old['refundLineItems']['pageInfo']['hasNextPage'] = True
                elif problem == 'shipping_pagination': old['refundShippingLines']['pageInfo']['hasNextPage'] = True
                else: old['transactions']['pageInfo']['hasNextPage'] = True
                with self.assertRaises(RuntimeError):
                    refund.full_bundle(self.payload)
                self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_delivered_return_does_not_repeat_already_refunded_shipping(self):
        self.prior_shipping_refund()
        self.payload.update(mode='delivered_return', return_postage_raised=True)
        _, calculation = refund.full_bundle(self.payload)
        self.assertFalse(calculation['refund_shipping'])

    def test_adjusted_offer_promotional_coverage_still_requires_every_original_line(self):
        self.promotional_gift_after_size_adjustment()
        for problem in ('missing_old_line', 'missing_paid_line', 'missing_gift',
                        'unexpected_line', 'duplicate_line', 'pagination'):
            with self.subTest(problem=problem):
                def incomplete(query, variables, mutation=False):
                    result = self.graphql(query, variables, mutation)
                    if not mutation and 'lineItems(first:250)' in query:
                        connection = result['order']['lineItems']
                        nodes = connection['nodes']
                        missing = {'missing_old_line': 'old-line', 'missing_paid_line': 'line1',
                                   'missing_gift': 'gift'}.get(problem)
                        if missing:
                            connection['nodes'] = [i for i in nodes if i['id'] != missing]
                        elif problem == 'unexpected_line':
                            nodes.append(dict(nodes[0], id='unreviewed-line'))
                        elif problem == 'duplicate_line':
                            nodes.append(copy.deepcopy(nodes[0]))
                        else:
                            connection['pageInfo']['hasNextPage'] = True
                    return result
                with patch.object(refund.shopify, 'graphql', side_effect=incomplete):
                    with self.assertRaisesRegex(RuntimeError, 'Promotional item allocation coverage incomplete'):
                        refund.full_bundle(self.payload)
                self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_adjusted_offer_does_not_exempt_paid_or_unverified_gifts(self):
        self.promotional_gift_after_size_adjustment()
        self.extra_prices['gift'] = '5'
        with self.assertRaisesRegex(RuntimeError, 'Paid non-SampleProduct'):
            self.plan()
        self.extra_prices['gift'] = '0'
        self.calculation['suggestion']['amountSet']['presentmentMoney']['amount'] = '54'
        with self.assertRaisesRegex(RuntimeError, 'full product payment'):
            self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_adjusted_offer_promotional_coverage_is_rechecked_before_payment(self):
        self.promotional_gift_after_size_adjustment()
        key = self.plan()
        def changed_detail(query, variables, mutation=False):
            result = self.graphql(query, variables, mutation)
            if not mutation and 'lineItems(first:250)' in query:
                result['order']['lineItems']['nodes'].pop()
            return result
        with patch.object(refund.shopify, 'graphql', side_effect=changed_detail):
            with self.assertRaisesRegex(RuntimeError, 'Promotional item allocation coverage incomplete'):
                refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_paid_or_unverified_extra_still_blocks_refund(self):
        self.snapshot['lineItems']['nodes'].append(
            {'id': 'gift', 'title': 'Promotional gift', 'quantity': 1, 'refundableQuantity': 1})
        self.extra_prices['gift'] = '5'
        with self.assertRaisesRegex(RuntimeError, 'Paid non-SampleProduct'): self.plan()
        self.extra_prices['gift'] = '0'
        self.calculation['suggestion']['amountSet']['presentmentMoney']['amount'] = '54'
        with self.assertRaisesRegex(RuntimeError, 'full product payment'): self.plan()
        self.assertEqual(self.payments, 0)


class DelayGoodwillTests(unittest.TestCase):
    file_case = RefundTests.file_case
    plan = RefundTests.plan

    def setUp(self):
        RefundTests.setUp(self)
        self.anger_quote = "I'm very angry that my order is still delayed."
        self.parent = customer_message('in1', 1000, 'person@example.invalid',
                                       self.anger_quote + '\nRegards, Alex')
        self.messages = [self.parent]
        self.snapshot['updatedAt'] = 'v1'
        self.snapshot['totalOutstandingSet'] = {'presentmentMoney': {'amount': '0', 'currencyCode': 'AUD'}}
        self.payload = {'mode': 'delay_goodwill', 'thread_id': 'thread1', 'message_id': 'in1',
            'order_number': 'ORD1', 'customer_context_fingerprint': 'current',
            'delay_complaint_reviewed': True, 'tracking_facts_verified': True, 'no_exceptions': True,
            'angry_delay_complaint_verified': True,
            'angry_delay_evidence': {'message_id': 'in1', 'authored_quote': self.anger_quote,
                                     'review_reason': 'Customer explicitly expresses anger about the delivery delay'},
            'eligibility_evidence': 'Latest customer is very angry about the verified delivery delay',
            'tracking_body': 'Sorry there was a small delay getting your order out of the warehouse. '
                'Order ORD1 is awaiting a tracking update. No confirmed delivery estimate is available.'}
        # Keep inherited return regression tests on their original payload.
        self.return_payload = {'thread_id': 'thread1', 'message_id': 'in1', 'receipt_message_id': 'in1',
            'order_number': 'ORD1', 'customer_context_fingerprint': 'current', 'bundle_pairs': 2,
            'eligibility_evidence': 'Reviewed timely agreed return', 'eligibility_verified': True,
            'refund_remedy_verified': True, 'receipt_reviewed': True, 'full_bundle_return': True, 'no_exceptions': True}
        self.shipping_tax = '0.00'
        self.suggestion_override = None

    def graphql(self, query, variables, mutation=False):
        if not mutation and 'suggestedRefund(' in query:
            money = lambda value: {'presentmentMoney': {'amount': value, 'currencyCode': 'AUD'}}
            capacity = (self.snapshot['totalReceivedSet']['presentmentMoney']['amount'] if variables['full']
                        else str(refund.Decimal('9.85') + refund.Decimal(self.shipping_tax)))
            suggestion = {'amountSet': money(capacity), 'maximumRefundableSet': money('68.85'),
                'shipping': {'amountSet': money('0' if variables['full'] else '9.85'), 'taxSet': money(self.shipping_tax)},
                'suggestedTransactions': [{'kind': 'SUGGESTED_REFUND', 'gateway': 'gateway',
                    'amountSet': money(capacity), 'parentTransaction': {'id': 'sale1', 'kind': 'SALE', 'status': 'SUCCESS'}}]}
            return {'order': {'updatedAt': self.snapshot['updatedAt'],
                'suggestedRefund': self.suggestion_override or suggestion}}
        result = RefundTests.graphql(self, query, variables, mutation)
        if mutation and self.refunds and self.input['shipping'].get('fullRefund'):
            self.refunds[0]['refundShippingLines']['nodes'][0]['taxAmountSet']['presentmentMoney']['amount'] = self.shipping_tax
        return result

    def test_paid_shipping_refund_without_return_receipt(self):
        with patch.object(refund.support, 'attachment_metadata', return_value=[]):
            key = self.plan()
            result = refund.execute(self.gmail, key)
        self.assertEqual(self.input['transactions'][0]['amount'], '9.85')
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertEqual(self.input['shipping'], {'fullRefund': True})
        self.assertFalse(self.input['notify'])
        self.assertEqual(self.files, 0)
        self.assertEqual(result['filing'], 'not_filed_delivery_review_required')
        self.assertIn('refund of your shipping fee', refund.read()['actions'][key]['confirmation_body'])

    def age_shipping(self, age=18):
        # Tuesday 20 October at noon AWST, exactly 12 business days after
        # Friday 2 October at noon. Weekends never advance the threshold.
        self.now = refund.datetime(2026, 10, 20, 4, tzinfo=refund.timezone.utc)
        clock = patch.object(refund, 'datetime', wraps=refund.datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = self.now
        self.parent = customer_message('in1', 1000, 'person@example.invalid',
            'Could I have the tracking number please?')
        self.messages = [self.parent]
        self.order.update(createdAt=(self.now - refund.timedelta(days=age)).isoformat(),
            lineItems={'nodes': [{'id': 'line1', 'requiresShipping': True, 'currentQuantity': 1}],
                       'pageInfo': {'hasNextPage': False}},
            fulfillments=[{'status': 'SUCCESS', 'displayStatus': 'IN_TRANSIT',
                'fulfillmentLineItems': {'nodes': [{'lineItem': {'id': 'line1'}}],
                                        'pageInfo': {'hasNextPage': False}}}])
        self.payload.pop('angry_delay_complaint_verified')
        self.payload.pop('angry_delay_evidence')
        self.payload.update(delay_12_business_day_shipping_verified=True,
            undelivered_tracking_evidence={'message_id': 'in1', 'checked_at': self.now.isoformat(),
                'status': 'in_transit', 'source': 'Reviewed current exact merchant tracking page'},
            eligibility_evidence='Paid shipping and 12 completed business days since verified purchase; not delivered')

    def test_polite_exactly_12_business_day_shipping_refund_once_without_product_lines(self):
        self.age_shipping()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends, self.files), (1, 1, 0))
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertEqual(self.input['shipping'], {'fullRefund': True})
        self.assertEqual(self.input['transactions'][0]['amount'], '9.85')
        self.assertTrue(refund.read()['actions'][key]['delay_12_business_day_shipping_verified'])

    def test_polite_one_second_under_12_business_days_rejected(self):
        self.age_shipping(18 - 1 / 86400)
        with self.assertRaisesRegex(ValueError, 'at least 12 business days'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_old_13_calendar_day_flag_cannot_bypass_new_business_day_threshold(self):
        self.age_shipping(13)
        self.payload.pop('delay_12_business_day_shipping_verified')
        self.payload['delay_13_day_shipping_verified'] = True
        with self.assertRaisesRegex(ValueError, 'at least 12 business days'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_legacy_attempted_pending_payment_reconciles_without_requalifying_or_resending(self):
        self.age_shipping()
        self.payload['delay_13_day_shipping_verified'] = self.payload.pop('delay_12_business_day_shipping_verified')
        key = self.plan()
        self.payment_status = 'PENDING'
        refund.execute(self.gmail, key)
        self.order['createdAt'] = self.now.isoformat()
        self.order['fulfillments'][0]['displayStatus'] = 'DELIVERED'
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_legacy_unattempted_plan_rechecks_current_business_day_threshold(self):
        self.age_shipping()
        self.payload['delay_13_day_shipping_verified'] = self.payload.pop('delay_12_business_day_shipping_verified')
        key = self.plan()
        self.order['createdAt'] = (self.now - refund.timedelta(days=13)).isoformat()
        with self.assertRaisesRegex(ValueError, 'at least 12 business days'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_age_rule_does_not_convert_free_shipping_to_15_percent(self):
        self.age_shipping(20)
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        with self.assertRaisesRegex(ValueError, 'paid shipping only'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_age_rule_rechecks_delivered_shipment_before_payment(self):
        self.age_shipping()
        key = self.plan()
        self.order['fulfillments'][0]['displayStatus'] = 'DELIVERED'
        with self.assertRaisesRegex(ValueError, 'Delivered physical'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_age_rule_rejects_unknown_delivery_or_incomplete_physical_evidence(self):
        self.age_shipping()
        self.payload['undelivered_tracking_evidence']['status'] = 'unknown'
        with self.assertRaisesRegex(ValueError, 'undelivered tracking evidence'): self.plan()
        self.payload['undelivered_tracking_evidence']['status'] = 'in_transit'
        self.order['lineItems']['pageInfo']['hasNextPage'] = True
        with self.assertRaisesRegex(ValueError, 'Complete physical order'): self.plan()

    def test_age_rule_rechecks_tracking_freshness_before_payment(self):
        self.age_shipping()
        key = self.plan()
        self.clock.now.return_value = self.now + refund.timedelta(minutes=16)
        with self.assertRaisesRegex(ValueError, 'Refresh undelivered'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_age_pending_confirmation_does_not_requalify_after_delivery(self):
        self.age_shipping()
        key = self.plan()
        self.payment_status = 'PENDING'
        refund.execute(self.gmail, key)
        self.order['fulfillments'][0]['displayStatus'] = 'DELIVERED'
        self.clock.now.return_value = self.now + refund.timedelta(days=1)
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['emails_sent'], 0)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertIn('initiated a refund of your shipping fee', refund.read()['actions'][key]['confirmation_body'])

    def test_age_stale_unattempted_plan_can_refresh_without_replacing_payment_intent(self):
        self.age_shipping()
        key = self.plan()
        idempotency_key = refund.read()['actions'][key]['idempotency_key']
        self.clock.now.return_value = self.now + refund.timedelta(minutes=16)
        self.payload['undelivered_tracking_evidence']['checked_at'] = self.clock.now.return_value.isoformat()
        self.assertEqual(self.plan(), key)
        self.assertEqual(refund.read()['actions'][key]['idempotency_key'], idempotency_key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_age_refresh_cannot_replace_changed_request_or_frozen_copy(self):
        self.age_shipping()
        self.plan()
        self.payload['tracking_body'] += ' Changed unreviewed copy.'
        with self.assertRaisesRegex(RuntimeError, 'request/copy changed'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def shipping_identity(self):
        self.parent = customer_message('in1', 1791610784000,
            'Alex Smith <alex.smiht@example.invalid>', 'I paid on sept. 30th but cannot find my order number. ' + self.anger_quote)
        self.messages = [self.parent]
        self.order.update(email='alex.smith@example.invalid', createdAt='2026-09-30T02:00:00Z',
            customer={'firstName': 'Alex', 'lastName': 'Smith', 'email': 'alex.smith@example.invalid'})
        self.payload['shipping_identity_evidence'] = {
            'name': 'Alex Smith', 'purchase_date': '2026-09-30', 'purchase_date_text': 'sept. 30th'}
        candidate = {'order_id': self.order['id'], 'order_email': self.order['email'],
            'created_at': self.order['createdAt'], 'customer': self.order['customer']}
        self.lookup = {'status': 'ok', 'search_complete': True, 'orders': [candidate]}
        def lookup(*args, **kwargs):
            self.assertIn('--name', args[0])
            self.assertIn('--email', args[0])
            return type('Result', (), {'stdout': json.dumps(self.lookup)})()
        p = patch.object(refund.subprocess, 'run', side_effect=lookup)
        p.start(); self.addCleanup(p.stop)

    def test_name_email_typo_date_shipping_refund_without_order_reference(self):
        self.shipping_identity()
        key = self.plan()
        self.assertEqual(refund.read()['actions'][key]['shipping_identity_evidence'],
                         self.payload['shipping_identity_evidence'])
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual(self.input['shipping'], {'fullRefund': True})
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_shipping_identity_uses_submitted_contact_form_not_shopify_sender(self):
        self.shipping_identity()
        self.parent = customer_message('in1', 1791610784000, 'mailer@shopify.com',
            refund.support.SHOPIFY_CONTACT_FORM_MARKER + '\nCountry Code: US\nName: Alex Smith\n'
            'Email: alex.smiht@example.invalid\nComment: I bought on sept30th. Where is my order? ' + self.anger_quote, automated=True)
        self.messages = [self.parent]
        self.payload['shipping_identity_evidence']['purchase_date_text'] = 'sept30th'
        refund.execute(self.gmail, self.plan())
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_stated_date_is_anchored_to_email_and_awst_order_day(self):
        self.shipping_identity()
        self.parent['internalDate'] = '1791610784000'
        self.assertEqual(str(refund.stated_purchase_date('September 30th', self.parent)), '2026-09-30')
        self.assertIsNone(refund.stated_purchase_date('sept. 3oth', self.parent))
        self.assertIsNone(refund.stated_purchase_date('09/10', self.parent))
        self.order['createdAt'] = '2026-09-29T18:00:00Z'
        self.lookup['orders'][0]['created_at'] = self.order['createdAt']
        refund.execute(self.gmail, self.plan())
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_minor_email_typos_are_bounded(self):
        for actual in ('alex.smith@example.invalid', 'alex.smiht@example.invalid',
                       'alex.smit@example.invalid', 'alex.smithh@example.invalid', 'alex.smith@example.invalif'):
            with self.subTest(actual=actual):
                self.assertTrue(refund.email_minor_typo_matches(actual, 'alex.smith@example.invalid'))
        for actual in ('alex.jones@example.invalid', 'alex.smith@other.invalid',
                       'alex.smih@example.invalif', '', 'not-an-email'):
            with self.subTest(actual=actual):
                self.assertFalse(refund.email_minor_typo_matches(actual, 'alex.smith@example.invalid'))

    def test_shipping_identity_requires_all_customer_and_order_evidence(self):
        self.shipping_identity()
        baseline = copy.deepcopy((self.order, self.payload, self.parent, self.lookup))
        for problem in ('name', 'email', 'date', 'fabricated_name', 'fabricated_date',
                        'date_prefix', 'ambiguous', 'incomplete', 'wrong_id'):
            with self.subTest(problem=problem):
                self.order, self.payload, self.parent, self.lookup = copy.deepcopy(baseline)
                self.messages = [self.parent]
                evidence = self.payload['shipping_identity_evidence']
                if problem == 'name': self.order['customer']['lastName'] = 'Jones'
                elif problem == 'email':
                    self.order['email'] = self.order['customer']['email'] = 'someone.else@example.invalid'
                elif problem == 'date': self.order['createdAt'] = '2026-09-29T02:00:00Z'
                elif problem == 'fabricated_name': evidence['name'] = 'Alex Jones'
                elif problem == 'fabricated_date': evidence['purchase_date_text'] = 'September 30, 2026'
                elif problem == 'date_prefix':
                    evidence.update(purchase_date_text='sept. 3', purchase_date='2026-09-03')
                elif problem == 'ambiguous':
                    other = copy.deepcopy(self.lookup['orders'][0]); other['order_id'] = 'gid://shopify/Order/2'
                    self.lookup['orders'].append(other)
                elif problem == 'incomplete': self.lookup['search_complete'] = False
                elif problem == 'wrong_id': self.lookup['orders'][0]['order_id'] = 'gid://shopify/Order/2'
                with self.assertRaises(RuntimeError): self.plan()
                self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_shipping_identity_rechecked_before_payment(self):
        self.shipping_identity()
        key = self.plan()
        self.order['customer']['lastName'] = 'Jones'
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_shipping_identity_does_not_expand_product_or_free_shipping_refunds(self):
        self.shipping_identity()
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        with self.assertRaisesRegex(RuntimeError, 'shipping-only'):
            self.plan()
        self.payload = {**self.return_payload, 'shipping_identity_evidence': self.payload['shipping_identity_evidence']}
        with self.assertRaisesRegex(RuntimeError, 'identity'):
            self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_free_shipping_fifteen_percent_rounded_and_not_returned(self):
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        self.snapshot['totalReceivedSet']['presentmentMoney']['amount'] = '59.99'
        key = self.plan()
        refund.execute(self.gmail, key)
        self.assertEqual(self.input['transactions'][0]['amount'], '9.00')
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertEqual(self.input['shipping']['amount'], '0.00')
        self.assertIn('15% refund of your order total', refund.read()['actions'][key]['confirmation_body'])
        self.assertEqual(self.files, 0)

    def test_owner_copy_uses_verified_amount_and_pending_language(self):
        self.payload.update(owner_authority='Explicit owner shipping-refund instruction',
            owner_confirmation_template=_public_support.expand('Hi Alex,\n\nOrder ORD1 tracking is pending.\n\n{refund_sentence}\n\nRegards,\n__SIGNATURE_NAME__'))
        self.payment_status = 'PENDING'
        key = self.plan()
        refund.execute(self.gmail, key)
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn('initiated a refund of the $9.85 shipping fee', body)
        self.assertNotIn('I have refunded', body)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_owner_copy_cannot_claim_payment_or_free_shipping_refund(self):
        self.payload.update(owner_authority='Explicit owner instruction',
            owner_confirmation_template='ORD1: I have refunded $5. {refund_sentence}')
        with self.assertRaises(ValueError): self.plan()
        self.payload['owner_confirmation_template'] = 'ORD1: {refund_sentence}'
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        with self.assertRaises(ValueError): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_shipping_tax_is_included_and_read_back(self):
        self.shipping_tax = '0.99'
        key = self.plan()
        refund.execute(self.gmail, key)
        self.assertEqual(self.input['transactions'][0]['amount'], '10.84')
        self.refunds[0]['refundShippingLines']['nodes'][0]['taxAmountSet']['presentmentMoney']['amount'] = '0'
        with self.assertRaisesRegex(RuntimeError, 'shipping allocation'): refund.execute(self.gmail, key)

    def test_goodwill_duplicate_new_thread_never_pays_again(self):
        key = self.plan()
        refund.execute(self.gmail, key)
        self.payload['thread_id'] = 'newthread'
        self.assertEqual(self.plan(), key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_tracking_insert_cannot_leak_a_carrier_or_double_the_greeting(self):
        self.payload['tracking_body'] = "Hello,\n\nOrder ORD1 was handed to Yanwen."
        with self.assertRaisesRegex(ValueError, 'the courier'):
            self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))
        self.payload['tracking_body'] = "Hello,\n\nYanwen's latest scan shows order ORD1 is in transit."
        key = self.plan()
        refund.execute(self.gmail, key)
        text = refund.read()['actions'][key]['confirmation_body']
        self.assertTrue(text.startswith("Hi Alex,\n\nThe courier's latest scan"))
        self.assertNotIn("Hello,", text)
        self.assertIn('refund of your shipping fee', text)

    def test_goodwill_lost_payment_and_confirmation_reconcile_once(self):
        key = self.plan()
        self.lose_payment = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        self.gmail.lose_response = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_confirmation_lock_failure_recovers_first_send_without_second_payment(self):
        key = self.plan()
        with runtime.file_lock(runtime.MAIL_LEDGER):
            with self.assertRaisesRegex(RuntimeError, 'Another worker'):
                refund.execute(self.gmail, key)
        frozen = refund.read()['actions'][key]['confirmation_body']
        self.assertFalse(runtime.MAIL_LEDGER.exists())
        self.assertEqual((self.payments, self.gmail.sends), (1, 0))
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual(refund.read()['actions'][key]['confirmation_body'], frozen)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_existing_unknown_send_intent_still_never_resends(self):
        key = self.plan()
        self.gmail.lose_response = True
        with self.assertRaises(TimeoutError):
            refund.execute(self.gmail, key)
        self.gmail.sent.clear()
        self.gmail.lose_response = False
        with self.assertRaisesRegex(RuntimeError, 'Prior send outcome is unknown'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_pre_send_guard_failure_rechecks_before_first_send(self):
        key = self.plan()
        original = refund.context
        checks = 0
        def changed_before_send(*args):
            nonlocal checks
            checks += 1
            if checks == 3:
                raise RuntimeError('Customer conversation changed')
            return original(*args)
        with patch.object(refund, 'context', side_effect=changed_before_send):
            with self.assertRaisesRegex(RuntimeError, 'conversation changed'):
                refund.execute(self.gmail, key)
        self.assertFalse(runtime.MAIL_LEDGER.exists())
        self.assertEqual((self.payments, self.gmail.sends), (1, 0))
        self.fingerprint = 'new'
        with self.assertRaisesRegex(RuntimeError, 'conversation changed'):
            refund.execute(self.gmail, key)
        self.fingerprint = 'current'
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_goodwill_scope_and_existing_return_plan_guards(self):
        self.payload['delay_complaint_reviewed'] = False
        with self.assertRaises(ValueError): self.plan()
        self.payload['delay_complaint_reviewed'] = True
        refund.plan(self.gmail, self.return_payload)
        with self.assertRaisesRegex(RuntimeError, 'Another refund plan'): self.plan()
        self.assertEqual(self.payments, 0)

    def test_polite_cohort_enquiry_cannot_plan_goodwill(self):
        self.parent = customer_message('in1', 1000, 'person@example.invalid',
            'Hope you are all doing well. Just following up on our order and wondering '
            'if you could please provide an update on the expected delivery date. Thanks in advance.')
        self.messages = [self.parent]
        self.payload.update(eligibility_evidence='8 October cohort applies without anger',
                            owner_authority='8 October cohort authority')
        with self.assertRaisesRegex(ValueError, 'unquoted customer request'):
            self.plan()
        self.payload['angry_delay_complaint_verified'] = False
        with self.assertRaisesRegex(ValueError, 'polite enquiries'):
            self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_old_planned_cohort_refund_requires_fresh_anger_review_before_payment(self):
        key = self.plan()
        state = refund.read()
        state['actions'][key].pop('angry_delay_complaint_verified')
        state['actions'][key].pop('angry_delay_evidence')
        runtime.atomic_json(refund.STATE, state)
        with self.assertRaisesRegex(ValueError, 'polite enquiries'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_already_attempted_legacy_refund_reconciles_without_new_payment_or_email(self):
        key = self.plan()
        refund.execute(self.gmail, key)
        state = refund.read()
        state['actions'][key].pop('angry_delay_complaint_verified')
        state['actions'][key].pop('angry_delay_evidence')
        runtime.atomic_json(refund.STATE, state)
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['emails_sent'], 0)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_goodwill_failed_payment_never_confirms_or_repeats(self):
        key = self.plan()
        self.payment_status = 'FAILURE'
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 0))

    def test_goodwill_pending_settlement_without_repeat(self):
        key = self.plan()
        self.payment_status = 'PENDING'
        refund.execute(self.gmail, key)
        self.assertIn('initiated a refund of your shipping fee', refund.read()['actions'][key]['confirmation_body'])
        self.refunds[0]['transactions']['nodes'][0]['status'] = 'SUCCESS'
        self.refunds[0]['totalRefundedSet']['presentmentMoney']['amount'] = '9.85'
        refund.execute(self.gmail, key)
        self.assertEqual(refund.pending()['pending_refunds'], [])
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_split_original_payments_allocate_exactly_and_enforce_capacity(self):
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        self.snapshot['totalReceivedSet']['presentmentMoney']['amount'] = '59.99'
        money = lambda value: {'presentmentMoney': {'amount': value, 'currencyCode': 'AUD'}}
        self.suggestion_override = {'amountSet': money('59.99'), 'maximumRefundableSet': money('59.99'),
            'shipping': {'amountSet': money('0'), 'taxSet': money('0')},
            'suggestedTransactions': [{'kind': 'SUGGESTED_REFUND', 'gateway': 'gateway',
                'amountSet': money(value), 'parentTransaction': {'id': parent, 'kind': 'CAPTURE', 'status': 'SUCCESS'}}
                for value, parent in [('5.00', 'sale1'), ('54.99', 'sale2')]]}
        self.suggestion_override['maximumRefundableSet'] = money('8.99')
        with self.assertRaisesRegex(RuntimeError, 'exceeds available'): self.plan()
        self.suggestion_override['maximumRefundableSet'] = money('59.99')
        key = self.plan()
        refund.execute(self.gmail, key)
        self.assertEqual([t['amount'] for t in self.input['transactions']], ['5.00', '4.00'])
        self.assertEqual([t['parentId'] for t in self.input['transactions']], ['sale1', 'sale2'])

    def test_unverified_original_payment_blocks_goodwill(self):
        money = lambda value: {'presentmentMoney': {'amount': value, 'currencyCode': 'AUD'}}
        self.suggestion_override = {'amountSet': money('9.85'), 'maximumRefundableSet': money('68.85'),
            'shipping': {'amountSet': money('9.85'), 'taxSet': money('0')},
            'suggestedTransactions': [{'kind': 'SUGGESTED_REFUND', 'gateway': 'gateway',
                'amountSet': money('9.85'), 'parentTransaction': {'id': 'sale1', 'kind': 'SALE', 'status': 'PENDING'}}]}
        with self.assertRaisesRegex(RuntimeError, 'allocation unverified'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))


class ApprovedPartialReturnTests(unittest.TestCase):
    """Pinned financial exception with the real lifecycle, never live payments."""
    graphql = RefundTests.graphql
    file_case = RefundTests.file_case
    plan = RefundTests.plan

    def setUp(self):
        RefundTests.setUp(self)
        self.order['shippingAddress'] = {'countryCode': 'AU'}
        for line in self.snapshot['lineItems']['nodes']:
            line['quantity'] = line['refundableQuantity'] = 2
        self.snapshot['totalReceivedSet']['presentmentMoney']['amount'] = '118'
        self.snapshot['totalShippingPriceSet']['presentmentMoney']['amount'] = '0'
        for line in self.calculation['line_items']:
            line['quantity'] = 2
        self.calculation['suggestion']['amountSet']['presentmentMoney']['amount'] = '118'
        tx = self.calculation['suggestion']['suggestedTransactions'][0]
        tx['amountSet']['presentmentMoney']['amount'] = '118'
        tx['parentTransaction'].update(status='SUCCESS', kind='SALE')
        self.approval = {'authority': 'Owner message 123', 'order_id': self.order['id'],
            'currency': 'AUD', 'amount': '59.00', 'original_product_payment': '118.00',
            'bundle_pairs': 4, 'trigger': 'postage_receipt_image_or_pdf',
            'returned_lines': [{'line_item_id': 'line1', 'quantity': 2}],
            'retained_lines': [{'line_item_id': 'line2', 'quantity': 2}]}
        self.config.write_text(json.dumps({'enabled': True, 'approved_partial_returns': {'ORD1': self.approval}}))
        self.payload['mode'] = 'approved_partial_return'
        self.payload.pop('full_bundle_return')
        self.payload.pop('bundle_pairs')

    def test_approved_adjustment_does_not_refund_retained_lines_or_shipping(self):
        self.payload['amount'] = '118'  # Caller cannot select the amount.
        key = self.plan()
        record = refund.read()['actions'][key]
        self.assertEqual(record['preview']['returned_lines'], self.approval['returned_lines'])
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['payment_status'], 'SUCCESS')
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertEqual(self.input['shipping'], {'fullRefund': False, 'amount': '0.00'})
        self.assertEqual(self.input['transactions'][0]['amount'], '59.00')
        self.assertFalse(self.input['notify'])
        self.assertEqual(self.plan(), key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_standing_half_return_needs_no_order_pin_and_is_duplicate_safe(self):
        self.config.write_text(json.dumps({'enabled': True, 'half_return_authority': 'Owner standing half-return rule'}))
        agreement = customer_message('agreement', 500, _public_support.expand('__SUPPORT_EMAIL__'),
            'Return two pairs for a refund of half the insole purchase price.')
        agreement['payload']['headers'].append({'name': 'To', 'value': 'person@example.invalid'})
        self.messages = [agreement, self.parent]
        self.payload['half_return_review'] = {'reviewed': True, 'bundle_pairs': 4,
            'returned_pairs': 2, 'retained_pairs': 2, 'agreement_message_id': 'agreement',
            'agreement_quote': 'refund of half the insole purchase price'}
        with patch.object(refund.support, 'extract_body', return_value='Unrelated reply'):
            with self.assertRaisesRegex(RuntimeError, 'half-return agreement'):
                self.plan()
        self.assertEqual(self.payments, 0)
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual(self.input['transactions'][0]['amount'], '59.00')
        self.assertEqual(self.input['refundLineItems'], [])

    def test_standing_half_return_rejects_wrong_quantities(self):
        self.config.write_text(json.dumps({'enabled': True, 'half_return_authority': 'Owner rule'}))
        self.payload['half_return_review'] = {'reviewed': True, 'bundle_pairs': 4,
            'returned_pairs': 3, 'retained_pairs': 1}
        with self.assertRaisesRegex(RuntimeError, 'quantities'):
            refund.approved_partial_return(self.payload)
        self.assertEqual(self.payments, 0)

    def test_receipt_is_required_before_planning(self):
        with patch.object(refund.support, 'attachment_metadata', return_value=[]):
            with self.assertRaisesRegex(RuntimeError, 'return-postage evidence required'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_receipt_only_reply_keeps_exact_original_reference_in_approved_thread(self):
        self.parent = customer_message('in1', 1000, 'alternate@example.invalid', 'Receipt attached. Regards, Alex')
        original = customer_message('initial', 500, 'alternate@example.invalid', 'Return two pairs from #ORD1. Regards, Alex')
        self.messages = [original, self.parent]
        self.approval['return_instructions_thread_id'] = 'thread1'
        self.config.write_text(json.dumps({'enabled': True, 'approved_partial_returns': {'ORD1': self.approval}}))
        key = self.plan()
        refund.execute(self.gmail, key)
        self.assertEqual(self.payments, 1)

    def test_different_sender_cannot_inherit_reference_only_approval(self):
        self.parent = customer_message('in1', 1000, 'alternate@example.invalid', 'Receipt attached. Regards, Alex')
        self.messages = [customer_message('initial', 500, 'someone@example.invalid', 'Return #ORD1.'), self.parent]
        self.approval['return_instructions_thread_id'] = 'thread1'
        self.config.write_text(json.dumps({'enabled': True, 'approved_partial_returns': {'ORD1': self.approval}}))
        with self.assertRaisesRegex(RuntimeError, 'identity'): self.plan()
        self.assertEqual(self.payments, 0)

    def test_unapproved_order_or_changed_scope_blocks(self):
        baseline = copy.deepcopy(self.approval)
        for field, value in [('order_id', 'different'), ('currency', 'USD'),
                             ('original_product_payment', '100'), ('returned_lines', []),
                             ('returned_lines', [{'line_item_id': 'line2', 'quantity': 2}])]:
            with self.subTest(field=field, value=value):
                approval = {**baseline, field: value}
                self.config.write_text(json.dumps({'enabled': True, 'approved_partial_returns': {'ORD1': approval}}))
                with self.assertRaises(RuntimeError): self.plan()
        self.config.write_text('{"enabled":true}')
        with self.assertRaisesRegex(RuntimeError, 'pinned owner approval'): self.plan()
        self.assertEqual(self.payments, 0)

    def test_changed_approval_before_execution_never_pays(self):
        key = self.plan()
        self.approval['amount'] = '60'
        self.config.write_text(json.dumps({'enabled': True, 'approved_partial_returns': {'ORD1': self.approval}}))
        with self.assertRaisesRegex(RuntimeError, 'changed'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_lost_payment_response_reconciles_without_repeat(self):
        key = self.plan()
        self.lose_payment = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))

    def test_pending_payment_uses_initiated_not_settled(self):
        self.payment_status = 'PENDING'
        key = self.plan()
        result = refund.execute(self.gmail, key)
        self.assertEqual(result['payment_status'], 'PENDING')
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn("I've initiated", body)
        self.assertNotIn('59', body)


class OwnerAdjustmentTests(unittest.TestCase):
    plan = RefundTests.plan
    file_case = RefundTests.file_case

    def setUp(self):
        DelayGoodwillTests.setUp(self)
        self.payload['mode'] = 'owner_approved_adjustment'
        self.payload.pop('angry_delay_complaint_verified')
        self.payload.pop('angry_delay_evidence')
        self.approval = {'authority': 'Owner explicitly approved this exact 50% payment',
            'percentage': '0.50', 'order_id': self.order['id'], 'currency': 'AUD',
            'original_paid': '68.85', 'thread_id': 'thread1', 'message_id': 'in1',
            'customer_context_fingerprint': 'current', 'prior_refunds': []}
        self.save_approval()

    def save_approval(self):
        self.config.write_text(json.dumps({'enabled': True, 'approved_adjustments': {'ORD1': self.approval}}))

    def graphql(self, query, variables, mutation=False):
        return DelayGoodwillTests.graphql(self, query, variables, mutation)

    def test_explicit_half_payment_no_return_or_shipping_lines_and_no_repeat(self):
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends, self.files), (1, 1, 0))
        self.assertEqual(self.input['transactions'][0]['amount'], '34.43')
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertEqual(self.input['shipping'], {'fullRefund': False, 'amount': '0.00'})
        self.assertIn('50% refund', refund.read()['actions'][key]['confirmation_body'])

    def test_unapproved_or_changed_context_never_pays(self):
        self.approval['message_id'] = 'different'
        self.save_approval()
        with self.assertRaisesRegex(RuntimeError, 'owner approval'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_injury_full_payment_no_return_and_no_repeat(self):
        self.approval.update(percentage='1.00', remedy='injury_no_return')
        self.payload.update(eligibility_verified=True, refund_remedy_verified=True)
        self.payload.pop('delay_complaint_reviewed', None)
        self.payload.pop('tracking_facts_verified', None)
        self.save_approval()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual(self.input['transactions'][0]['amount'], '68.85')
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn('full refund of your order', body)
        self.assertIn('do not need to return any', body)
        self.assertNotIn('apology for the delay', body)

    def test_full_percentage_without_injury_remedy_never_pays(self):
        self.approval.update(percentage='1.00')
        self.save_approval()
        with self.assertRaisesRegex(RuntimeError, 'owner approval'):
            self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def injury_with_prior(self, amount='9.85'):
        self.approval.update(percentage='1.00', remedy='injury_no_return',
            prior_refunds=[{'id':'prior', 'amount':amount, 'currency':'AUD'}])
        self.save_approval()
        self.snapshot['refunds'] = [{'id':'prior'}]
        self.snapshot['totalRefundedSet']['presentmentMoney']['amount'] = amount
        conn = lambda nodes: {'nodes':nodes, 'pageInfo':{'hasNextPage':False}}
        self.refunds = [{'id':'prior', 'totalRefundedSet':{'presentmentMoney':{'amount':amount,'currencyCode':'AUD'}},
            'refundLineItems':conn([]), 'transactions':conn([{'status':'SUCCESS','kind':'REFUND',
                'amountSet':{'presentmentMoney':{'amount':amount,'currencyCode':'AUD'}}}])}]

    def test_injury_refunds_only_remaining_payment_after_reconciled_prior(self):
        self.injury_with_prior()
        _, result = refund.delay_goodwill(self.payload)
        self.assertEqual(result['suggestion']['amountSet']['presentmentMoney']['amount'], '59.00')
        self.assertEqual(result['suggestion']['suggestedTransactions'][0]['amountSet']['presentmentMoney']['amount'], '59.00')

    def test_injury_settled_product_refund_can_be_reconciled(self):
        self.injury_with_prior()
        self.refunds[0]['refundLineItems']['nodes'] = [{'quantity':1}]
        self.assertEqual(refund.delay_goodwill(self.payload)[1]['suggestion']['amountSet']['presentmentMoney']['amount'], '59.00')

    def test_injury_pending_or_changed_prior_refund_never_pays(self):
        self.injury_with_prior()
        self.refunds[0]['transactions']['nodes'][0]['status'] = 'PENDING'
        with self.assertRaises(RuntimeError): refund.delay_goodwill(self.payload)
        self.refunds[0]['transactions']['nodes'][0]['status'] = 'SUCCESS'
        self.approval['prior_refunds'][0]['amount']='1.00'
        self.save_approval()
        with self.assertRaises(RuntimeError): refund.delay_goodwill(self.payload)
        self.assertEqual(self.payments,0)

    def test_injury_fully_refunded_order_never_pays_again(self):
        self.injury_with_prior('68.85')
        with self.assertRaises(RuntimeError): refund.delay_goodwill(self.payload)
        self.assertEqual(self.payments,0)

    def injury_with_zero_adjustment(self):
        RefundTests.old_size_adjustment(self)
        self.approval.update(percentage='1.00', remedy='injury_no_return',
            prior_refunds=[{'id': 'old-adjustment', 'amount': '0', 'currency': 'AUD'}])
        self.payload.update(eligibility_verified=True, refund_remedy_verified=True)
        self.save_approval()

    def test_injury_zero_adjustment_refunds_full_payment_once_with_truthful_copy(self):
        self.injury_with_zero_adjustment()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual(self.input['transactions'][0]['amount'], '68.85')
        self.assertEqual(self.input['refundLineItems'], [])
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn('full refund of your order', body)
        self.assertIn('do not need to return any', body)
        self.assertNotIn('earlier refund', body)

    def test_injury_zero_adjustment_requires_complete_unpaid_obsolete_lines(self):
        self.injury_with_zero_adjustment()
        baseline = copy.deepcopy((self.snapshot, self.refunds))
        for problem in ('pending_transaction', 'zero_transaction', 'shipping', 'pagination',
                        'active_line', 'partial_reversal', 'shop_paid_refund',
                        'unknown_owner_payment', 'missing_record'):
            with self.subTest(problem=problem):
                self.snapshot, self.refunds = copy.deepcopy(baseline)
                old = self.refunds[0]
                if problem in {'pending_transaction', 'zero_transaction'}:
                    old['transactions']['nodes'] = [{'id': 'tx'}]
                elif problem == 'shipping': old['refundShippingLines']['nodes'] = [{'id': 'shipping'}]
                elif problem == 'pagination': old['transactions']['pageInfo']['hasNextPage'] = True
                elif problem == 'active_line': self.snapshot['lineItems']['nodes'][-1]['currentQuantity'] = 1
                elif problem == 'partial_reversal': old['refundLineItems']['nodes'][0]['quantity'] = 1
                elif problem == 'shop_paid_refund': old['totalRefundedSet']['shopMoney']['amount'] = '59'
                elif problem == 'unknown_owner_payment': old['note'] = _public_support.expand('__STORE_NAME__ owner-approved adjustment unresolved-key')
                elif problem == 'missing_record': self.refunds = []
                with self.assertRaises(RuntimeError): self.plan()
                self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_injury_zero_adjustment_rechecked_before_payment(self):
        self.injury_with_zero_adjustment()
        key = self.plan()
        self.refunds[0]['transactions']['nodes'] = [{'id': 'new-payment'}]
        with self.assertRaises(RuntimeError): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_injury_zero_adjustment_must_match_reviewed_history(self):
        self.injury_with_zero_adjustment()
        self.approval['prior_refunds'] = []
        self.save_approval()
        with self.assertRaises(RuntimeError): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_zero_adjustment_does_not_relax_other_owner_remedies(self):
        self.injury_with_zero_adjustment()
        self.approval.update(percentage='0.50')
        self.approval.pop('remedy')
        self.save_approval()
        with self.assertRaises(RuntimeError): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_owner_shipping_plus_quarter_single_payment_tax_and_no_repeat(self):
        self.approval.update(percentage='0.25', refund_shipping=True)
        self.shipping_tax = '0.50'
        self.save_approval()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends, self.files), (1, 1, 0))
        self.assertEqual(self.input['transactions'][0]['amount'], '27.56')
        self.assertEqual(self.input['shipping'], {'fullRefund': True})
        self.assertEqual(self.input['refundLineItems'], [])
        self.assertIn('shipping fee plus 25%', refund.read()['actions'][key]['confirmation_body'])

    def test_owner_combined_shipping_changed_approval_before_payment_blocks(self):
        self.approval.update(percentage='0.25', refund_shipping=True)
        self.save_approval()
        key = self.plan()
        self.approval.update(percentage='0.50', refund_shipping=False)
        self.save_approval()
        with self.assertRaisesRegex(RuntimeError, 'calculation changed'):
            refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_changed_percentage_after_plan_never_pays(self):
        key = self.plan()
        self.approval['percentage'] = '1.00'
        self.save_approval()
        with self.assertRaisesRegex(RuntimeError, 'owner approval'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_unreviewed_prior_refund_blocks_new_payment(self):
        self.snapshot['refunds'] = [{'id': 'unreviewed'}]
        self.snapshot['totalRefundedSet']['presentmentMoney']['amount'] = '1'
        with self.assertRaisesRegex(RuntimeError, 'previous refund allocation'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_owner_pending_uses_initiated_and_lost_payment_does_not_repeat(self):
        key = self.plan()
        self.payment_status = 'PENDING'
        self.lose_payment = True
        with self.assertRaises(TimeoutError): refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertIn('initiated a 50%', refund.read()['actions'][key]['confirmation_body'])

    def fixed_approval(self):
        self.approval.pop('percentage')
        self.approval.update(fixed_amount='8.00', target_net_paid='60.85',
            warehouse_request_id='bundle1', order_number='ORD1', warehouse_prompt='ORD1 4x US11')
        self.payload.update(eligibility_verified=True, refund_remedy_verified=True)
        self.save_approval()
        proof = {'pre': '[10:00, 27/10/2026] Us:', 'full': 'ORD1 4x US11',
                 'authored': 'ORD1 4x US11', 'outgoing': True, 'incoming': False,
                 'accepted': True, 'pending': False}
        import support_warehouse_inquiries as inquiries
        self.handoff = {'request_id': 'bundle1', 'gmail_thread_id': 'thread1', 'gmail_message_id': 'in1',
            'order_number': 'ORD1', 'group': inquiries.GROUP, 'whatsapp_prompt': proof['authored'],
            'outgoing_message': proof, 'whatsapp_message_fingerprint': inquiries.fingerprint(proof),
            'bundle_correction_authorised': True, 'bundle_route': 'direct',
            'physical_fulfilled_at': '2026-10-27T02:40:26Z',
            'handoff_checked_at': '2026-10-27T07:40:26Z'}
        p = patch.object(inquiries, 'read', lambda: {'requests': [self.handoff]})
        p.start(); self.addCleanup(p.stop)

    def test_fixed_bundle_payment_is_exact_no_return_and_no_delay_claim(self):
        self.fixed_approval()
        key = self.plan()
        refund.execute(self.gmail, key)
        refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (1, 1))
        self.assertEqual(self.input['transactions'][0]['amount'], '8.00')
        self.assertEqual(self.input['refundLineItems'], [])
        body = refund.read()['actions'][key]['confirmation_body']
        self.assertIn('A$8.00 refund', body)
        self.assertNotIn('apology for the delay', body)
        self.assertNotIn('50%', body)

    def test_fixed_bundle_waiting_question_blocks_payment_and_email(self):
        self.fixed_approval()
        self.handoff['bundle_route'] = 'question'
        with self.assertRaisesRegex(RuntimeError, 'not confirmed'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_bundle_24_and_48_hour_boundaries_no_weekend_override(self):
        from support_bundle_corrections import warehouse_route
        start = '2026-10-23T02:00:00Z'
        for end, expected in [('2026-10-24T01:59:59Z', 'direct'),
                              ('2026-10-24T02:00:00Z', 'question'),
                              ('2026-10-25T01:59:59Z', 'question'),
                              ('2026-10-25T02:00:00Z', 'outside_window')]:
            self.assertEqual(warehouse_route(start, refund.datetime.fromisoformat(end)), expected)

    def test_fixed_bundle_wrong_net_total_blocks_payment(self):
        self.fixed_approval()
        self.approval['target_net_paid'] = '60.84'
        self.save_approval()
        with self.assertRaisesRegex(RuntimeError, 'final net payment'): self.plan()
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))

    def test_fixed_bundle_handoff_changed_after_plan_blocks_payment(self):
        self.fixed_approval()
        key = self.plan()
        self.handoff['outgoing_message']['accepted'] = False
        with self.assertRaisesRegex(RuntimeError, 'not confirmed'): refund.execute(self.gmail, key)
        self.assertEqual((self.payments, self.gmail.sends), (0, 0))


if __name__ == '__main__': unittest.main()
