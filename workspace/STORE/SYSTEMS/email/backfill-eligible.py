#!/usr/bin/env python3
"""
Find all eligible review email recipients:
- Shopify orders Jan 1 to Feb 18, 2026
- Fulfilled & shipped
- Not refunded/partially refunded
- Not already emailed (check state file + Gmail Sent)
- Has an email address

Outputs a count + saves eligible list to JSON.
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
import argparse
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen
from urllib.parse import urlencode
from email.utils import parseaddr
from google.oauth2 import service_account
from googleapiclient.discovery import build

WORKSPACE = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
CREDS_FILE = f'{WORKSPACE}/STORE/API/shopify/.shopify-credentials'
STATE_FILE = f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-sent.json'
IMPERSONATE = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES = ['https://www.googleapis.com/auth/gmail.readonly']

parser = argparse.ArgumentParser()
parser.add_argument('--start-date', default='2026-01-01T00:00:00+00:00')
parser.add_argument('--end-date', default='2026-02-18T23:59:59+00:00')
parser.add_argument('--min-order', type=int)
parser.add_argument('--max-order', type=int)
parser.add_argument('--output', default=f'{WORKSPACE}/STORE/SYSTEMS/email/backfill-eligible-list.json')
args = parser.parse_args()

START_DATE = args.start_date
END_DATE = args.end_date

print("=== Backfill Eligible Recipients ===", flush=True)
print(f"Range: {START_DATE} to {END_DATE}\n", flush=True)

# ── Step 1: Shopify orders ───────────────────────────────────────────────────
with open(CREDS_FILE) as f:
    creds = json.load(f)
shop = creds['storeUrl']
token = creds['accessToken']

print("Step 1: Pulling Shopify orders...", flush=True)
all_orders = []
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
    with urlopen(req, timeout=30) as res:
        data = json.loads(res.read())
        link_header = res.headers.get('Link', '')

    orders = data.get('orders', [])
    all_orders.extend(orders)
    print(f"  Page {page}: {len(orders)} orders (total: {len(all_orders)})", flush=True)

    url = None
    if link_header:
        for part in link_header.split(','):
            part = part.strip()
            if 'rel="next"' in part:
                url = part.split(';')[0].strip().strip('<>')

print(f"Total Shopify orders: {len(all_orders)}\n", flush=True)

# ── Step 2: Filter out refunded, no-email ────────────────────────────────────
candidates = {}
no_email = 0
refunded = 0

for order in all_orders:
    oid = str(order['id'])
    email = (order.get('email') or '').lower().strip()
    order_num = order.get('order_number')

    if args.min_order is not None and order_num < args.min_order:
        continue
    if args.max_order is not None and order_num > args.max_order:
        continue
    
    if not email:
        no_email += 1
        continue
    
    fin = order.get('financial_status', '')
    if fin in ('refunded', 'partially_refunded'):
        refunded += 1
        continue
    
    fulfilled_at = None
    if order.get('fulfillments'):
        fulfilled_at = order['fulfillments'][0].get('created_at', '')
    cust = order.get('customer', {})
    name = f"{cust.get('first_name', '')} {cust.get('last_name', '')}".strip()
    
    # Dedupe by email (keep earliest order)
    if email not in candidates or order_num < candidates[email]['order_number']:
        candidates[email] = {
            'email': email,
            'order_number': order_num,
            'order_id': oid,
            'name': name,
            'financial_status': fin,
            'fulfilled_at': fulfilled_at,
        }

print(f"No email: {no_email}", flush=True)
print(f"Refunded: {refunded}", flush=True)
print(f"Unique candidate emails: {len(candidates)}\n", flush=True)

# ── Step 3: Remove already-emailed (state file) ─────────────────────────────
print("Step 2: Checking state file...", flush=True)
with open(STATE_FILE) as f:
    state_raw = json.load(f)
state_sent = state_raw.get('sent', state_raw)

state_emails = set()
for oid, info in state_sent.items():
    e = (info.get('email') or '').lower().strip()
    if e and not e.startswith('email_'):
        state_emails.add(e)

before_state = len(candidates)
candidates = {e: info for e, info in candidates.items() if e not in state_emails}
print(f"Removed {before_state - len(candidates)} already in state file", flush=True)
print(f"Remaining: {len(candidates)}\n", flush=True)

# ── Step 4: Remove already-emailed (Gmail Sent) ─────────────────────────────
print("Step 3: Checking Gmail Sent folder...", flush=True)
sa_creds = _public_support.gmail_credentials(scopes=SCOPES)
gmail = build('gmail', 'v1', credentials=sa_creds)

def batches(items, size=25):
    for index in range(0, len(items), size):
        yield items[index:index + size]

def matching_addresses(query, header_name):
    addresses = set()
    page_token = None
    while True:
        params = {'userId': 'me', 'q': query, 'maxResults': 500}
        if page_token:
            params['pageToken'] = page_token
        result = gmail.users().messages().list(**params).execute()
        for m in result.get('messages', []):
            msg = gmail.users().messages().get(
                userId='me', id=m['id'], format='metadata',
                metadataHeaders=[header_name]
            ).execute()
            headers = {h['name'].lower(): h['value'] for h in msg['payload']['headers']}
            addr = parseaddr(headers.get(header_name.lower(), ''))[1].lower().strip()
            if addr:
                addresses.add(addr)
        page_token = result.get('nextPageToken')
        if not page_token:
            break
    return addresses

# Query only this range's candidates in Gmail batches. Fetching the entire Sent
# history was slow enough to make a safety check impractical for a large range.
gmail_recipients = set()
candidate_emails = list(candidates)
for group in batches(candidate_emails):
    recipients_query = ' '.join(f'to:{email}' for email in group)
    query = _public_support.expand(f'in:sent after:2025/12/31 {{subject:"__STORE_NAME__ - How are your feet" subject:"How did we do"}} {{{recipients_query}}}')
    gmail_recipients.update(matching_addresses(query, 'To'))

print(f"Gmail Sent review recipients: {len(gmail_recipients)}", flush=True)

before_gmail = len(candidates)
candidates = {e: info for e, info in candidates.items() if e not in gmail_recipients}
print(f"Removed {before_gmail - len(candidates)} already in Gmail Sent", flush=True)
print(f"Remaining: {len(candidates)}\n", flush=True)

# ── Step 5: Check who contacted support ──────────────────────────────────────
print("Step 4: Checking who contacted support...", flush=True)
candidate_emails = list(candidates)
support_senders = set()
for group in batches(candidate_emails):
    senders_query = ' '.join(f'from:{email}' for email in group)
    support_senders.update(matching_addresses(f'{{{senders_query}}}', 'From'))

contacted_support = [info for email, info in candidates.items() if email in support_senders]
eligible = {email: info for email, info in candidates.items() if email not in support_senders}

print(f"\nContacted support: {len(contacted_support)}", flush=True)
print(f"ELIGIBLE TO SEND: {len(eligible)}\n", flush=True)

# ── Results ──────────────────────────────────────────────────────────────────
print("=" * 60, flush=True)
print("FINAL RESULTS", flush=True)
print("=" * 60, flush=True)
print(f"Shopify orders (Jan 1 - Feb 18, fulfilled): {len(all_orders)}", flush=True)
print(f"  No email: {no_email}", flush=True)
print(f"  Refunded: {refunded}", flush=True)
print(f"  Already emailed (state): {before_state - before_gmail + (before_gmail - len(candidates) - len(contacted_support) - len(eligible))}", flush=True)
print(f"  Already emailed (Gmail): {before_gmail - len(candidates) - len(contacted_support) - len(eligible)}", flush=True)
print(f"  Contacted support: {len(contacted_support)}", flush=True)
print(f"  ELIGIBLE: {len(eligible)}", flush=True)

# Sort by order number
eligible_list = sorted(eligible.values(), key=lambda x: x.get('order_number', 0))

print(f"\n--- Eligible Recipients ({len(eligible_list)}) ---", flush=True)
for i, info in enumerate(eligible_list[:30], 1):
    ful = (info.get('fulfilled_at') or '?')[:10]
    print(f"  {i}. #{info['order_number']} | {info['email']} | {info['name']} | fulfilled: {ful}", flush=True)
if len(eligible_list) > 30:
    print(f"  ... and {len(eligible_list) - 30} more", flush=True)

# Save
out_path = args.output
with open(out_path, 'w') as f:
    json.dump({
        'generated': datetime.now(timezone.utc).isoformat(),
        'date_range': {'start': START_DATE, 'end': END_DATE},
        'total_eligible': len(eligible_list),
        'contacted_support': len(contacted_support),
        'customers': eligible_list,
    }, f, indent=2)
print(f"\nSaved to: {out_path}", flush=True)
