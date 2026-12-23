"""Narrow Shopify support API. Read retries only; mutations are never auto-retried."""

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
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from support_api_retry import retry_read, TransientReadError

WORKSPACE = Path(_public_support.expand('__SUPPORT_WORKSPACE__'))
CREDENTIALS = WORKSPACE / 'STORE/API/shopify/.shopify-credentials'
ADDRESS_FIELDS = ('firstName', 'lastName', 'company', 'address1', 'address2', 'city', 'provinceCode', 'countryCode', 'zip', 'phone')
ORDER_FIELDS = '''id name email createdAt updatedAt confirmationNumber cancelledAt displayFulfillmentStatus
    displayFinancialStatus customer { email firstName lastName } shippingAddress {
    firstName lastName company address1 address2 city provinceCode countryCode:countryCodeV2 zip phone }
    lineItems(first:250) { nodes { id requiresShipping currentQuantity unfulfilledQuantity }
        pageInfo { hasNextPage } }
    fulfillments { id status createdAt displayStatus requiresShipping
        fulfillmentLineItems(first:250) { nodes { quantity lineItem { id requiresShipping } }
            pageInfo { hasNextPage } } }'''


def graphql(query, variables, *, mutation=False):
    if mutation != query.lstrip().startswith('mutation'):
        raise ValueError('Explicit mutation classification required')
    if mutation:
        _public_support.require_shopify_write()
    refreshed = False
    def request(timeout):
        try:
            credentials = json.loads(CREDENTIALS.read_text())
        except FileNotFoundError:
            credentials = _public_support.shopify_credentials()
        store = credentials.get('storeUrl') or credentials.get('store')
        if not re.fullmatch(r'[a-zA-Z0-9-]+\.myshopify\.com', store or ''):
            raise RuntimeError('Unexpected Shopify credential host')
        http_request = Request(f'https://{store}/admin/api/{_public_support.settings()["shopify"]["api_version"]}/graphql.json',
            data=json.dumps({'query': query, 'variables': variables}).encode(),
            headers={'Content-Type': 'application/json',
                     'X-Shopify-Access-Token': credentials.get('accessToken') or credentials.get('token')})
        try:
            with urlopen(http_request, timeout=timeout) as response:
                result = json.load(response)
            if result.get('errors'):
                if (not mutation and all(e.get('extensions', {}).get('code') == 'THROTTLED'
                                         for e in result['errors'])):
                    cost = result.get('extensions', {}).get('cost', {})
                    throttle = cost.get('throttleStatus', {})
                    restore = throttle.get('restoreRate', 0)
                    wait = (max(0, (cost.get('requestedQueryCost', 0) - throttle.get('currentlyAvailable', 0)) / restore)
                            if restore else float('inf') if throttle else None)
                    raise TransientReadError('graphql_throttled', wait)
                raise RuntimeError('Shopify GraphQL rejected operation; no verified result')
            return result['data']
        except HTTPError as exc:
            if mutation:
                raise RuntimeError(f'Shopify HTTP {exc.code}; operation unverified') from None
            if exc.code == 401:
                raise TransientReadError('auth_expired') from None
            raise
        except (URLError, TimeoutError):
            if mutation:
                raise RuntimeError('Shopify connection failed; operation unverified') from None
            raise
    def refresh(code, remaining):
        nonlocal refreshed
        if code != 'auth_expired' or refreshed:
            return False
        refreshed = True
        response = subprocess.run(['node', str(WORKSPACE / 'STORE/API/shopify/shopify-token-refresh.js')],
                                  capture_output=True, timeout=min(30, remaining))
        if response.returncode:
            raise RuntimeError('Shopify authentication recovery failed; retain pending work') from None
        return True
    if mutation:
        return request(30)  # One attempt only; caller reconciles unknown outcomes.
    try:
        return retry_read(request, provider='shopify', fallback=refresh)
    except HTTPError as exc:
        raise RuntimeError(f'Shopify HTTP {exc.code}; operation unverified') from None


def order_by_id(order_id):
    if not re.fullmatch(r'gid://shopify/Order/\d+', order_id):
        raise ValueError('Exact Shopify order ID required')
    order = graphql('query($id:ID!){order(id:$id){' + ORDER_FIELDS + '}}', {'id': order_id})['order']
    if not order:
        raise RuntimeError('Order unavailable')
    return order


def store_policies():
    """Use the verified ShopPolicy schema rather than invented policy fields."""
    policies = graphql('{shop{shopPolicies{type title body url}}}', {})['shop']['shopPolicies']
    if not isinstance(policies, list) or not policies:
        raise RuntimeError('Shopify policies unavailable; do not invent return terms')
    return {'status': 'ok', 'policies': policies}


def order_by_number(number):
    number = str(number).lstrip('#').upper()
    if not re.fullmatch(r'ORD\d+', number):
        raise ValueError('Exact ORD order number required')
    data = graphql('query($q:String!){orders(first:10,query:$q){nodes{' + ORDER_FIELDS +
                   '}pageInfo{hasNextPage}}}', {'q': 'name:' + number})['orders']
    matches = [o for o in data['nodes'] if o['name'].lstrip('#').upper() == number]
    if data['pageInfo']['hasNextPage'] or len(matches) != 1:
        raise RuntimeError('Order lookup incomplete or ambiguous')
    return matches[0]


