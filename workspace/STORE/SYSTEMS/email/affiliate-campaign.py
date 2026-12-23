#!/usr/bin/env python3
"""
__STORE_NAME__ Affiliate Program Campaign Email
Sends affiliate referral program invitation to eligible past customers.

AUTHORIZED: Dedicated cron email job — approved by Owner (2026-03-13).
Per AGENTS.md: Only dedicated cron jobs may send emails from __SUPPORT_EMAIL__.

Eligibility criteria:
  1. Order placed >30 days ago (fulfilled/shipped)
  2. Has NEVER emailed __SUPPORT_EMAIL__
  3. Order has NO partial or full refund
  4. Has not already been sent this campaign email (state tracking)

Usage:
  python3 affiliate-campaign.py --test owner@example.com   # Test send
  python3 affiliate-campaign.py --from-list FILE.json           # Send from pre-vetted list
  python3 affiliate-campaign.py --dry-run                       # Preview, no sends
  python3 affiliate-campaign.py                                 # Full run (fetch + filter + send)
  python3 affiliate-campaign.py --json                          # JSON output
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
import base64
import argparse
import os
import time
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from urllib.request import Request, urlopen

from google.oauth2 import service_account
from googleapiclient.discovery import build

# ── Config ────────────────────────────────────────────────────────────────────
WORKSPACE    = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE      = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
CREDS_FILE   = f'{WORKSPACE}/STORE/API/shopify/.shopify-credentials'
STATE_FILE   = f'{WORKSPACE}/STORE/SYSTEMS/email/affiliate-campaign-sent.json'
IMPERSONATE  = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES       = ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.send']

SIGNATURE_HTML = """<div><span style="font-size:x-small;color:rgb(34,34,34)"><img width="420" height="165" src="https://example.com/signature.png"><br></span></div><div><div style="margin:0px;min-width:0px;padding:0px 0px 20px;width:auto;font-family:&quot;Google Sans&quot;,Roboto,RobotoDraft,Helvetica,Arial,sans-serif;font-size:medium;color:rgb(34,34,34)"><div style="margin:8px 0px 0px;padding:0px;overflow-x:hidden"><table cellpadding="0" cellspacing="0" width="640" style="font-size:14px;font-family:roboto,serif;color:rgb(0,0,0)"><tbody><tr><td><p><font size="1">This email and any attachments are intended only for the recipient. The contents are confidential and may be privileged or protected by copyright. If you are not the intended recipient, notify the sender, delete the email, and do not use or disclose it. Personal information is handled under our Privacy Policy on our website. We accept no liability for damage caused by viruses, interference, interception, corruption, or unauthorised access. Liability is limited under a scheme approved by Professional Standards Legislation.</font></p></td></tr></tbody></table></div></div></div>"""

REGISTER_URL = "https://af.uppromote.com/your-store/register"
EMAIL_SUBJECT = _public_support.expand("Share __STORE_NAME__. Earn $$. No Catch.")


# ── Email template ────────────────────────────────────────────────────────────
def build_email_body():
    plain = _public_support.expand(f"""Hi,

Quick one.

A lot of customers have been telling their mates about __STORE_NAME__ after trying the insoles at work. So we decided to make it worth your while.

We've launched a simple referral program.
If someone buys through your link, you earn 25% commission.

No catches. No complicated setup.

You just sign up, get your personal link, and share it with anyone you think could benefit. Friends, family, workmates, anyone who spends long hours on their feet.

If they grab a pair, you get paid.

If you want to join, you can register here:
{REGISTER_URL}

If you already recommend us to people, you might as well get rewarded for it!

Kind Regards,""")

    html = _public_support.expand(f"""<div dir="ltr"><div>
