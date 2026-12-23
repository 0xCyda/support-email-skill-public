"""No-network verification of a proven cron-caused wrong-size replacement."""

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
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from datetime import datetime, timezone

from test_support_hardening import workflow, whatsapp, customer_message
import support_shop_correction as correction


class ShopCorrectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        patcher = patch.object(correction, 'JOURNALS', Path(self.temp.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.old = dict(id='old-line', variantTitle='M AU 4 / M US13', sku='intended-sku',
                        currentQuantity=1, unfulfilledQuantity=1,
                        variant={'id': 'cross-axis', 'product': {'id': correction.PRODUCT}})
        self.target = dict(id='small-variant', title='M AU 4 / M US5', sku='small-sku')
        self.saved = dict(id='new-line', variantTitle='M AU 4 / M US5', sku='small-sku',
                          currentQuantity=1, variant={'id': 'small-variant'})
        self.journal = dict(status='verified', order_id='gid://shopify/Order/12345',
                            before=dict(id='gid://shopify/Order/12345', name='#ORD12345',
                                        channelInformation={'channelDefinition': {'channelName': 'Shop'}},
                                        lineItems={'nodes': [self.old]}),
                            changes=[{'line': self.old, 'target': self.target}],
                            after=dict(id='gid://shopify/Order/12345', name='#ORD12345',
                                       lineItems={'nodes': [self.saved]}))
        self.order = dict(order_id='gid://shopify/Order/12345', order_number='#ORD12345',
                          line_items_complete=True, cancelled_at=None,
                          line_items=[dict(id='old-line', current_quantity=0, sku='intended-sku'),
                                      dict(id='new-line', current_quantity=1, unfulfilled_quantity=0,
                                           sku='small-sku', variant_title='M AU 4 / M US5')],
                          fulfillments=[dict(status='SUCCESS', line_allocations_complete=True,
                                             line_allocations=[dict(line_item_id='new-line', quantity=1)])])
        self.record = dict(order_number='ORD12345', mode='upsell', quantity=1,
                           system_error_source='shop_size_correction', shop_error_reviewed=True,
                           warehouse_size='US13', customer_size="men's US13",
                           customer_context_fingerprint='reviewed',
                           full_order_requirements=[dict(quantity=1, warehouse_size='US13')])
        self.body = 'They say US5. The order was made for US13. How can this be rectified?'
        product = {'variants': {'nodes': [dict(id='correct-variant', sku='intended-sku', title='M AU 12 / M US13')],
                                'pageInfo': {'hasNextPage': False}}}
        mocker = patch.object(correction, 'graphql', return_value={'product': product})
        self.graphql = mocker.start()
        self.addCleanup(mocker.stop)
        self.write_journal()

    def write_journal(self):
        # Synthetic fixture only; never the production journal.
        (Path(self.temp.name) / 'order-12345.json').write_text(json.dumps(self.journal))

    def validate(self):
        return correction.validate_replacement(self.order, self.record, self.body)

    def test_verified_error_resolves_us13_without_a_receipt_or_packing_question(self):
        evidence = self.validate()
        self.assertEqual(evidence['warehouse_size'], 'US13')
        self.assertEqual(evidence['wrong_line_id'], 'new-line')
        self.assertEqual(evidence['quantity'], 1)
        self.assertEqual(len(evidence['journal_sha256']), 64)

    def test_unknown_or_staging_commit_cannot_authorise_a_replacement(self):
        for status in ('commit_unknown', 'staging'):
            self.journal['status'] = status
            self.write_journal()
            with self.assertRaises(RuntimeError):
                self.validate()
        self.graphql.assert_not_called()

    def test_other_order_or_non_shop_journal_rejected(self):
        original = copy.deepcopy(self.journal)
        for field in ('order', 'channel'):
            self.journal = copy.deepcopy(original)
            if field == 'order':
                self.journal['before']['id'] = 'gid://shopify/Order/99999'
            else:
                self.journal['before']['channelInformation']['channelDefinition']['channelName'] = 'Online Store'
            self.write_journal()
            with self.assertRaises(RuntimeError):
                self.validate()

    def test_actual_canonical_small_order_is_not_treated_as_a_cron_mistake(self):
        self.old['variantTitle'] = 'M AU 4 / M US5'
        self.write_journal()
        with self.assertRaises(RuntimeError):
            self.validate()

    def test_changed_live_fulfilment_or_quantity_rejected(self):
        for field, value in (('id', 'another-line'), ('current_quantity', 2), ('unfulfilled_quantity', 1)):
            order = copy.deepcopy(self.order)
            self.order['line_items'][1][field] = value
            with self.assertRaises(RuntimeError):
                self.validate()
            self.order = order

    def test_missing_physical_fulfilment_evidence_rejected(self):
        self.order['fulfillments'] = []
        with self.assertRaises(RuntimeError):
            self.validate()

    def test_wrong_requested_size_or_multiple_pairs_rejected(self):
        for key, value in (('warehouse_size', 'US12'), ('quantity', 2), ('shop_error_reviewed', False)):
            original = self.record[key]
            self.record[key] = value
            with self.assertRaises(RuntimeError):
                self.validate()
            self.record[key] = original

    def test_new_size_refund_or_unconfirmed_received_size_rejected(self):
        for body in ('I want US12, not US13 or US5', 'Refund this US13 order sent as US5', 'Thanks'):
            self.body = body
            with self.assertRaises(RuntimeError):
                self.validate()

    def test_live_canonical_sku_must_match_original_selection(self):
        self.graphql.return_value['product']['variants']['nodes'][0]['sku'] = 'different-sku'
        with self.assertRaises(RuntimeError):
            self.validate()

    def test_queue_cannot_disguise_normal_exchange_as_shop_error(self):
        with self.assertRaisesRegex(ValueError, 'Shop correction evidence'):
            workflow.validate_queue_payload({**self.record, 'mode': 'exchange'})

    def test_pre_send_route_uses_journal_not_third_upsell_validator(self):
        parent = customer_message('def', 1796456038000, 'person@example.invalid', self.body)
        parent['labelIds'] = ['INBOX']
        self.record.update(gmail_thread_id='abc', gmail_message_id='def',
                           requested_at=datetime.fromtimestamp(1796456038, timezone.utc).isoformat())
        with patch.object(workflow.support.support_protection, 'assert_thread_actionable'), \
             patch.object(workflow, 'original_parent', return_value=(parent, [parent])), \
             patch.object(workflow.support, 'check_customer_context', return_value={'complete': True}), \
             patch.object(workflow, 'live_order_for', return_value=self.order), \
             patch.object(workflow.support, 'order_request_matches', return_value=True), \
             patch.object(workflow, 'validate_handoff_finances'), \
             patch.object(workflow, 'physical_sampleproduct_lines', return_value=[{'quantity': 1}]), \
             patch.object(workflow.support_drafts, 'owned'), \
             patch.object(workflow, 'validate_upsell_replacement') as historical:
            result = workflow.revalidate_record(None, self.record)
        historical.assert_not_called()
        self.assertEqual(result['whatsapp_prompt'], 'ORD12345 1X US13 Please')
        self.assertEqual(result['shop_correction_evidence']['warehouse_size'], 'US13')

    def test_prior_warehouse_replacement_blocks_without_enter(self):
        self.record.update(status='queued_upsell', whatsapp_prompt='ORD12345 1X US13 Please')
        with patch.object(whatsapp, 'revalidate_queued', side_effect=lambda r: dict(r)), \
             patch.object(whatsapp, 'visible_messages', return_value=[]), \
             patch.object(whatsapp, 'search_order', return_value=True) as search, \
             patch.object(whatsapp, 'save_state'), patch.object(whatsapp, 'send_line') as sender:
            result = whatsapp.send_queued({'requests': [self.record]})
        search.assert_called_once_with('ORD12345', include_system_error=True)
        sender.assert_not_called()
        self.assertEqual(result['error_code'], 'prior_replacement_needs_reconciliation')


if __name__ == '__main__':
    unittest.main()