def identity_matches(email, order):
    return bool(email) and email.lower() in {str(order.get('email') or '').lower(),
        str((order.get('customer') or {}).get('email') or '').lower()}


def address(order):
    source = order.get('shippingAddress')
    if not source:
        raise RuntimeError('Shipping address unavailable')
    return {k: source.get(k) or '' for k in ADDRESS_FIELDS}


def address_route(order, now=None):
    """Physical goods govern routing; digital gift-card fulfilment is irrelevant.

    Fail closed on partial API coverage or contradictory allocations. The
    supplier route authorises a WhatsApp handoff, never a Shopify parcel edit.
    """
    if order.get('cancelledAt'):
        raise RuntimeError('Cancelled order requires review')
    if order.get('displayFinancialStatus') in {'REFUNDED', 'VOIDED', 'PARTIALLY_REFUNDED'}:
        raise RuntimeError('Refunded or void order requires review')
    connection = order.get('lineItems') or {}
    if connection.get('pageInfo', {}).get('hasNextPage') is not False or not connection.get('nodes'):
        raise RuntimeError('Complete physical line-item evidence required')
    lines = connection['nodes']
    if any(type(i.get('requiresShipping')) is not bool for i in lines):
        raise RuntimeError('Shipping requirement unknown; address route unverified')
    if any(type(i.get('currentQuantity')) is not int or i['currentQuantity'] < 0 for i in lines):
        raise RuntimeError('Current item quantities unavailable')
    physical = [i for i in lines if i['requiresShipping'] and i['currentQuantity'] > 0]
    if not physical or any(type(i.get('currentQuantity')) is not int or
                           type(i.get('unfulfilledQuantity')) is not int or
                           not 0 <= i['unfulfilledQuantity'] <= i['currentQuantity'] for i in physical):
        raise RuntimeError('Physical quantities unavailable or inconsistent')
    shipments = []
    for fulfillment in order.get('fulfillments', []):
        if fulfillment.get('status') == 'CANCELLED':
            continue
        allocation = fulfillment.get('fulfillmentLineItems') or {}
        items = allocation.get('nodes', [])
        if allocation.get('pageInfo', {}).get('hasNextPage') is not False or not items:
            raise RuntimeError('Complete fulfilment allocations required')
        if any(type(i.get('lineItem', {}).get('requiresShipping')) is not bool for i in items):
            raise RuntimeError('Fulfilment shipping requirement unknown')
        if any(i['lineItem']['requiresShipping'] and i.get('quantity', 0) > 0 for i in items):
            shipments.append(fulfillment)
    fulfilled_quantity = sum(i['currentQuantity'] - i['unfulfilledQuantity'] for i in physical)
    if not shipments:
        if fulfilled_quantity:
            raise RuntimeError('Physical fulfilment allocation missing')
        if order.get('displayFulfillmentStatus') not in {'UNFULFILLED', 'PARTIALLY_FULFILLED'}:
            raise RuntimeError('Physical UNFULFILLED evidence contradicts order status')
        return 'shopify'
    now = now or datetime.now(timezone.utc)
    for shipment in shipments:
        if shipment.get('status') != 'SUCCESS' or shipment.get('displayStatus') == 'DELIVERED':
            raise RuntimeError('Physical shipment needs review before address handoff')
        try:
            when = datetime.fromisoformat(shipment['createdAt'].replace('Z', '+00:00'))
            age = (now - when).total_seconds()
        except (KeyError, TypeError, ValueError):
            raise RuntimeError('Physical fulfilment timestamp unavailable') from None
        if not 0 <= age <= 24 * 3600:
            raise RuntimeError('Physical fulfilment is outside the 24-hour direct address-change window')
    return 'supplier_direct'


def require_unfulfilled(order):
    if address_route(order) != 'shopify':
        raise RuntimeError('Physical goods are fulfilled; use verified supplier address handoff, not Shopify edit')


def update_address(order_id, target):
    result = graphql('''mutation($input:OrderInput!){orderUpdate(input:$input){
        order{id} userErrors{field message}}}''',
        {'input': {'id': order_id, 'shippingAddress': target}}, mutation=True)['orderUpdate']
    if result.get('userErrors') or (result.get('order') or {}).get('id') != order_id:
        raise RuntimeError('Address update rejected or unverified')


def update_order_email(order_id, email):
    """One email-only attempt. The caller journals and reads back the order."""
    if (not re.fullmatch(r'gid://shopify/Order/\d+', str(order_id))
            or not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", str(email))):
        raise ValueError('Exact order ID and email required')
    result = graphql('''mutation($input:OrderInput!){orderUpdate(input:$input){
        order{id email} userErrors{field message}}}''',
        {'input': {'id': order_id, 'email': email}}, mutation=True)['orderUpdate']
    if result.get('userErrors') or (result.get('order') or {}).get('id') != order_id:
        raise RuntimeError('Order email update rejected or unverified; reconcile before retrying')


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Read-only support Shopify lookups')
    parser.add_argument('command', choices=['policies'])
    parser.parse_args()
    print(json.dumps(store_policies()))
