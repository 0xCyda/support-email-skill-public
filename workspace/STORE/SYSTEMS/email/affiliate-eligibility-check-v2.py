#!/usr/bin/env python3
"""
__STORE_NAME__ Affiliate Campaign — Eligibility Check v2
Optimized: bulk-fetches Gmail sender addresses instead of per-customer lookups.

Criteria:
1. Order placed >30 days ago (fulfilled/shipped)
2. Has NEVER emailed __SUPPORT_EMAIL__
3. Order has NO partial or full refund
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

import sys
import json
import time
from datetime import datetime, timezone, timedelta
from urllib.request import Request, urlopen

from google.oauth2 import service_account
from googleapiclient.discovery import build

WORKSPACE    = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE      = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
CREDS_FILE   = f'{WORKSPACE}/STORE/API/shopify/.shopify-credentials'
IMPERSONATE  = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES       = ['https://mail.google.com/']


def get_gmail_service():
    creds = _public_support.gmail_credentials(scopes=SCOPES)
    return build('gmail', 'v1', credentials=creds)


def get_all_inbound_senders(gmail):
    """Bulk-fetch all unique sender emails from the Gmail inbox."""
    senders = set()
    page_token = None
    page = 0
    
    while True:
        page += 1
        print(f"  Gmail page {page}...", flush=True)
        
        kwargs = {'userId': 'me', 'maxResults': 500, 'q': 'in:anywhere -from:me'}
        if page_token:
            kwargs['pageToken'] = page_token
        
        result = gmail.users().messages().list(**kwargs).execute()
        messages = result.get('messages', [])
        
        if not messages:
            break
        
        # Batch get message headers (sender only)
        for i in range(0, len(messages), 50):
            batch_msgs = messages[i:i+50]
            for msg_meta in batch_msgs:
                try:
                    msg = gmail.users().messages().get(
                        userId='me',
                        id=msg_meta['id'],
                        format='metadata',
                        metadataHeaders=['From']
                    ).execute()
                    headers = msg.get('payload', {}).get('headers', [])
                    for h in headers:
                        if h['name'].lower() == 'from':
                            # Extract email from "Name <email>" format
                            val = h['value']
                            if '<' in val:
                                email = val.split('<')[1].split('>')[0].strip().lower()
                            else:
                                email = val.strip().lower()
                            senders.add(email)
                except Exception as e:
                    pass
            time.sleep(0.3)
        
        page_token = result.get('nextPageToken')
        if not page_token:
            break
        
        print(f"    Unique senders so far: {len(senders)}", flush=True)
        time.sleep(0.2)
    
    return senders


def get_all_orders_older_than_30_days():
    with open(CREDS_FILE) as f:
        creds = json.load(f)
    shop, token = creds['storeUrl'], creds['accessToken']
    
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    customers = {}
    
    url = (
        f'https://{shop}/admin/api/2024-01/orders.json'
        f'?status=any&fulfillment_status=shipped'
        f'&created_at_max={cutoff}'
        f'&limit=250'
    )
    
    page = 0
    total_orders = 0
    
    while url:
        page += 1
        print(f"  Shopify page {page}...", flush=True)
        req = Request(url, headers={'X-Shopify-Access-Token': token})
        with urlopen(req) as res:
            data = json.loads(res.read())
            link_header = res.headers.get('Link', '')
        
        orders = data.get('orders', [])
        total_orders += len(orders)
        
        for order in orders:
            email = order.get('email', '').strip().lower()
            if not email:
                continue
            
            name = order.get('customer', {}).get('first_name', '') or ''
            has_refund = False
            
            if order.get('refunds'):
                has_refund = True
            if order.get('financial_status', '') in ('refunded', 'partially_refunded'):
                has_refund = True
            
            if email not in customers:
                customers[email] = {'name': name, 'order_count': 0, 'has_refund': False}
            
            customers[email]['order_count'] += 1
            if has_refund:
                customers[email]['has_refund'] = True
        
        url = None
        if 'rel="next"' in link_header:
            for part in link_header.split(','):
                if 'rel="next"' in part:
                    url = part.split('<')[1].split('>')[0]
        
        time.sleep(0.5)
    
    print(f"  Total orders: {total_orders}")
    return customers


def main():
    print("=" * 60)
    print(_public_support.expand("__STORE_NAME__ Affiliate Campaign — Eligibility Check"))
    print("=" * 60)
    
    # Step 1: Shopify orders
    print("\n[1/3] Fetching orders >30 days old from Shopify...")
    customers = get_all_orders_older_than_30_days()
    total = len(customers)
    print(f"  Found {total} unique customers")
    
    # Step 2: Exclude refunds
    print("\n[2/3] Filtering out refunded orders...")
    refunded = [e for e, c in customers.items() if c['has_refund']]
    no_refund = {e: c for e, c in customers.items() if not c['has_refund']}
    print(f"  Excluded: {len(refunded)} customers with refunds")
    print(f"  Remaining: {len(no_refund)} customers")
    
    # Step 3: Bulk Gmail sender check
    print("\n[3/3] Fetching all inbound email senders from Gmail...")
    gmail = get_gmail_service()
    inbound_senders = get_all_inbound_senders(gmail)
    print(f"  Found {len(inbound_senders)} unique inbound senders")
    
    # Cross-reference
    has_emailed = [e for e in no_refund if e in inbound_senders]
    eligible = {e: c for e, c in no_refund.items() if e not in inbound_senders}
    
    # Results
    print("\n" + "=" * 60)
    print("RESULTS")
    print("=" * 60)
    print(f"  Total customers (orders >30d):     {total}")
    print(f"  Excluded (refunds):                {len(refunded)}")
    print(f"  Excluded (emailed support):        {len(has_emailed)}")
    print(f"  ─────────────────────────────────")
    print(f"  ELIGIBLE TO RECEIVE EMAIL:         {len(eligible)}")
    print("=" * 60)
    
    # Save eligible list
    eligible_list = sorted(
        [{'email': e, 'name': c['name'], 'orders': c['order_count']} for e, c in eligible.items()],
        key=lambda x: x['email']
    )
    
    output_file = f'{WORKSPACE}/STORE/SYSTEMS/email/affiliate-eligible-customers.json'
    with open(output_file, 'w') as f:
        json.dump({
            'generated': datetime.now(timezone.utc).isoformat(),
            'criteria': {
                'orders_older_than_days': 30,
                'exclude_refunds': True,
                'exclude_emailed_support': True
            },
            'total_customers': total,
            'excluded_refunds': len(refunded),
            'excluded_emailed': len(has_emailed),
            'eligible_count': len(eligible),
            'customers': eligible_list
        }, f, indent=2)
    
    print(f"\nEligible list saved: {output_file}")
    return 0


if __name__ == '__main__':
    sys.exit(main())
