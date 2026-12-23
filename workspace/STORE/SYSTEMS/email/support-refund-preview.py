#!/usr/bin/env python3
"""Read-only refund calculation for policy review. No refund execution command."""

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
import argparse
import json
import os
from decimal import Decimal, InvalidOperation
import support_shopify as shopify

MONEY = '{ shopMoney { amount currencyCode } presentmentMoney { amount currencyCode } }'


def snapshot(order_id):
    fields = '''id name updatedAt email customer{email} presentmentCurrencyCode displayFinancialStatus
        refundable disputes{id status} lineItems(first:250){nodes{id title variantTitle quantity currentQuantity refundableQuantity}
        pageInfo{hasNextPage}} refunds{id createdAt}'''
    for name in ('totalReceivedSet', 'totalRefundedSet', 'totalShippingPriceSet', 'totalOutstandingSet'):
        fields += ' ' + name + MONEY
    data = shopify.graphql('query($id:ID!){order(id:$id){' + fields + '}}', {'id': order_id})['order']
    if not data or data['lineItems']['pageInfo']['hasNextPage']:
        raise RuntimeError('Refund order unavailable or line-item coverage incomplete')
    return data


def reconcile_zero_value_adjustments(data):
    """Exclude fully removed old lines only after proving no refund or shipping.

    Shopify records pre-fulfilment item removals as CANCEL refund line items.
    That inventory disposition alone is not evidence of a refunded payment.
    """
    if not data.get('refunds'):
        return set()
    currency = data['presentmentCurrencyCode']
    total = data['totalRefundedSet']['presentmentMoney']
    if total['currencyCode'] != currency or Decimal(total['amount']) != 0:
        raise RuntimeError('Prior refund requires reconciliation')
    fields = '''id note totalRefundedSet''' + MONEY + '''
        refundLineItems(first:250){nodes{lineItem{id} quantity restockType} pageInfo{hasNextPage}}
        refundShippingLines(first:10){nodes{id} pageInfo{hasNextPage}}
        transactions(first:20){nodes{id} pageInfo{hasNextPage}}'''
    result = shopify.graphql('query($id:ID!){order(id:$id){updatedAt refunds{' + fields + '}}}',
                            {'id': data['id']})['order']
    refunds = result['refunds']
    if (result['updatedAt'] != data['updatedAt'] or
            sorted(r['id'] for r in refunds) != sorted(r['id'] for r in data['refunds'])):
        raise RuntimeError('Refund history changed or incomplete; reconcile again')
    removed = {}
    for refund in refunds:
        money = refund['totalRefundedSet']['presentmentMoney']
        if (money['currencyCode'] != currency or Decimal(money['amount']) != 0 or
                Decimal(refund['totalRefundedSet']['shopMoney']['amount']) != 0 or
                str(refund.get('note') or '').startswith((_public_support.expand('__STORE_NAME__ auto-return '), _public_support.expand('__STORE_NAME__ delay-goodwill '),
                                                        _public_support.expand('__STORE_NAME__ owner-approved adjustment ')))):
            raise RuntimeError('Prior refund payment or unresolved operation requires reconciliation')
        for name in ('refundLineItems', 'refundShippingLines', 'transactions'):
            if refund[name]['pageInfo']['hasNextPage']:
                raise RuntimeError('Refund history coverage incomplete')
        if refund['transactions']['nodes'] or refund['refundShippingLines']['nodes'] or not refund['refundLineItems']['nodes']:
            raise RuntimeError('Prior refund transaction or shipping requires reconciliation')
        for item in refund['refundLineItems']['nodes']:
            if (type(item['quantity']) is not int or item['quantity'] <= 0
                    or item['restockType'] not in {'NO_RESTOCK', 'CANCEL'}):
                raise RuntimeError('Unverified historical line adjustment')
            ident = item['lineItem']['id']
            removed[ident] = removed.get(ident, 0) + item['quantity']
    lines = {i['id']: i for i in data['lineItems']['nodes']}
    if any(ident not in lines or lines[ident].get('currentQuantity') != 0 or
           lines[ident]['refundableQuantity'] != 0 or lines[ident]['quantity'] != quantity
           for ident, quantity in removed.items()):
        raise RuntimeError('Historical adjustment conflicts with current refundable allocation')
    return set(removed)


