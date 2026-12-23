"""Physical address routing regressions; no external calls or real sends."""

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
from datetime import datetime, timezone, timedelta
from unittest.mock import patch
from test_support_execution import AddressTests, shopify, address


class PhysicalAddressTests(AddressTests):
    def gift(self):
        self.order['displayFulfillmentStatus'] = 'PARTIALLY_FULFILLED'
        self.order['lineItems']['nodes'].append({'id': 'gift', 'requiresShipping': False,
            'currentQuantity': 1, 'unfulfilledQuantity': 0})
        self.order['fulfillments'] = [{'status': 'SUCCESS', 'requiresShipping': False,
            'fulfillmentLineItems': {'nodes': [{'quantity': 1, 'lineItem': {'id': 'gift',
                'requiresShipping': False}}], 'pageInfo': {'hasNextPage': False}}}]

    def physical(self, hours=1):
        self.order['displayFulfillmentStatus'] = 'FULFILLED'
        self.order['lineItems']['nodes'][0]['unfulfilledQuantity'] = 0
        self.order['fulfillments'] = [{'status': 'SUCCESS', 'displayStatus': 'IN_TRANSIT',
            'createdAt': (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(),
            'fulfillmentLineItems': {'nodes': [{'quantity': 2, 'lineItem': {'id': 'physical',
                'requiresShipping': True}}], 'pageInfo': {'hasNextPage': False}}}]

    def test_digital_gift_does_not_block_direct_edit(self):
        self.gift()
        self.assertEqual(shopify.address_route(self.order), 'shopify')
        self.test_unfulfilled_update_preserves_all_unspecified_fields()

    def test_gift_fulfilled_during_lost_save_can_reconcile(self):
        ident = self.make_plan()
        def mutate(_, target):
            self.order['shippingAddress'] = target
            self.gift()
            raise TimeoutError('lost response')
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, \
             patch.object(address, 'send_verified', return_value={'id': 'sent', 'emails_sent': 1}):
            with self.assertRaises(TimeoutError): address.execute(None, ident)
            self.assertTrue(address.execute(None, ident)['address_verified'])
            save.assert_called_once()

    def test_recent_physical_fulfilment_routes_supplier_not_shopify(self):
        self.physical()
        self.assertEqual(address.plan(None, self.payload)['route'], 'supplier_direct')
        with self.assertRaisesRegex(RuntimeError, 'supplier'): shopify.require_unfulfilled(self.order)

    def test_old_delivered_and_unknown_physical_shipments_block(self):
        self.physical(25)
        with self.assertRaisesRegex(RuntimeError, '24-hour'): shopify.address_route(self.order)
        self.physical()
        self.order['fulfillments'][0]['displayStatus'] = 'DELIVERED'
        with self.assertRaises(RuntimeError): shopify.address_route(self.order)
        self.physical()
        self.order['fulfillments'][0]['createdAt'] = 'invalid'
        with self.assertRaises(RuntimeError): shopify.address_route(self.order)

    def test_incomplete_items_and_allocations_fail_closed(self):
        self.gift()
        self.order['lineItems']['pageInfo']['hasNextPage'] = True
        with self.assertRaises(RuntimeError): shopify.address_route(self.order)
        self.order['lineItems']['pageInfo']['hasNextPage'] = False
        self.order['fulfillments'][0]['fulfillmentLineItems']['pageInfo']['hasNextPage'] = True
        with self.assertRaises(RuntimeError): shopify.address_route(self.order)

    def test_supplier_failure_never_edits_shopify_or_confirms(self):
        self.physical()
        ident = self.make_plan()
        with patch.object(address, 'supplier_send', side_effect=RuntimeError('unknown')), \
             patch.object(shopify, 'update_address') as edit, patch.object(address, 'send_verified') as send:
            with self.assertRaisesRegex(RuntimeError, 'unknown'): address.execute(None, ident)
            edit.assert_not_called()
            send.assert_not_called()

    def test_supplier_success_and_email_retry_do_not_repeat_handoff(self):
        self.physical()
        ident = self.make_plan()
        with patch.object(address, 'supplier_send', return_value={'evidence': {'accepted': True}}) as handoff, \
             patch.object(shopify, 'update_address') as edit, \
             patch.object(address, 'send_verified', side_effect=[TimeoutError('email unknown'), {'id': 'sent', 'emails_sent': 0}]):
            with self.assertRaises(TimeoutError): address.execute(None, ident)
            self.assertTrue(address.execute(None, ident)['supplier_handoff_verified'])
            handoff.assert_called_once()
            edit.assert_not_called()

    def test_lost_save_province_canonicalisation_reconciles_without_second_write(self):
        self.order['shippingAddress']['provinceCode'] = 'ab'
        ident = self.make_plan()
        def mutate(_, target):
            self.order['shippingAddress'] = {**target, 'provinceCode': 'AB'}
            raise TimeoutError('lost response')
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, \
             patch.object(address, 'send_verified', return_value={'id': 'sent', 'emails_sent': 1}) as send:
            with self.assertRaises(TimeoutError):
                address.execute(None, ident)
            self.assertTrue(address.execute(None, ident)['address_verified'])
            save.assert_called_once()
            send.assert_called_once()

    def test_province_normalisation_does_not_hide_changed_postcode(self):
        self.order['shippingAddress']['provinceCode'] = 'ab'
        ident = self.make_plan()
        def mutate(_, target):
            self.order['shippingAddress'] = {**target, 'provinceCode': 'AB', 'zip': '99999'}
            raise TimeoutError('lost response')
        with patch.object(shopify, 'update_address', side_effect=mutate) as save, \
             patch.object(address, 'send_verified') as send:
            with self.assertRaises(TimeoutError):
                address.execute(None, ident)
            with self.assertRaisesRegex(RuntimeError, 'outcome unknown'):
                address.execute(None, ident)
            save.assert_called_once()
            send.assert_not_called()
