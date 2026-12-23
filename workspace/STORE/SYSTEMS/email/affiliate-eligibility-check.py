#!/usr/bin/env python3
"""
__STORE_NAME__ Affiliate Campaign — Eligibility Check
Finds customers eligible for the affiliate referral email.

Criteria:
1. Order placed >30 days ago (fulfilled/shipped)
2. Has NEVER emailed __SUPPORT_EMAIL__
3. Order has NO partial or full refund

Output: Eligible count + breakdown of exclusions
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
from urllib.error import HTTPError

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


def get_shopify_creds():
    with open(CREDS_FILE) as f:
        creds = json.load(f)
    return creds['storeUrl'], creds['accessToken']


def shopify_get(shop, token, endpoint):
    url = f'https://{shop}/admin/api/2024-01/{endpoint}'
    req = Request(url, headers={'X-Shopify-Access-Token': token})
    with urlopen(req) as res:
        return json.loads(res.read())


def get_all_orders_older_than_30_days(shop, token):
    """Fetch all orders with fulfillment, created >30 days ago."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    customers = {}  # email -> {name, order_ids, has_refund}
    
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
        print(f"  Fetching orders page {page}...", flush=True)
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
            order_id = order.get('id')
            
            # Check for refunds
            refunds = order.get('refunds', [])
            has_refund = len(refunds) > 0
            
            # Check financial status for refund indicators
            fin_status = order.get('financial_status', '')
            if fin_status in ('refunded', 'partially_refunded'):
                has_refund = True
            
            if email not in customers:
                customers[email] = {
                    'name': name,
                    'order_ids': [],
                    'has_refund': False
                }
            
            customers[email]['order_ids'].append(order_id)
            if has_refund:
                customers[email]['has_refund'] = True
        
        # Pagination
        url = None
        if 'rel="next"' in link_header:
            for part in link_header.split(','):
                if 'rel="next"' in part:
                    url = part.split('<')[1].split('>')[0]
        
        time.sleep(0.5)  # Rate limit safety
    
    print(f"  Total orders fetched: {total_orders}")
    return customers


def check_has_emailed(gmail_service, email):
    """Check if this customer has ever sent an email to __SUPPORT_EMAIL__."""
    try:
        result = gmail_service.users().messages().list(
            userId='me',
            q=f'from:{email}',
            maxResults=1
        ).execute()
        return result.get('resultSizeEstimate', 0) > 0
    except Exception as e:
        print(f"    Gmail check error for {email}: {e}", file=sys.stderr)
        return False  # On error, don't exclude (conservative)


def main():
    print("=" * 60)
    print(_public_support.expand("__STORE_NAME__ Affiliate Campaign — Eligibility Check"))
    print("=" * 60)
    
    shop, token = get_shopify_creds()
    
    # Step 1: Get all customers with orders >30 days old
    print("\n[1/3] Fetching orders >30 days old from Shopify...")
    customers = get_all_orders_older_than_30_days(shop, token)
    total = len(customers)
    print(f"  Found {total} unique customers with shipped orders >30 days old")
    
    # Step 2: Exclude refunded orders
    print("\n[2/3] Filtering out refunded orders...")
    refunded = {e: c for e, c in customers.items() if c['has_refund']}
    no_refund = {e: c for e, c in customers.items() if not c['has_refund']}
    print(f"  Excluded: {len(refunded)} customers with refunds")
    print(f"  Remaining: {len(no_refund)} customers")
    
    # Step 3: Check Gmail for prior contact
    print("\n[3/3] Checking Gmail for customers who have emailed us...")
    gmail = get_gmail_service()
    
    has_emailed = []
    eligible = {}
    checked = 0
    
    for email, info in no_refund.items():
        checked += 1
        if checked % 25 == 0:
            print(f"  Checked {checked}/{len(no_refund)}...", flush=True)
        
        if check_has_emailed(gmail, email):
            has_emailed.append(email)
        else:
            eligible[email] = info
        
        time.sleep(0.2)  # Gmail rate limit safety
    
    # Results
    print("\n" + "=" * 60)
    print("RESULTS")
    print("=" * 60)
    print(f"  Total customers (orders >30 days): {total}")
    print(f"  Excluded (refunds):                {len(refunded)}")
    print(f"  Excluded (emailed support):        {len(has_emailed)}")
    print(f"  ─────────────────────────────────")
    print(f"  ELIGIBLE TO RECEIVE EMAIL:         {len(eligible)}")
    print("=" * 60)
    
    # Save eligible list for the campaign script
    eligible_list = [
        {'email': e, 'name': info['name'], 'orders': len(info['order_ids'])}
        for e, info in eligible.items()
    ]
    
    output_file = f'{WORKSPACE}/STORE/SYSTEMS/email/affiliate-eligible-customers.json'
    with open(output_file, 'w') as f:
        json.dump({
            'generated': datetime.now(timezone.utc).isoformat(),
            'total_customers': total,
            'excluded_refunds': len(refunded),
            'excluded_emailed': len(has_emailed),
            'eligible_count': len(eligible),
            'customers': eligible_list
        }, f, indent=2)
    
    print(f"\nEligible list saved to: {output_file}")
    
    return 0


if __name__ == '__main__':
    sys.exit(main())