def reconcile_return_refunds(data):
    """Preserve product entitlement after a verified settled full shipping refund.

    All other paid/mixed/partial or unsettled histories still require review.
    Zero-payment size adjustments retain their stricter existing contract.
    """
    currency = data['presentmentCurrencyCode']

    def money(value):
        if not isinstance(value, dict) or value.get('currencyCode') != currency:
            raise RuntimeError('Prior shipping refund money/currency mismatch')
        try:
            amount = Decimal(str(value.get('amount', 'NaN')))
        except InvalidOperation:
            raise RuntimeError('Prior shipping refund money/currency mismatch') from None
        if not amount.is_finite() or amount < 0:
            raise RuntimeError('Prior shipping refund money/currency mismatch')
        return amount

    total = money((data.get('totalRefundedSet') or {}).get('presentmentMoney'))
    if total == 0:
        return reconcile_zero_value_adjustments(data)
    if not data.get('refunds') or total != money((data.get('totalShippingPriceSet') or {}).get('presentmentMoney')):
        raise RuntimeError('Prior refund is not a complete shipping-only refund')
    fields = '''id totalRefundedSet{presentmentMoney{amount currencyCode}}
        refundLineItems(first:250){nodes{quantity} pageInfo{hasNextPage}}
        refundShippingLines(first:250){nodes{subtotalAmountSet{presentmentMoney{amount currencyCode}}
            taxAmountSet{presentmentMoney{amount currencyCode}}} pageInfo{hasNextPage}}
        transactions(first:250){nodes{id status kind gateway amountSet{presentmentMoney{amount currencyCode}}
            parentTransaction{id status kind}} pageInfo{hasNextPage}}'''
    result = shopify.graphql('query($id:ID!){order(id:$id){updatedAt refunds{' + fields + '}}}',
                            {'id': data['id']})['order']
    refunds = result['refunds']
    if (result['updatedAt'] != data['updatedAt'] or not refunds
            or len({r['id'] for r in refunds}) != len(refunds)
            or sorted(r['id'] for r in refunds) != sorted(r['id'] for r in data['refunds'])):
        raise RuntimeError('Prior shipping refund history changed or incomplete')
    observed, seen_transactions = Decimal('0'), set()
    for refund in refunds:
        lines, shipping, tx = (refund[k] for k in ('refundLineItems', 'refundShippingLines', 'transactions'))
        if (any(c['pageInfo']['hasNextPage'] for c in (lines, shipping, tx))
                or lines['nodes'] or not shipping['nodes'] or not tx['nodes']):
            raise RuntimeError('Prior shipping refund allocation incomplete or contains products')
        amount = money(refund['totalRefundedSet']['presentmentMoney'])
        allocated = sum((money(n['subtotalAmountSet']['presentmentMoney'])
                         + money(n['taxAmountSet']['presentmentMoney']) for n in shipping['nodes']), Decimal('0'))
        paid = Decimal('0')
        for transaction in tx['nodes']:
            parent = transaction.get('parentTransaction') or {}
            if (not transaction.get('id') or transaction['id'] in seen_transactions
                    or transaction['status'] != 'SUCCESS' or transaction['kind'] != 'REFUND'
                    or not transaction.get('gateway') or not parent.get('id')
                    or parent.get('status') != 'SUCCESS' or parent.get('kind') not in {'SALE', 'CAPTURE'}):
                raise RuntimeError('Prior shipping refund transaction is unsettled or unverified')
            seen_transactions.add(transaction['id'])
            paid += money(transaction['amountSet']['presentmentMoney'])
        if amount <= 0 or amount != allocated or amount != paid:
            raise RuntimeError('Prior shipping refund allocation/payment mismatch')
        observed += amount
    if observed != total:
        raise RuntimeError('Prior shipping refund total coverage mismatch')
    return set()


