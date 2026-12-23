#!/usr/bin/env python3
"""
__STORE_NAME__ Post-Purchase Review Email
Sends a review request email 7 days after every required shipment is delivered.

AUTHORIZED: Dedicated cron email job — approved by Owner.
Per AGENTS.md: Only this dedicated cron may send emails from __SUPPORT_EMAIL__.

Usage:
  python3 post-purchase-review.py            # Run (send eligible emails)
  python3 post-purchase-review.py --dry-run  # Preview only, no sends
  python3 post-purchase-review.py --json     # Output detailed results as JSON (local inspection only)
  python3 post-purchase-review.py --summary-json  # Output privacy-safe counts for cron delivery
  python3 post-purchase-review.py --cron-summary  # Privacy-safe scheduler message, non-zero on errors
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
import re
import html as html_lib
import time
import review_delivery
from pathlib import Path
from urllib.parse import urlparse
import httplib2
from google_auth_httplib2 import AuthorizedHttp
from support_runtime import atomic_json, file_lock, send_verified
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from urllib.request import Request, urlopen
from urllib.error import HTTPError

from google.oauth2 import service_account
from googleapiclient.discovery import build

# ── Config ────────────────────────────────────────────────────────────────────
WORKSPACE    = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE      = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
CREDS_FILE   = f'{WORKSPACE}/STORE/API/shopify/.shopify-credentials'
STATE_FILE   = f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-sent.json'
IMPERSONATE  = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES       = ['https://www.googleapis.com/auth/gmail.readonly', 'https://www.googleapis.com/auth/gmail.send']
DAYS_AFTER   = 7

# ── Email template ────────────────────────────────────────────────────────────
EMAIL_SUBJECT = _public_support.expand('__STORE_NAME__ - How are your feet holding up?')

SIGNATURE_HTML = """<div><span style="font-size:x-small;color:rgb(34,34,34)"><img width="420" height="165" src="https://example.com/signature.png"><br></span></div><div><div style="margin:0px;min-width:0px;padding:0px 0px 20px;width:auto;font-family:&quot;Google Sans&quot;,Roboto,RobotoDraft,Helvetica,Arial,sans-serif;font-size:medium;color:rgb(34,34,34)"><div style="margin:8px 0px 0px;padding:0px;overflow-x:hidden"><table cellpadding="0" cellspacing="0" width="640" style="font-size:14px;font-family:roboto,serif;color:rgb(0,0,0)"><tbody><tr><td><p><font size="1">This email and any attachments are intended only for the recipient. The contents are confidential and may be privileged or protected by copyright. If you are not the intended recipient, notify the sender, delete the email, and do not use or disclose it. Personal information is handled under our Privacy Policy on our website. We accept no liability for damage caused by viruses, interference, interception, corruption, or unauthorised access. Liability is limited under a scheme approved by Professional Standards Legislation.</font></p></td></tr></tbody></table></div></div></div>"""

def build_email_body(first_name):
    if first_name:
        first_name = first_name.strip().capitalize()
        greeting_plain = f"Hi {first_name}, thank you for your order."
        greeting_html = f"Hi {html_lib.escape(first_name)}, thank you for your order."
        subject = f"How did we do, {first_name}? (Win your order back)"
    else:
        greeting_plain = "Hi, thank you for your order."
        greeting_html = "Hi, thank you for your order."
        subject = "How did we do? (Win your order back)"

    form_link = "https://example.com/feedback"
    trust_link = _public_support.expand("https://www.trustpilot.com/evaluate/__STORE_DOMAIN__")

    plain = _public_support.expand(f"""{greeting_plain} We're curious about how your SampleProduct Insoles went for you. How are they feeling on your feet?

We're aiming for 5-star service. How would you rate your experience so far?

Click a Star

1 ⭐ | 2 ⭐ | 3 ⭐ | 4 ⭐ | 5 ⭐

1–3 stars: {form_link}
4–5 stars: {trust_link}

P.S. Everyone who leaves feedback this month enters to win their entire order refunded.

We will reach out to you if you are a winner.

