"""Evidence-bound no-return replacement for a verified Shop correction mistake."""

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
import hashlib
import json
from pathlib import Path
import re

from support_shopify import graphql

JOURNALS = Path(__file__).resolve().parents[3] / 'logs/shop-order-size-correction'
PRODUCT = _public_support.settings().get('catalogue', {}).get('correction_product_id', 'gid://shopify/Product/100001')


def sizes(title):
    au = re.search(r'\bM AU\s*(\d+)\b', title or '')
    us = re.search(r'\bM US\s*(\d+)\b', title or '')
    return (int(au[1]), int(us[1])) if au and us else None


def validate_replacement(order, record, body):
    """The saved before/change/after chain, not the current small SKU alone."""
    oid = str(order.get('order_id') or '')
    if not re.fullmatch(r'gid://shopify/Order/\d+', oid):
        raise RuntimeError('Exact live Shop order identity required')
    raw = (JOURNALS / ('order-' + oid.rsplit('/', 1)[1] + '.json')).read_bytes()
    journal = json.loads(raw)
    before, after = journal.get('before', {}), journal.get('after', {})
    number = record['order_number'].lstrip('#')
    if (journal.get('status') != 'verified' or journal.get('order_id') != oid
            or any(o.get('id') != oid or o.get('name', '').lstrip('#') != number
                   for o in (before, after))
            or order.get('order_number', '').lstrip('#') != number
            or ((before.get('channelInformation') or {}).get('channelDefinition') or {}).get('channelName') != 'Shop'
            or order.get('cancelled_at') or order.get('line_items_complete') is not True):
        raise RuntimeError('Verified exact Shop correction journal and complete live order required')
    changes = journal.get('changes', [])
    if len(changes) != 1:
        raise RuntimeError('Review multi-line Shop mistakes separately')
    old, target = changes[0]['line'], changes[0]['target']
    selected = sizes(old.get('variantTitle'))
    if (not selected or selected[0] != 4 or selected[1] == 5
            or sizes(target.get('title')) != (4, 5)
            or (old.get('variant') or {}).get('product', {}).get('id') != PRODUCT
            or old.get('currentQuantity') != 1 or old.get('unfulfilledQuantity') != 1
            or old not in before.get('lineItems', {}).get('nodes', [])):
        raise RuntimeError('Journal does not prove the US selection was changed to the small default')
    intended = selected[1]
    if (record.get('quantity') != 1 or record.get('warehouse_size') != f'US{intended}'
            or record.get('customer_size') != f"men's US{intended}"
            or record.get('full_order_requirements') != [{'quantity': 1, 'warehouse_size': f'US{intended}'}]
            or record.get('shop_error_reviewed') is not True
            or not record.get('customer_context_fingerprint')):
        raise RuntimeError('Exact reviewed one-pair original-size Shop replacement required')
    selected_us = {int(n) for n in re.findall(r'(?i)\bUS\s*(\d+)\b', body)}
    if (selected_us != {5, intended}
            or re.search(r'(?i)\b(?:refund|cancel|women|instead)\b', body)):
        raise RuntimeError('Current customer must confirm the original size and wrong US5 received')
    saved = [l for l in after.get('lineItems', {}).get('nodes', []) if l.get('currentQuantity')]
    live = [l for l in order['line_items'] if l.get('current_quantity', l.get('quantity', 0))]
    if (len(saved) != 1 or len(live) != 1
            or saved[0].get('variant', {}).get('id') != target['id']
            or saved[0].get('sku') != target['sku'] or saved[0].get('currentQuantity') != 1
            or live[0].get('id') != saved[0].get('id') or live[0].get('sku') != target['sku']
            or sizes(live[0].get('variant_title')) != (4, 5)
            or live[0].get('current_quantity') != 1 or live[0].get('unfulfilled_quantity') != 0
            or not any(l.get('id') == old['id'] and l.get('current_quantity') == 0
                       and l.get('sku') == old['sku'] for l in order['line_items'])
            or not any(f.get('status') == 'SUCCESS' and f.get('line_allocations_complete') is True
                       and any(l.get('line_item_id') == live[0]['id'] and l.get('quantity') == 1
                               for l in f.get('line_allocations', [])) for f in order.get('fulfillments', []))):
        raise RuntimeError('Live fulfilled line no longer matches the exact wrong cron replacement')
    product = graphql('query($id:ID!){product(id:$id){variants(first:250){nodes{id title sku} pageInfo{hasNextPage}}}}',
                      {'id': PRODUCT})['product']
    candidates = [v for v in product['variants']['nodes']
                  if sizes(v['title']) == (intended - 1, intended) and v['sku'] == old['sku']]
    if product['variants']['pageInfo']['hasNextPage'] or len(candidates) != 1:
        raise RuntimeError('Original intended size must match one current canonical variant and SKU')
    return {'journal_sha256': hashlib.sha256(raw).hexdigest(), 'order_id': oid,
            'original_line_id': old['id'], 'wrong_line_id': live[0]['id'],
            'intended_variant_id': candidates[0]['id'], 'warehouse_size': f'US{intended}',
            'wrong_warehouse_size': 'US5', 'quantity': 1}