def preview(payload):
    order = shopify.order_by_number(payload['order_number'])
    data = snapshot(order['id'])
    lines = payload.get('line_items')
    if not isinstance(lines, list) or not lines:
        return {'status': 'selection_required', 'execution_enabled': False, 'order': data,
                'note': 'Select the exact returned line IDs and quantities; BOGO physical pairs are not automatically refundable paid units.'}
    available = {i['id']: i for i in data['lineItems']['nodes']}
    selected, seen = [], set()
    for item in lines:
        ident, quantity = item.get('line_item_id'), item.get('quantity')
        if ident in seen or ident not in available or type(quantity) is not int or quantity <= 0 or quantity > available[ident]['refundableQuantity']:
            raise ValueError('Invalid, duplicate or over-refunded line allocation')
        seen.add(ident)
        selected.append({'lineItemId': ident, 'quantity': quantity, 'restockType': 'NO_RESTOCK'})
    if type(payload.get('refund_shipping')) is not bool:
        raise ValueError('Choose refund_shipping explicitly for this preview')
    fields = ' '.join(name + MONEY for name in ('amountSet', 'maximumRefundableSet', 'totalTaxSet', 'discountedSubtotalSet'))
    fields += ' suggestedTransactions{kind gateway amountSet' + MONEY + ' parentTransaction{id status kind}}'
    query = '''query($id:ID!,$lines:[RefundLineItemInput!],$shipping:Boolean){order(id:$id){
        updatedAt suggestedRefund(refundLineItems:$lines,refundShipping:$shipping,
        refundMethodAllocation:ORIGINAL_PAYMENT_METHODS){''' + fields + '}}}'
    result = shopify.graphql(query, {'id': order['id'], 'lines': selected, 'shipping': payload['refund_shipping']})['order']
    if result['updatedAt'] != data['updatedAt']:
        raise RuntimeError('Order changed during preview; recalculate')
    suggestion = result['suggestedRefund']
    if not suggestion:
        raise RuntimeError('Shopify did not return a refund calculation')
    currency = data['presentmentCurrencyCode']
    amount = suggestion['amountSet']['presentmentMoney']
    maximum = suggestion['maximumRefundableSet']['presentmentMoney']
    if amount['currencyCode'] != currency or maximum['currencyCode'] != currency:
        raise RuntimeError('Refund currency mismatch')
    if not Decimal('0') < Decimal(amount['amount']) <= Decimal(maximum['amount']):
        raise RuntimeError('Refund amount is zero or exceeds available payment')
    blockers = ['refund_policy_not_finalised']
    if not data['refundable']: blockers.append('order_not_refundable')
    if data.get('disputes'): blockers.append('payment_dispute_requires_review')
    reconciled = set()
    try:
        reconciled = reconcile_return_refunds(data)
    except RuntimeError:
        # The read-only preview reports blockers; the payment planner runs
        # reconciliation directly and cannot proceed through this blocker.
        blockers.append('prior_refund_requires_reconciliation')
    if Decimal(data['totalOutstandingSet']['presentmentMoney']['amount']) != 0:
        blockers.append('outstanding_payment')
    transactions = suggestion['suggestedTransactions']
    for transaction in transactions:
        parent = transaction.get('parentTransaction') or {}
        if parent.get('status') != 'SUCCESS' or parent.get('kind') not in {'SALE', 'CAPTURE'}:
            blockers.append('original_payment_not_verified')
        if transaction['amountSet']['presentmentMoney']['currencyCode'] != currency:
            blockers.append('transaction_currency_mismatch')
    if sum((Decimal(t['amountSet']['presentmentMoney']['amount']) for t in transactions), Decimal('0')) != Decimal(amount['amount']):
        blockers.append('transaction_allocation_mismatch')
    return {'status': 'preview_only', 'execution_enabled': False, 'order_id': order['id'],
            'reconciled_adjustment_line_ids': sorted(reconciled),
            'order_updated_at': data['updatedAt'], 'line_items': selected,
            'refund_shipping': payload['refund_shipping'], 'suggestion': suggestion,
            'blockers': sorted(set(blockers)), 'mutations': 0}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['preview-env'])
    parser.parse_args()
    print(json.dumps(preview(json.loads(os.environ['STORE_REFUND_PREVIEW_PAYLOAD'])), indent=2))