Regards,
__SIGNATURE_NAME__""")

    html = f"""<div dir="ltr"><div><p>{greeting_html} We're curious about how your SampleProduct Insoles went for you. How are they feeling on your feet?</p><p>We're aiming for 5-star service. How would you rate your experience so far?</p><p>Click a Star</p><p><a href="{form_link}">1 ⭐</a> | <a href="{form_link}">2 ⭐</a> | <a href="{form_link}">3 ⭐</a> | <a href="{trust_link}">4 ⭐</a> | <a href="{trust_link}">5 ⭐</a></p><p><b><i>P.S. Everyone who leaves feedback this month enters to win their entire order refunded.</i></b></p><p>We will reach out to you if you are a winner.</p><p>Regards,</p><br>{SIGNATURE_HTML}</div></div>"""
    return subject, plain, html


# ── State ─────────────────────────────────────────────────────────────────────
def load_state():
    if not os.path.exists(STATE_FILE):
        return {'sent': {}}
    with open(STATE_FILE) as f:
        return json.load(f)

def save_state(state):
    atomic_json(STATE_FILE, state)

# ── Shopify ───────────────────────────────────────────────────────────────────
def get_eligible_orders():
    return review_delivery.discover(load_state())


def get_deferred_orders(order_ids):
    # Complete discovery includes every pending order and checks missing identities.
    return []

# ── Gmail ─────────────────────────────────────────────────────────────────────
def get_gmail():
    creds = _public_support.gmail_credentials(scopes=SCOPES)
    return build('gmail', 'v1', http=AuthorizedHttp(creds, http=httplib2.Http(
        timeout=30, ca_certs=os.environ.get('SSL_CERT_FILE') or None)), cache_discovery=False)

def has_contacted_us(gmail, email):
    """Return True if this email address has ever sent us a message."""
    result = gmail.users().messages().list(
        userId='me', q=f'from:{email}', maxResults=1
    ).execute()
    return bool(result.get('messages'))

def send_email(gmail, to, subject, plain, html, order_id):
    msg = MIMEMultipart('alternative')
    msg['to']      = to
    msg['from']    = formataddr((_public_support.expand('__STORE_NAME__\u00ae'), IMPERSONATE))
    msg['subject'] = subject
    msg.attach(MIMEText(plain, 'plain'))
    msg.attach(MIMEText(html, 'html'))
    return send_verified(gmail, msg.as_bytes(), ['post-purchase-review', str(order_id)])

# ── Main ──────────────────────────────────────────────────────────────────────
def main():
    with file_lock(STATE_FILE):
        return run_locked()


def run_locked():
    deadline = time.monotonic() + 540  # Leave up to 60s for an in-flight API call and cleanup inside the 600s cron limit.
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--json', action='store_true')
    parser.add_argument('--summary-json', action='store_true')
    parser.add_argument('--cron-summary', action='store_true')
    parser.add_argument('--limit', type=int, default=None)
    args = parser.parse_args()

    state  = load_state()
    state.setdefault('migration_pending_order_ids', list(state.get('pending_order_ids', [])))
    gmail  = get_gmail()
    orders = get_eligible_orders()
    current_ids = {str(order['id']) for order in orders}
    orders.extend(get_deferred_orders([i for i in state.get('pending_order_ids', []) if i not in current_ids and i not in state['sent']]))
    if not args.dry_run:
        state['pending_order_ids'] = list(dict.fromkeys([str(o['id']) for o in orders if str(o['id']) not in state['sent']]))
        save_state(state)

    results = {'sent': [], 'eligible': [], 'skipped': [], 'errors': []}

    sent_count = 0
    for order in orders:
        if time.monotonic() >= deadline:
            results['deferred_for_budget'] = True
            break
        order_id    = str(order['id'])
        email       = order.get('email', '')
        order_num   = order.get('order_number')

        if not email:
            results['skipped'].append({'order_id': order_id, 'reason': 'no email'})
            continue

        if order['financial_status'] in ('refunded', 'partially_refunded') or order.get('cancelled_at'):
            results['skipped'].append({'order_id': order_id, 'email': email, 'reason': 'refunded'})
            continue

        if order_id in state['sent']:
            results['skipped'].append({'order_id': order_id, 'email': email, 'reason': 'already sent'})
            continue

        try:
            contacted = has_contacted_us(gmail, email)
        except Exception as exc:
            results['errors'].append({'order_id': order_id, 'error': type(exc).__name__})
            continue
        if contacted:
            results['skipped'].append({'order_id': order_id, 'email': email, 'reason': 'contacted support'})
            if not (args.json or args.summary_json or args.cron_summary):
                print(f'Skipped (contacted us): #{order_num} → {email}')
            continue

        first_name = order.get('customer', {}).get('first_name', '')
        subject, plain, html = build_email_body(first_name)

        if args.dry_run:
            if not (args.json or args.summary_json or args.cron_summary):
                print(f'\n[DRY RUN] Would send to: {email} (Order #{order_num})')
                print(f'Subject: {subject}')
                print(f'Body:\n{plain}')
            results['eligible'].append({'order_id': order_id, 'email': email, 'order_number': order_num})
            sent_count += 1
            if args.limit and sent_count >= args.limit:
                break
            continue

        try:
            sent = send_email(gmail, email, subject, plain, html, order_id)
            sent_at = datetime.now(timezone.utc).isoformat()
            if not sent['emails_sent']:
                prior = gmail.users().messages().get(userId='me', id=sent['id'], format='minimal').execute()
                sent_at = datetime.fromtimestamp(int(prior['internalDate']) / 1000, timezone.utc).isoformat()
            state['sent'][order_id] = {
                'email': email,
                'order_number': order_num,
                'sent_at': sent_at,
                'gmail_message_id': sent['id'],
            }
            state['pending_order_ids'] = [i for i in state.get('pending_order_ids', []) if i != order_id]
            save_state(state)
            if not sent['emails_sent']:
                results['skipped'].append({'order_id': order_id, 'reason': 'prior send reconciled'})
                continue
            results['sent'].append({'order_id': order_id, 'email': email, 'order_number': order_num})
            if not (args.json or args.summary_json or args.cron_summary):
                print(f'Sent: #{order_num} → {email}')
            sent_count += 1
            if args.limit and sent_count >= args.limit:
                break
        except Exception as e:
            results['errors'].append({'order_id': order_id, 'email': email, 'error': str(e)})
            if not (args.json or args.summary_json or args.cron_summary):
                print(f'Error #{order_num} → {email}: {e}')

    if not args.dry_run:
        terminal_skips = {r['order_id'] for r in results['skipped'] if r.get('order_id')}
        state['pending_order_ids'] = [i for i in state.get('pending_order_ids', []) if i not in terminal_skips]
        save_state(state)

    if args.summary_json:
        print(json.dumps({
            'sent': len(results['sent']),
            'eligible': len(results['eligible']),
            'dry_run': args.dry_run,
            'skipped': len(results['skipped']),
            'errors': len(results['errors']),
            'sent_today_awst': review_delivery.daily_sent(state),
            'delivery_audit': review_delivery.LAST_AUDIT,
            'run_at': datetime.now(timezone.utc).isoformat(),
        }))
        raise SystemExit(1 if results['errors'] else 0)

    if args.cron_summary:
        if args.dry_run:
            print(f'Post-purchase review dry run: {len(results["eligible"])} eligible; 0 sent; {len(results["errors"])} errors.')
            raise SystemExit(1 if results['errors'] else 0)
        print(f'Post-purchase review emails: {review_delivery.daily_sent(state)} sent today (AWST); '
              f'{len(results["sent"])} this run; {len(state.get("pending_order_ids", []))} queued; '
              f'{len(results["errors"])} errors.')
        raise SystemExit(1 if results['errors'] else 0)

    if args.json:
        print(json.dumps({**results, 'run_at': datetime.now(timezone.utc).isoformat()}))
        raise SystemExit(1 if results['errors'] else 0)

    print(f'\nSummary: {len(results["sent"])} sent, {len(results["skipped"])} skipped, {len(results["errors"])} errors')


if __name__ == '__main__':
    main()
