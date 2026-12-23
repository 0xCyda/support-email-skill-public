#!/usr/bin/env python3
"""
Send review emails to eligible backfill recipients.
Usage:
  python3 backfill-send.py --limit 10          # send first N
  python3 backfill-send.py --limit 10 --dry-run  # preview only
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
import time
import argparse
import base64
from datetime import datetime, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from google.oauth2 import service_account
from googleapiclient.discovery import build

WORKSPACE = _public_support.expand('__SUPPORT_WORKSPACE__')
SA_FILE = f'{WORKSPACE}/STORE/API/GA4/.ga-service-account.json'
ELIGIBLE_FILE = f'{WORKSPACE}/STORE/SYSTEMS/email/backfill-eligible-list.json'
STATE_FILE = f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-sent.json'
IMPERSONATE = _public_support.expand('__SUPPORT_EMAIL__')
SCOPES = ['https://mail.google.com/']

SIGNATURE_HTML = """<div><span style="font-size:x-small;color:rgb(34,34,34)"><img width="420" height="165" src="https://example.com/signature.png"><br></span></div><div><div style="margin:0px;min-width:0px;padding:0px 0px 20px;width:auto;font-family:&quot;Google Sans&quot;,Roboto,RobotoDraft,Helvetica,Arial,sans-serif;font-size:medium;color:rgb(34,34,34)"><div style="margin:8px 0px 0px;padding:0px;overflow-x:hidden"><table cellpadding="0" cellspacing="0" width="640" style="font-size:14px;font-family:roboto,serif;color:rgb(0,0,0)"><tbody><tr><td><p><font size="1">This email and any attachments are intended only for the recipient. The contents are confidential and may be privileged or protected by copyright. If you are not the intended recipient, notify the sender, delete the email, and do not use or disclose it. Personal information is handled under our Privacy Policy on our website. We accept no liability for damage caused by viruses, interference, interception, corruption, or unauthorised access. Liability is limited under a scheme approved by Professional Standards Legislation.</font></p></td></tr></tbody></table></div></div></div>"""

def build_email_body(first_name):
    if first_name:
        first_name = first_name.strip().capitalize()
        greeting = f"Hi {first_name}, thank you for your order."
        subject = f"How did we do, {first_name}? (Win your order back)"
    else:
        greeting = "Hi, thank you for your order."
        subject = "How did we do? (Win your order back)"

    form_link = "https://example.com/feedback"
    trust_link = _public_support.expand("https://www.trustpilot.com/evaluate/__STORE_DOMAIN__")

    plain = f"""{greeting} We're curious about how your SampleProduct Insoles went for you. How are they feeling on your feet?

We're aiming for 5-star service. How would you rate your experience so far?

1 ⭐ | 2 ⭐ | 3 ⭐ | 4 ⭐ | 5 ⭐ < Click One

P.S. Everyone who leaves feedback this month enters to win their entire order refunded.

We will reach out to you if you are a winner.

Regards,"""

    html = f"""<div dir="ltr"><div><p>{greeting} We're curious about how your SampleProduct Insoles went for you. How are they feeling on your feet?</p><p>We're aiming for 5-star service. How would you rate your experience so far?</p><p><a href="{form_link}">1 ⭐</a> | <a href="{form_link}">2 ⭐</a> | <a href="{form_link}">3 ⭐</a> | <a href="{trust_link}">4 ⭐</a> | <a href="{trust_link}">5 ⭐</a></p><p><b><i>P.S. Everyone who leaves feedback this month enters to win their entire order refunded.</i></b></p><p>We will reach out to you if you are a winner.</p><p>Regards,</p><br>{SIGNATURE_HTML}</div></div>"""
    return subject, plain, html

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--limit', type=int, required=True)
    parser.add_argument('--offset', type=int, default=0, help='Skip first N eligible')
    parser.add_argument('--delay', type=float, default=2.0, help='Seconds between sends')
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    with open(ELIGIBLE_FILE) as f:
        data = json.load(f)
    customers = data['customers'][args.offset:args.offset + args.limit]

    with open(STATE_FILE) as f:
        state = json.load(f)
    state_sent = state.get('sent', state)

    sa_creds = _public_support.gmail_credentials(scopes=SCOPES)
    gmail = build('gmail', 'v1', credentials=sa_creds)

    sent = 0
    errors = 0

    for cust in customers:
        email = cust['email']
        order_id = cust['order_id']
        order_num = cust['order_number']
        name = cust['name']
        first_name = name.split()[0] if name else ''

        # Double-check not already sent
        if order_id in state_sent:
            print(f"SKIP (already sent): #{order_num} {email}", flush=True)
            continue

        subject, plain, html = build_email_body(first_name)

        if args.dry_run:
            print(f"[DRY RUN] #{order_num} | {email} | {name} | Subject: {subject}", flush=True)
            sent += 1
            continue

        try:
            msg = MIMEMultipart('alternative')
            msg['to'] = email
            msg['from'] = formataddr((_public_support.expand('__STORE_NAME__\u00ae'), IMPERSONATE))
            msg['subject'] = subject
            msg.attach(MIMEText(plain, 'plain'))
            msg.attach(MIMEText(html, 'html'))
            raw = base64.urlsafe_b64encode(msg.as_bytes()).decode()
            gmail.users().messages().send(userId='me', body={'raw': raw}).execute()

            state_sent[order_id] = {
                'email': email,
                'order_number': order_num,
                'sent_at': datetime.now(timezone.utc).isoformat(),
            }
            sent += 1
            print(f"SENT ({sent}/{len(customers)}): #{order_num} | {email} | {name}", flush=True)
            if sent < len(customers):
                time.sleep(args.delay)
        except Exception as e:
            errors += 1
            print(f"ERROR: #{order_num} | {email} | {e}", flush=True)

    if not args.dry_run:
        with open(STATE_FILE, 'w') as f:
            json.dump({'sent': state_sent}, f, indent=2)

    print(f"\nDone. Sent: {sent}, Errors: {errors}", flush=True)

if __name__ == '__main__':
    main()
