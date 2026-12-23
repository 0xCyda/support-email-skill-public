#!/usr/bin/env python3
"""Send a pre-vetted review-email range with durable per-email state updates."""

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

import argparse
import json
import os
import runpy
import time
from datetime import datetime, timezone

WORKSPACE = _public_support.expand('__SUPPORT_WORKSPACE__')
STATE_FILE = f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-sent.json'


def save_state(state):
    temporary = f'{STATE_FILE}.tmp'
    with open(temporary, 'w') as handle:
        json.dump(state, handle, indent=2)
    os.replace(temporary, STATE_FILE)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--eligible-file', required=True)
    parser.add_argument('--delay', type=float, default=1.0)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args()

    with open(args.eligible_file) as handle:
        recipients = json.load(handle)['customers']
    with open(STATE_FILE) as handle:
        state = json.load(handle)
    state.setdefault('sent', {})

    template = runpy.run_path(f'{WORKSPACE}/STORE/SYSTEMS/email/post-purchase-review.py')
    gmail = template['get_gmail']()
    sent = skipped = errors = 0

    for recipient in recipients:
        order_id = recipient['order_id']
        if order_id in state['sent']:
            skipped += 1
            continue

        name = recipient.get('name', '')
        first_name = name.split()[0] if name else ''
        subject, plain, html = template['build_email_body'](first_name)
        if args.dry_run:
            sent += 1
            continue

        try:
            template['send_email'](gmail, recipient['email'], subject, plain, html)
            state['sent'][order_id] = {
                'email': recipient['email'],
                'order_number': recipient['order_number'],
                'sent_at': datetime.now(timezone.utc).isoformat(),
            }
            save_state(state)
            sent += 1
            if sent % 25 == 0:
                print(f'Progress: {sent} sent', flush=True)
            time.sleep(args.delay)
        except Exception as error:
            errors += 1
            print(f'Error for order #{recipient["order_number"]}: {error}', flush=True)

    print(json.dumps({'sent': sent, 'skipped': skipped, 'errors': errors}))


if __name__ == '__main__':
    main()
