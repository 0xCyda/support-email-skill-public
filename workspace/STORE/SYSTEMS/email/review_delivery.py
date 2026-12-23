"""Complete delivery-based review discovery. No rolling window can expire an order."""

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
from datetime import datetime, timedelta, timezone
from collections import Counter
from support_shopify import graphql

# Cutover is fixed, not a moving lookback. Historical sends require an explicit choice.
CUTOVER = datetime.fromisoformat('2026-09-17T09:58:23.152293+00:00')
FIELDS = '''id name createdAt email cancelledAt displayFinancialStatus displayFulfillmentStatus
 customer { firstName } fulfillments { id status displayStatus deliveredAt requiresShipping }'''
LAST_AUDIT = {}


def parse(value):
    result = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if result.tzinfo is None:
        raise ValueError('Delivery timestamp needs timezone')
    return result


def due_at(order):
    if order.get('displayFulfillmentStatus') != 'FULFILLED':
        return None
    shipments = [f for f in order.get('fulfillments', [])
                 if f.get('status') != 'CANCELLED' and f.get('requiresShipping') is not False]
    if not shipments or any(f.get('status') != 'SUCCESS' or
                            f.get('displayStatus') != 'DELIVERED' or not f.get('deliveredAt')
                            for f in shipments):
        return None
    try:
        return max(parse(f['deliveredAt']) for f in shipments) + timedelta(days=7)
    except (ValueError, TypeError):
        return None


def normalize(order, due):
    return {'id': order['id'].rsplit('/', 1)[-1], 'email': order.get('email'),
            'order_number': order['name'].lstrip('#'),
            'financial_status': order['displayFinancialStatus'].lower(),
            'cancelled_at': order.get('cancelledAt'),
            'customer': {'first_name': (order.get('customer') or {}).get('firstName') or ''},
            'review_due_at': due.isoformat()}


def classify(orders, state, now=None):
    now = now or datetime.now(timezone.utc)
    counts = Counter()
    eligible = []
    pending = set(state.get('pending_order_ids', [])) | set(state.get('migration_pending_order_ids', []))
    excluded_names = set(state.get('excluded_order_names', []))
    for order in orders:
        oid = order['id'].rsplit('/', 1)[-1]
        if oid in state.get('sent', {}):
            counts['already_sent'] += 1
            continue
        if order['name'].lstrip('#').upper() in excluded_names:
            counts['explicitly_excluded'] += 1
            continue
        if order.get('cancelledAt') or order['displayFinancialStatus'] in {'REFUNDED', 'PARTIALLY_REFUNDED'} or not order.get('email'):
            counts['excluded'] += 1
            continue
        due = due_at(order)
        if due is None:
            counts['awaiting_confirmed_delivery'] += 1
        elif (state.get('historical_catchup') != 'all' and oid not in pending
              and parse(order['createdAt']) < CUTOVER - timedelta(days=48)
              and due < CUTOVER - timedelta(days=7)):
            counts['historical_hold'] += 1
        elif due > now:
            counts['scheduled'] += 1
        else:
            counts['due_before_support_exclusion'] += 1
            eligible.append(normalize(order, due))
    counts['orders_scanned'] = len(orders)
    return sorted(eligible, key=lambda o: (o['review_due_at'], o['id'])), dict(counts)


def all_orders():
    orders, cursor, visited = [], None, set()
    while True:
        page = graphql('query($cursor:String){orders(first:250,after:$cursor,sortKey:ID){nodes{' +
                       FIELDS + '}pageInfo{hasNextPage endCursor}}}', {'cursor': cursor})['orders']
        orders.extend(page['nodes'])
        if not page['pageInfo']['hasNextPage']:
            break
        cursor = page['pageInfo']['endCursor']
        if not cursor or cursor in visited:
            raise RuntimeError('Incomplete review discovery: invalid pagination')
        visited.add(cursor)
    ids = [o['id'] for o in orders]
    if len(ids) != len(set(ids)):
        raise RuntimeError('Duplicate review discovery identities')
    return orders


def discover(state):
    orders = all_orders()
    present = {o['id'].rsplit('/', 1)[-1] for o in orders}
    if set(state.get('pending_order_ids', [])) - present - set(state.get('sent', {})):
        raise RuntimeError('Deferred review order missing; queue retained')
    eligible, counts = classify(orders, state)
    LAST_AUDIT.clear()
    LAST_AUDIT.update(counts)
    return eligible


def daily_sent(state, now=None):
    awst = timezone(timedelta(hours=8))
    today = (now or datetime.now(timezone.utc)).astimezone(awst).date()
    return sum(parse(entry['sent_at']).astimezone(awst).date() == today
               for entry in state.get('sent', {}).values() if entry.get('sent_at'))
