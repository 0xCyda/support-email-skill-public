"""Warehouse quantity entitlement without changing Shopify/financial quantities."""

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
import unittest
from datetime import datetime, timezone
from unittest.mock import patch
from test_support_hardening import workflow, support, shopify, customer_message


class PhysicalPairsTests(unittest.TestCase):
    def order(self, quantities):
        return {'line_items_complete': True, 'line_items': [
            {'title': 'SampleProduct Insoles', 'variant_title': 'M AU10 / W AU12', 'quantity': q}
            for q in quantities]}

    def test_minimum_two_only_once_preserving_source_and_non_sampleproduct(self):
        for quantities, expected in [([1],2),([2],2),([1,1],2),([4],4),([2,2],4),([3],3),([],0)]:
            order=self.order(quantities)
            order['line_items'].append({'title':'Compression Socks','quantity':5})
            before=copy.deepcopy(order)
            self.assertEqual(sum(x['quantity'] for x in workflow.physical_sampleproduct_lines(order)),expected)
            self.assertEqual(order,before)
        self.assertEqual(workflow.order_allocation(self.order([1])),{'US11':2})
        with self.assertRaises(RuntimeError):
            workflow.physical_sampleproduct_lines({**self.order([1]),'line_items_complete':False})

    def test_unfulfilled_sampleproduct_is_not_queued_for_whatsapp(self):
        stamp=datetime.now(timezone.utc)
        parent=customer_message('def',int(stamp.timestamp()*1000),'Test <test@example.invalid>','Please change both pairs to AU10')
        order={**self.order([1]),'order_email':'test@example.invalid','financial_status':'PAID','fulfillment_status':'PARTIALLY_FULFILLED'}
        order['line_items'][0].update(id='gid://shopify/LineItem/1',current_quantity=1,unfulfilled_quantity=1)
        order['fulfillments']=[{'status':'SUCCESS','requires_shipping':False,'created_at':stamp.isoformat(),
                                'line_allocations_complete':True,'line_allocations':[]}]
        record={'gmail_thread_id':'abc','gmail_message_id':'def','order_number':'ORD12345',
                'requested_at':stamp.isoformat(),'quantity':2,'warehouse_size':'US11',
                'full_order_requirements':[{'quantity':2,'warehouse_size':'US11'}],'mode':'direct'}
        with patch.object(workflow,'original_parent',return_value=(parent,[parent])), \
             patch.object(workflow.support,'check_customer_context'),patch.object(workflow,'live_order_for',return_value=order):
            with self.assertRaisesRegex(RuntimeError,'change size in Shopify'):
                workflow.revalidate_record(None,copy.deepcopy(record))
            for quantity in (1,4):
                with self.assertRaisesRegex(RuntimeError,'Order quantity differs'):
                    workflow.revalidate_record(None,{**record,'quantity':quantity,'full_order_requirements':[{'quantity':quantity,'warehouse_size':'US11'}]})

    def test_edited_out_zero_quantity_lines_are_not_physical_pairs(self):
        order = self.order([2, 2, 4])
        for item, current in zip(order['line_items'], [0, 0, 4]):
            item['current_quantity'] = current
        self.assertEqual(sum(item['quantity'] for item in workflow.physical_sampleproduct_lines(order)), 4)

    def test_verified_base_plus_single_upsell_is_three_without_changing_paid_units(self):
        order = self.order([1, 1])
        money = lambda amount: {'amount': amount, 'currencyCode': 'AUD'}
        base, extra = order['line_items']
        base.update(main_bundle_offer=True, product_id='base',
                    original_unit_price=money('59'), paid_unit_price=money('59.0'))
        extra.update(main_bundle_offer=False, product_id='upsell',
                     original_unit_price=money('59'), paid_unit_price=money('23.60'))
        before = copy.deepcopy(order)
        lines = workflow.physical_sampleproduct_lines(order)
        self.assertEqual([item['quantity'] for item in lines], [2, 1])
        self.assertEqual([item['shopify_quantity'] for item in lines], [1, 1])
        self.assertEqual(order, before)
        for field, value in [('main_bundle_offer', False), ('product_id', 'upsell'),
                             ('paid_unit_price', money('58'))]:
            changed = copy.deepcopy(order)
            changed['line_items'][0][field] = value
            self.assertEqual(sum(item['quantity'] for item in workflow.physical_sampleproduct_lines(changed)), 2)
        extra['paid_unit_price'] = {'amount': '23.60', 'currencyCode': 'USD'}
        self.assertEqual(sum(item['quantity'] for item in workflow.physical_sampleproduct_lines(order)), 2)

    def test_fulfilled_sampleproduct_still_uses_whatsapp(self):
        stamp = datetime.now(timezone.utc)
        parent = customer_message('def', int(stamp.timestamp()*1000),
                                  'Test <test@example.invalid>', 'Please change ORD12345 to men AU10')
        order = {**self.order([2]), 'order_email':'test@example.invalid',
                 'financial_status':'PAID', 'fulfillment_status':'FULFILLED'}
        order['line_items'][0].update(id='gid://shopify/LineItem/1',current_quantity=2,unfulfilled_quantity=0)
        order['fulfillments'] = [{'status':'SUCCESS','requires_shipping':True,
            'created_at':stamp.isoformat(),'line_allocations_complete':True,
            'line_allocations':[{'line_item_id':'gid://shopify/LineItem/1','quantity':2}]}]
        record = {'gmail_thread_id':'abc','gmail_message_id':'def','order_number':'ORD12345',
                  'requested_at':stamp.isoformat(),'quantity':2,'warehouse_size':'US11',
                  'full_order_requirements':[{'quantity':2,'warehouse_size':'US11'}], 'mode':'direct'}
        with patch.object(workflow,'original_parent',return_value=(parent,[parent])), \
             patch.object(workflow.support,'check_customer_context'), \
             patch.object(workflow,'live_order_for',return_value=order):
            self.assertEqual(workflow.revalidate_record(None,record)['whatsapp_prompt'], 'ORD12345 2x US11')

    def test_shopify_completion_requires_correct_unfulfilled_pairs_and_no_new_charge(self):
        stamp = datetime.now(timezone.utc)
        parent = customer_message('def', int(stamp.timestamp()*1000),
                                  'Test <test@example.invalid>', 'Please change ORD12345 to men US11')
        variant = 'gid://shopify/ProductVariant/11'
        money = lambda amount: {'presentmentMoney': {'amount': amount, 'currencyCode': 'USD'}}
        live = {'name':'#ORD12345','updatedAt':stamp.replace(microsecond=0).isoformat(),
                'cancelledAt':None,'displayFinancialStatus':'PAID',
                'currentTotalPriceSet':money('90.0'),'totalReceivedSet':money('90.0'),
                'totalOutstandingSet':money('0.0'),
                'lineItems':{'nodes':[{'title':'SampleProduct Insoles','currentQuantity':2,
                    'unfulfilledQuantity':2,'requiresShipping':True,
                    'variant':{'id':variant,'title':'M US11'}}], 'pageInfo':{'hasNextPage':False}}}
        evidence = {'order_number':'ORD12345','requested_size':"men's US11",
                    'expected_sampleproduct_variants':[{'variant_id':variant,'quantity':2}]}
        body = "I've changed order ORD12345 to men's US11."
        with patch.object(shopify,'order_by_number',return_value={'id':'gid://shopify/Order/1',
                'name':'#ORD12345','email':'test@example.invalid'}), \
             patch.object(shopify,'graphql',return_value={'order':live}), \
             patch.object(support,'WORKSPACE',__import__('pathlib').Path('/nonexistent-size-test')):
            # The edit must postdate the inbound request.
            live['updatedAt'] = datetime.fromtimestamp(stamp.timestamp()+60, timezone.utc).isoformat()
            support.verify_shopify_size_completion(parent, body, evidence)
            live['lineItems']['nodes'][0]['unfulfilledQuantity'] = 0
            with self.assertRaisesRegex(RuntimeError,'already fulfilled'):
                support.verify_shopify_size_completion(parent, body, evidence)
            live['lineItems']['nodes'][0]['unfulfilledQuantity'] = 2
            live['currentTotalPriceSet'] = money('100.0')
            with self.assertRaisesRegex(RuntimeError,'customer charge'):
                support.verify_shopify_size_completion(parent, body, evidence)

    def test_bare_size_already_matches_both_live_variants(self):
        order = {'line_items_complete': True, 'line_items': [
            {'title': 'SampleProduct Insoles', 'variant_title': 'M AU 12 / W AU 14 / M US13 / W US14', 'quantity': 1},
            {'title': 'SampleProduct Insoles', 'variant_title': 'M AU 12 / W AU 14 / M US13 / W US14', 'quantity': 1},
        ]}
        record = {'quantity': 2, 'full_order_requirements': [{'quantity': 2, 'warehouse_size': 'US11'}]}
        body = "I ordered a size 12 and a size 13 but they're both meant to be a size 12"
        with self.assertRaisesRegex(RuntimeError, 'already matches every live variant'):
            workflow.guard_existing_bare_size(body, order, record)
        workflow.guard_existing_bare_size(body, order, {
            **record, 'full_order_requirements': [{'quantity': 2, 'warehouse_size': 'US13'}]})
        workflow.guard_existing_bare_size('Both should be women\'s AU12', order, record)


if __name__ == '__main__':
    unittest.main()