<p>Hi,</p>
<p>Quick one.</p>
<p>A lot of customers have been telling their mates about __STORE_NAME__ after trying the insoles at work. So we decided to make it worth your while.</p>
<p>We've launched a simple referral program.<br>If someone buys through your link, you earn <b>25% commission</b>.</p>
<p>No catches. No complicated setup.</p>
<p>You just sign up, get your personal link, and share it with anyone you think could benefit. Friends, family, workmates, anyone who spends long hours on their feet.</p>
<p>If they grab a pair, you get paid.</p>
<p>If you want to join, you can register here:<br><a href="{REGISTER_URL}">{REGISTER_URL}</a></p>
<p>If you already recommend us to people, you might as well get rewarded for it!</p>
<p>Kind Regards,</p>
<br>{SIGNATURE_HTML}
</div></div>""")

    return plain, html


# ── Gmail ─────────────────────────────────────────────────────────────────────
def get_gmail_service():
    creds = _public_support.gmail_credentials(scopes=SCOPES)
    return build('gmail', 'v1', credentials=creds)


def send_email(service, to_email, to_name=None):
    plain, html = build_email_body()
    msg = MIMEMultipart('alternative')
    msg['From'] = formataddr((_public_support.expand('__STORE_NAME__'), IMPERSONATE))
    msg['To'] = formataddr((to_name or '', to_email)) if to_name else to_email
    msg['Subject'] = EMAIL_SUBJECT
    msg.attach(MIMEText(plain, 'plain'))
    msg.attach(MIMEText(html, 'html'))
    raw = base64.urlsafe_b64encode(msg.as_bytes()).decode('utf-8')
    return service.users().messages().send(userId='me', body={'raw': raw}).execute()


def get_all_inbound_senders(gmail):
    """Bulk-fetch unique sender emails from Gmail inbox."""
    senders = set()
    page_token = None
    page = 0
    while True:
        page += 1
        kwargs = {'userId': 'me', 'maxResults': 500, 'q': 'in:anywhere -from:me'}
        if page_token:
            kwargs['pageToken'] = page_token
        result = gmail.users().messages().list(**kwargs).execute()
        messages = result.get('messages', [])
        if not messages:
            break
        for msg_meta in messages:
            try:
                msg = gmail.users().messages().get(
                    userId='me', id=msg_meta['id'],
                    format='metadata', metadataHeaders=['From']
                ).execute()
                for h in msg.get('payload', {}).get('headers', []):
                    if h['name'].lower() == 'from':
                        val = h['value']
                        email = val.split('<')[1].split('>')[0].strip().lower() if '<' in val else val.strip().lower()
                        senders.add(email)
            except Exception:
                pass
            time.sleep(0.05)
        page_token = result.get('nextPageToken')
        if not page_token:
            break
        time.sleep(0.2)
    return senders


# ── Shopify ───────────────────────────────────────────────────────────────────
def get_eligible_customers():
    """Fetch customers with shipped orders >30 days, no refunds."""
    with open(CREDS_FILE) as f:
        creds = json.load(f)
    shop, token = creds['storeUrl'], creds['accessToken']
    cutoff = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    customers = {}

    url = (
        f'https://{shop}/admin/api/2024-01/orders.json'
        f'?status=any&fulfillment_status=shipped'
        f'&created_at_max={cutoff}&limit=250'
    )
    while url:
        req = Request(url, headers={'X-Shopify-Access-Token': token})
        with urlopen(req) as res:
            data = json.loads(res.read())
            link_header = res.headers.get('Link', '')
        for order in data.get('orders', []):
            email = order.get('email', '').strip().lower()
            if not email:
                continue
            name = order.get('customer', {}).get('first_name', '') or ''
            has_refund = bool(order.get('refunds')) or order.get('financial_status', '') in ('refunded', 'partially_refunded')
            if email not in customers:
                customers[email] = {'name': name, 'has_refund': False}
            if has_refund:
                customers[email]['has_refund'] = True
        url = None
        if 'rel="next"' in link_header:
            for part in link_header.split(','):
                if 'rel="next"' in part:
                    url = part.split('<')[1].split('>')[0]
        time.sleep(0.5)

    return {e: c for e, c in customers.items() if not c['has_refund']}


# ── State ─────────────────────────────────────────────────────────────────────
def load_state():
    if not os.path.exists(STATE_FILE):
        return {'sent': {}, 'runs': []}
    with open(STATE_FILE) as f:
        return json.load(f)

def save_state(state):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    with open(STATE_FILE, 'w') as f:
        json.dump(state, f, indent=2)


# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description=_public_support.expand('__STORE_NAME__ Affiliate Campaign'))
    parser.add_argument('--test', help='Send test email to this address')
    parser.add_argument('--from-list', help='Send from pre-vetted JSON list')
    parser.add_argument('--limit', type=int, help='Send at most this many eligible recipients')
    parser.add_argument('--dry-run', action='store_true', help='Preview only')
    parser.add_argument('--json', action='store_true', help='JSON output')
    args = parser.parse_args()

    results = {'sent': 0, 'skipped': 0, 'errors': 0, 'details': []}

    if args.test:
        print(f"Sending test email to {args.test}...")
        service = get_gmail_service()
        try:
            result = send_email(service, args.test, 'Test')
            print(f"Sent! Message ID: {result.get('id', 'unknown')}")
            results['sent'] = 1
        except Exception as e:
            print(f"Error: {e}", file=sys.stderr)
            results['errors'] = 1
        if args.json:
            print(json.dumps(results, indent=2))
        return 0 if results['errors'] == 0 else 1

    state = load_state()

    # Get eligible customers
    if args.from_list:
        print(f"Loading pre-vetted list from {args.from_list}...")
        with open(args.from_list) as f:
            data = json.load(f)
        recipients = {c['email']: c.get('name', '') for c in data['customers']}
    else:
        print("Fetching eligible customers from Shopify...")
        shopify_customers = get_eligible_customers()
        print(f"  {len(shopify_customers)} customers (no refunds, orders >30d)")

        print("Fetching Gmail inbound senders...")
        gmail = get_gmail_service()
        inbound = get_all_inbound_senders(gmail)
        print(f"  {len(inbound)} unique senders found")

        recipients = {e: c['name'] for e, c in shopify_customers.items() if e not in inbound}
        print(f"  {len(recipients)} eligible after Gmail exclusion")

    # Exclude already sent
    unsent = {e: n for e, n in recipients.items() if e not in state['sent']}
    print(f"  {len(unsent)} to send ({len(recipients) - len(unsent)} already sent)")
    if args.limit is not None:
        if args.limit < 1:
            parser.error('--limit must be at least 1')
        unsent = dict(list(unsent.items())[:args.limit])
        print(f"  Limited to {len(unsent)} recipients for this run")

    if args.dry_run:
        print(f"\n--- DRY RUN ({len(unsent)} would be sent) ---")
        for email in sorted(unsent):
            print(f"  {unsent[email] or '(no name)'} <{email}>")
        if args.json:
            print(json.dumps({'eligible': len(unsent), 'mode': 'dry_run'}, indent=2))
        return 0

    # Send
    service = get_gmail_service()
    total = len(unsent)
    print(f"\nSending to {total} customers...")

    for i, (email, name) in enumerate(unsent.items(), 1):
        retries = 0
        max_retries = 5
        while retries <= max_retries:
            try:
                result = send_email(service, email, name)
                msg_id = result.get('id', 'unknown')
                state['sent'][email] = {
                    'sent_at': datetime.now(timezone.utc).isoformat(),
                    'msg_id': msg_id
                }
                results['sent'] += 1
                save_state(state)
                if i % 50 == 0 or i == total:
                    print(f"  Progress: {i}/{total} sent", flush=True)
                break
            except Exception as e:
                if '429' in str(e) or 'rateLimitExceeded' in str(e):
                    retries += 1
                    wait = min(30 * (2 ** retries), 300)  # 60s, 120s, 240s, 300s, 300s
                    print(f"  Rate limited on {email}, waiting {wait}s (retry {retries}/{max_retries})...", flush=True)
                    time.sleep(wait)
                else:
                    results['errors'] += 1
                    print(f"  Error ({email}): {e}", file=sys.stderr)
                    break
        else:
            results['errors'] += 1
            print(f"  Failed after {max_retries} retries: {email}", file=sys.stderr)

        time.sleep(1.5)  # Rate limit: ~1 every 1.5s (~40/min, safe for Gmail)

    state['runs'].append({
        'timestamp': datetime.now(timezone.utc).isoformat(),
        'sent': results['sent'],
        'errors': results['errors']
    })
    save_state(state)

    print(f"\nDone! Sent: {results['sent']}, Errors: {results['errors']}")

    if args.json:
        print(json.dumps(results, indent=2))

    return 0 if results['errors'] == 0 else 1


if __name__ == '__main__':
    sys.exit(main())
