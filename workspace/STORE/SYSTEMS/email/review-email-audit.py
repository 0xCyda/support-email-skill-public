#!/usr/bin/env python3
"""
Audit: Cross-reference Shopify customers (Jan 1 - 30 days ago) against
Gmail Sent folder to verify review emails were actually delivered.

Usage:
  python3 review-email-audit.py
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

import json
import os
import sys
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode, urlparse, parse_qs
from google.oauth2 import service_account
from googleapiclient.discovery import build

WORKSPACE = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
CREDS_FILE = f'{WORKSPACE}/STORE/API/shopify/.shopify-credentials'
STATE_FILE = f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-sent.json'
IMPERSONATE = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES = ['https://mail.google.com/']

now = datetime.now(timezone.utc)
cutoff = now - timedelta(days=30)
START_DATE = '2026-01-01T00:00:00+00:00'
END_DATE = cutoff.isoformat()

print(f"=== Review Email Audit ===", flush=True)
print(f"Shopify orders: Jan 1, 2026 to {cutoff.strftime('%b %d, %Y')}", flush=True)
print(f"Checking Gmail Sent folder for matching review emails\n", flush=True)

# ── Shopify ──────────────────────────────────────────────────────────────────
with open(CREDS_FILE) as f:
    creds = json.load(f)
shop = creds['storeUrl']
token = creds['accessToken']

print("Step 1: Fetching Shopify orders...", flush=True)
all_orders = []
# Use link-based cursor pagination
base_url = f'https://{shop}/admin/api/2024-01/orders.json'
params = {
    'status': 'any',
    'fulfillment_status': 'shipped',
    'created_at_min': START_DATE,
    'created_at_max': END_DATE,
    'limit': '250',
    'fields': 'id,email,order_number,fulfillments,customer,financial_status'
}
url = f'{base_url}?{urlencode(params)}'
page = 0

while url:
    page += 1
    req = Request(url, headers={'X-Shopify-Access-Token': token})
    try:
        with urlopen(req, timeout=30) as res:
            data = json.loads(res.read())
            link_header = res.headers.get('Link', '')
    except Exception as e:
        print(f"Shopify error on page {page}: {e}", flush=True)
        break

    orders = data.get('orders', [])
    all_orders.extend(orders)
    print(f"  Page {page}: {len(orders)} orders (total: {len(all_orders)})", flush=True)

    # Parse next page URL from Link header
    url = None
    if link_header:
        for part in link_header.split(','):
            part = part.strip()
            if 'rel="next"' in part:
                url = part.split(';')[0].strip().strip('<>')

print(f"\nTotal Shopify orders: {len(all_orders)}", flush=True)

# Build customer map
shopify_map = {}
for order in all_orders:
    oid = str(order['id'])
    email = (order.get('email') or '').lower().strip()
    order_num = order.get('order_number')
    fin = order.get('financial_status', '')
    fulfilled_at = None
    if order.get('fulfillments'):
        fulfilled_at = order['fulfillments'][0].get('created_at', '')
    cust = order.get('customer', {})
    name = f"{cust.get('first_name', '')} {cust.get('last_name', '')}".strip()

    shopify_map[oid] = {
        'email': email,
        'order_number': order_num,
        'name': name,
        'financial_status': fin,
        'fulfilled_at': fulfilled_at,
    }

unique_emails = set(c['email'] for c in shopify_map.values() if c['email'])
print(f"Unique emails: {len(unique_emails)}", flush=True)

# ── Gmail ────────────────────────────────────────────────────────────────────
print("\nStep 2: Searching Gmail Sent for review emails...", flush=True)

sa_creds = _public_support.gmail_credentials(scopes=SCOPES)
gmail = build('gmail', 'v1', credentials=sa_creds)

# Search for our review email subjects in Sent
query = 'in:sent (subject:"How are your feet holding up" OR subject:"How did we do") after:2025/12/31'
gmail_sent_to = set()
gmail_details = {}  # email -> date

page_token = None
msg_count = 0

while True:
    params = {'userId': 'me', 'q': query, 'maxResults': 500}
    if page_token:
        params['pageToken'] = page_token
    result = gmail.users().messages().list(**params).execute()
    messages = result.get('messages', [])
    
    for msg_meta in messages:
        msg_count += 1
        if msg_count % 50 == 0:
            print(f"  Processing Gmail message {msg_count}...", flush=True)
        
        msg = gmail.users().messages().get(
            userId='me', id=msg_meta['id'], format='metadata',
            metadataHeaders=['To', 'Date']
        ).execute()
        
        headers = {h['name']: h['value'] for h in msg['payload']['headers']}
        to_raw = headers.get('To', '').lower()
        date_str = headers.get('Date', '')
        
        # Extract email from "Name <email>" or plain email
        if '<' in to_raw:
            to_addr = to_raw.split('<')[1].split('>')[0].strip()
        else:
            to_addr = to_raw.strip()
        
        if to_addr:
            gmail_sent_to.add(to_addr)
            gmail_details[to_addr] = date_str
    
    page_token = result.get('nextPageToken')
    if not page_token:
        break

print(f"Total review emails found in Gmail Sent: {msg_count}", flush=True)
print(f"Unique recipient addresses: {len(gmail_sent_to)}", flush=True)

# ── Load state file ──────────────────────────────────────────────────────────
with open(STATE_FILE) as f:
    state_raw = json.load(f)
state_sent = state_raw.get('sent', state_raw)

# ── Cross-reference ──────────────────────────────────────────────────────────
print("\nStep 3: Cross-referencing...\n", flush=True)

matched = []
missing = []
refunded = []
no_email_orders = []

for oid, info in shopify_map.items():
    email = info['email']
    if not email:
        no_email_orders.append(info)
        continue
    if info['financial_status'] in ('refunded', 'partially_refunded'):
        refunded.append(info)
        continue
    if email in gmail_sent_to:
        matched.append(info)
    else:
        missing.append(info)

# Ghost sends: state says sent but Gmail has no record
ghost_sends = []
for oid, sent_info in state_sent.items():
    sent_email = (sent_info.get('email') or '').lower().strip()
    if sent_email and sent_email.startswith('email_'):
        continue  # skip placeholder entries
    if sent_email and sent_email not in gmail_sent_to:
        ghost_sends.append({
            'order_id': oid,
            'email': sent_email,
            'order_number': sent_info.get('order_number'),
            'sent_at': sent_info.get('sent_at'),
        })

# ── Report ───────────────────────────────────────────────────────────────────
print("=" * 60, flush=True)
print("AUDIT RESULTS", flush=True)
print("=" * 60, flush=True)
eligible = len(all_orders) - len(no_email_orders) - len(refunded)
print(f"Total Shopify orders (fulfilled, Jan 1 - {cutoff.strftime('%b %d')}): {len(all_orders)}", flush=True)
print(f"  No email on order: {len(no_email_orders)}", flush=True)
print(f"  Refunded (skipped): {len(refunded)}", flush=True)
print(f"  Eligible for review email: {eligible}", flush=True)
print(f"", flush=True)
print(f"Review email CONFIRMED in Gmail Sent: {len(matched)}", flush=True)
print(f"Review email MISSING from Gmail Sent: {len(missing)}", flush=True)
print(f"State file 'ghost sends' (not in Gmail): {len(ghost_sends)}", flush=True)
print(f"", flush=True)
coverage = (len(matched) / eligible * 100) if eligible else 0
print(f"Coverage: {coverage:.1f}%", flush=True)

if missing:
    print(f"\n--- MISSING ({len(missing)} customers never got review email) ---", flush=True)
    # Sort by order number
    missing.sort(key=lambda x: x.get('order_number', 0))
    for i, info in enumerate(missing[:80], 1):
        ful = (info.get('fulfilled_at') or 'unknown')[:10]
        print(f"  {i}. #{info['order_number']} | {info['email']} | {info['name']} | fulfilled: {ful}", flush=True)
    if len(missing) > 80:
        print(f"  ... and {len(missing) - 80} more", flush=True)

if ghost_sends:
    print(f"\n--- GHOST SENDS ({len(ghost_sends)} in state file but NOT in Gmail Sent) ---", flush=True)
    for i, info in enumerate(ghost_sends[:30], 1):
        print(f"  {i}. #{info.get('order_number')} | {info['email']} | state says sent: {info.get('sent_at', '?')}", flush=True)
    if len(ghost_sends) > 30:
        print(f"  ... and {len(ghost_sends) - 30} more", flush=True)

# Save full report
report = {
    'audit_date': now.isoformat(),
    'date_range': {'start': START_DATE, 'end': END_DATE},
    'totals': {
        'shopify_orders': len(all_orders),
        'no_email': len(no_email_orders),
        'refunded': len(refunded),
        'eligible': eligible,
        'gmail_confirmed': len(matched),
        'missing': len(missing),
        'ghost_sends': len(ghost_sends),
        'coverage_pct': round(coverage, 1),
    },
    'missing_customers': missing[:200],
    'ghost_sends': ghost_sends[:100],
}
report_path = f'{WORKSPACE}/STORE/SYSTEMS/email/review-email-audit-report.json'
with open(report_path, 'w') as f:
    json.dump(report, f, indent=2)
print(f"\nFull report saved: {report_path}", flush=True)
