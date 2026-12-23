"""Bind a reviewed wrong-size selection finding to its original email PDF.

The support agent compares the customer's claim and amendment history. This
guard checks exact identities, saved evidence and attachment bytes, not intent.
"""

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
import re

from support_shopify import order_by_id


def enforce(payload, attachments, *, safe_attachment, order_matches):
    review = payload.get('size_selection_evidence')
    if review is None:
        return attachments
    if not isinstance(review, dict) or any(review.get(key) is not True for key in (
        'customer_claim_differs', 'amendments_checked', 'no_superseding_amendment',
        'confirmation_matches_order',
    )):
        raise RuntimeError('Size-selection evidence requires a reviewed claim comparison and cleared amendment history')
    if not review.get('pdf') or not review.get('order_id') or not review.get('order_updated_at'):
        raise RuntimeError('Size-selection evidence requires the original order confirmation PDF and fresh order snapshot')
    pdf = safe_attachment(review['pdf'])
    if pdf.suffix.lower() != '.pdf':
        raise RuntimeError('Original order confirmation must be a PDF')
    manifest_path = pdf.with_suffix('.json')
    try:
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError):
        raise RuntimeError('Original order confirmation provenance is missing or unreadable') from None
    if (manifest.get('version') != 1 or manifest.get('kind') != 'order'
            or manifest.get('source') != 'Shopify order timeline stored sent-email preview (unmodified iframe srcdoc)'
            or not re.fullmatch(r'[a-f0-9]{64}', str(manifest.get('source_html_sha256', '')))
            or manifest.get('source_text_coverage_verified') is not True
            or manifest.get('visual_review_required') is not False
            or not manifest.get('visual_review')):
        raise RuntimeError('Original order confirmation must pass source, text and visual review before attachment')
    if safe_attachment(manifest.get('pdf', '')) != pdf:
        raise RuntimeError('Original order confirmation path does not match its provenance')
    data = pdf.read_bytes()
    if (not data.startswith(b'%PDF-') or len(data) != manifest.get('pdf_bytes')
            or hashlib.sha256(data).hexdigest() != manifest.get('pdf_sha256')):
        raise RuntimeError('Original order confirmation PDF changed after verification')
    order = order_by_id(review['order_id'])
    if (order.get('id') != review['order_id'] or order.get('id') != manifest.get('shopify_order_id')
            or order.get('name') != manifest.get('order') or not order_matches(order)):
        raise RuntimeError('Original order confirmation does not match the verified customer order')
    if order.get('updatedAt') != review['order_updated_at']:
        raise RuntimeError('Order changed after size-selection review; recheck sizes and amendments')
    selected = [safe_attachment(value) for value in attachments]
    if manifest_path in selected:
        raise RuntimeError('Attach the customer PDF only, not its internal provenance manifest')
    return attachments if pdf in selected else [*attachments, str(pdf)]
