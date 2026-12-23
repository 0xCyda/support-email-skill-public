#!/usr/bin/env python3
"""REVOKED four-day catch-up from 2 October 2026; retained for incident audit.

Its fixed manifest included 2025 orders outside the intended date scope. No send
path may be reactivated; build a new explicitly date-bounded campaign if asked.
The normal confirmed-delivery sender remains unchanged.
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
import argparse
import glob
import json
import runpy
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from email.header import decode_header, make_header
from email.utils import getaddresses
from pathlib import Path

import review_delivery
from support_runtime import atomic_json, file_lock

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parents[2]
SNAPSHOT = WORKSPACE / "logs/review-delivery-migration/20260917"
MANIFEST = ROOT / "legacy-review-catchup-manifest.json"
STATE = ROOT / "legacy-review-catchup-state.json"
SEND_STATE = ROOT / "post-purchase-sent.json"
AWST = timezone(timedelta(hours=8))
DAYS = ("2026-10-02", "2026-10-03", "2026-10-04", "2026-10-05")
QUOTAS = (728, 728, 728, 727)
REVIEW_SUBJECT_QUERY = _public_support.expand('{subject:"How did we do" subject:"__STORE_NAME__ - How are your feet"}')
REVOKED = True  # 2 October owner correction: the manifest includes 2025 orders.


def utc_now():
    return datetime.now(timezone.utc)


def load(path):
    return json.loads(path.read_text())


def email_module():
    return runpy.run_path(str(ROOT / "post-purchase-review.py"))


def review_recipients(gmail, addresses):
    """Search exact recipients, not Gmail's approximate search-hit addresses."""
    found = defaultdict(set)
    addresses = sorted(set(addresses))
    for offset in range(0, len(addresses), 25):
        group = addresses[offset:offset + 25]
        query = ('in:sent after:2025/08/29 ' + REVIEW_SUBJECT_QUERY + ' {' +
                 ' '.join('to:' + address for address in group) + '}')
        page_token = None
        while True:
            args = {'userId': 'me', 'q': query, 'maxResults': 500}
            if page_token:
                args['pageToken'] = page_token
            page = gmail.users().messages().list(**args).execute()
            for hit in page.get('messages', []):
                item = gmail.users().messages().get(
                    userId='me', id=hit['id'], format='metadata',
                    metadataHeaders=['To', 'Subject']).execute()
                if 'SENT' not in item.get('labelIds', []):
                    continue
                headers = {h['name'].lower(): h['value'] for h in item['payload']['headers']}
                subject = str(make_header(decode_header(headers.get('subject', '')))).lower()
                if subject.startswith('re:') or not (
                        'how did we do' in subject or 'how are your feet holding up' in subject):
                    continue
                recipients = {address.lower().strip() for _, address in
                              getaddresses([headers.get('to', '')])}
                for address in recipients & set(group):
                    found[address].add(hit['id'])
            page_token = page.get('nextPageToken')
            if not page_token:
                break
    return found


def historical_holds(state):
    orders = [order for path in sorted(glob.glob(str(SNAPSHOT / 'orders-page-*.json')))
              for order in json.loads(Path(path).read_text())]
    if len(orders) != 9087 or not load(SNAPSHOT / 'snapshot.json').get('complete'):
        raise RuntimeError('Cutover order snapshot incomplete')
    pending = set(state.get('pending_order_ids', [])) | set(state.get('migration_pending_order_ids', []))
    held = []
    for order in orders:
        oid = order['id'].rsplit('/', 1)[-1]
        if (oid in state['sent'] or order.get('cancelledAt') or not order.get('email')
                or order['displayFinancialStatus'] in {'REFUNDED', 'PARTIALLY_REFUNDED'}):
            continue
        due = review_delivery.due_at(order)
        if (due is not None and oid not in pending
                and review_delivery.parse(order['createdAt']) < review_delivery.CUTOVER - timedelta(days=48)
                and due < review_delivery.CUTOVER - timedelta(days=7)):
            held.append(order)
    if len(held) != 2956:
        raise RuntimeError(f'Historical hold count changed: {len(held)}')
    return held


def prepare():
    with file_lock(MANIFEST):
        if MANIFEST.exists():
            manifest = load(MANIFEST)
            if len(manifest['candidate_order_ids']) != 2911:
                raise RuntimeError('Existing campaign manifest has wrong size')
            print(json.dumps({'status': 'already_prepared', 'candidates': 2911}))
            return
        module = email_module()
        held = historical_holds(module['load_state']())
        addresses = {order['email'].lower().strip() for order in held}
        prior = review_recipients(module['get_gmail'](), addresses)
        candidates = [order for order in held if order['email'].lower().strip() not in prior]
        if len(candidates) != 2911:
            raise RuntimeError(f'Gmail exclusion changed the 2,911-authorised set: {len(candidates)}')
        candidates.sort(key=lambda o: (o['createdAt'], o['id']))
        if len({o['id'] for o in candidates}) != 2911:
            raise RuntimeError('Duplicate candidate order IDs')
        manifest = {'version': 1, 'prepared_at': utc_now().isoformat(),
                    'days_awst': DAYS, 'daily_quotas': QUOTAS,
                    'cutover_snapshot_orders': len(held), 'gmail_prior_recipient_addresses': len(prior),
                    'candidate_order_ids': [o['id'].rsplit('/', 1)[-1] for o in candidates]}
        atomic_json(MANIFEST, manifest)
        atomic_json(STATE, {'version': 1, 'outcomes': {}, 'status': 'active'})
        print(json.dumps({'status': 'prepared', 'candidates': 2911,
                          'unique_recipients': len({o['email'].lower().strip() for o in candidates}),
                          'prior_review_addresses_excluded': len(prior)}))


def run_day(day, limit):
    if REVOKED:
        raise RuntimeError('This legacy manifest was revoked for incorrect order-date scope; no sends allowed')
    if day not in range(1, 5):
        raise ValueError('Campaign day must be 1–4')
    with file_lock(STATE), file_lock(SEND_STATE):
        manifest, campaign = load(MANIFEST), load(STATE)
        if manifest['version'] != 1 or len(manifest['candidate_order_ids']) != 2911:
            raise RuntimeError('Campaign manifest invalid')
        if campaign['status'] not in {'active', 'complete'}:
            raise RuntimeError('Campaign disabled')
        today = utc_now().astimezone(AWST).date().isoformat()
        if today != DAYS[day - 1]:
            raise RuntimeError(f'Day {day} is restricted to {DAYS[day - 1]} AWST')
        if campaign['status'] == 'complete':
            print(json.dumps({'day': day, 'sent_this_run': 0, 'status': 'complete'}))
            return
        module = email_module()
        gmail = module['get_gmail']()
        send_state = module['load_state']()
        live = {o['id'].rsplit('/', 1)[-1]: o for o in review_delivery.all_orders()}
        ids = manifest['candidate_order_ids']
        missing = [oid for oid in ids if oid not in live]
        if missing:
            raise RuntimeError(f'{len(missing)} campaign orders absent from complete live Shopify catalogue')
        unfinished = [oid for oid in ids if oid not in campaign['outcomes']]
        addresses = {live[oid]['email'].lower().strip() for oid in unfinished if live[oid].get('email')}
        prior = review_recipients(gmail, addresses)
        campaign_sent_ids = {value['gmail_message_id'] for value in campaign['outcomes'].values()
                             if value.get('status') == 'sent' and value.get('gmail_message_id')}
        already_today = sum(value.get('day') == day and value.get('status') == 'sent'
                            for value in campaign['outcomes'].values())
        allowance = min(QUOTAS[day - 1] - already_today, limit or QUOTAS[day - 1])
        if allowance < 0:
            raise RuntimeError('Daily send quota exceeded')
        sent_now = 0
        skipped_now = defaultdict(int)
        for oid in ids:
            if oid in campaign['outcomes']:
                continue
            if sent_now >= allowance:
                break
            order = live[oid]
            email = (order.get('email') or '').lower().strip()
            reason = None
            if oid in send_state['sent']:
                reason = 'already_in_order_send_ledger'
            elif (order.get('cancelledAt') or order.get('displayFinancialStatus') in
                  {'REFUNDED', 'PARTIALLY_REFUNDED', 'VOIDED'}):
                reason = 'cancelled_or_refunded'
            elif not email:
                reason = 'no_current_email'
            elif not (due := review_delivery.due_at(order)) or due > utc_now():
                reason = 'not_currently_confirmed_delivered_due'
            elif email in prior:
                reason = ('duplicate_campaign_recipient' if prior[email] <= campaign_sent_ids
                          else 'review_already_in_gmail_sent')
            elif module['has_contacted_us'](gmail, email):
                reason = 'contacted_support'
            if reason:
                campaign['outcomes'][oid] = {'status': 'skipped', 'reason': reason, 'day': day}
                skipped_now[reason] += 1
                atomic_json(STATE, campaign)
                continue
            subject, plain, html = module['build_email_body'](
                (order.get('customer') or {}).get('firstName') or '')
            result = module['send_email'](gmail, email, subject, plain, html, oid)
            item = gmail.users().messages().get(userId='me', id=result['id'], format='minimal').execute()
            if 'SENT' not in item.get('labelIds', []):
                raise RuntimeError('Gmail sent-copy verification failed')
            sent_at = datetime.fromtimestamp(int(item['internalDate']) / 1000, timezone.utc).isoformat()
            send_state['sent'][oid] = {'email': email, 'order_number': order['name'].lstrip('#'),
                                       'sent_at': sent_at, 'gmail_message_id': result['id']}
            atomic_json(SEND_STATE, send_state)
            campaign['outcomes'][oid] = {'status': 'sent', 'day': day,
                                          'gmail_message_id': result['id'],
                                          'sent_at': sent_at,
                                          'new_send': bool(result['emails_sent'])}
            atomic_json(STATE, campaign)
            prior[email].add(result['id'])
            campaign_sent_ids.add(result['id'])
            sent_now += 1  # A reconciled send also consumes one campaign slot.
            if sent_now and sent_now % 25 == 0:
                print(json.dumps({'day': day, 'verified_sends_this_run': sent_now,
                                  'skipped_this_run': sum(skipped_now.values())}), flush=True)
        remaining = len(ids) - len(campaign['outcomes'])
        if day == 4 and remaining == 0:
            campaign['status'] = 'complete'
            campaign['closed_at'] = utc_now().isoformat()
            atomic_json(STATE, campaign)
        summary = {'day': day, 'sent_this_run': sent_now, 'sent_on_day': already_today + sent_now,
                   'skipped_this_run': dict(skipped_now), 'remaining_candidates': remaining,
                   'campaign_status': campaign['status']}
        print(json.dumps(summary, sort_keys=True), flush=True)
        if day == 4 and remaining:
            raise RuntimeError('Legacy catch-up ended with unprocessed candidates')


def status():
    manifest, campaign, send_state = load(MANIFEST), load(STATE), load(SEND_STATE)
    outcomes = campaign['outcomes']
    sent = {oid: value for oid, value in outcomes.items() if value.get('status') == 'sent'}
    skipped = defaultdict(int)
    for value in outcomes.values():
        if value.get('status') == 'skipped':
            skipped[value['reason']] += 1
    if len(manifest['candidate_order_ids']) != 2911 or not set(outcomes) <= set(manifest['candidate_order_ids']):
        raise RuntimeError('Campaign identities do not match the prepared manifest')
    if any(send_state['sent'].get(oid, {}).get('gmail_message_id') != value.get('gmail_message_id')
           for oid, value in sent.items()):
        raise RuntimeError('Campaign verified-send records disagree with the order ledger')
    remaining = 2911 - len(outcomes)
    print('Legacy review catch-up: ' + str(len(sent)) + ' verified sent; ' +
          str(sum(skipped.values())) + ' eligibility/duplicate skips; ' +
          str(remaining) + ' unprocessed; status ' + campaign['status'] + '. ' +
          'Skip reasons: ' + json.dumps(dict(sorted(skipped.items())), sort_keys=True))
    if campaign['status'] != 'complete' or remaining:
        raise RuntimeError('Legacy catch-up is not complete')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=['prepare', 'run-day', 'status'])
    parser.add_argument('--day', type=int)
    parser.add_argument('--limit', type=int)
    args = parser.parse_args()
    if args.action == 'prepare':
        prepare()
    elif args.action == 'status':
        status()
    else:
        if args.day is None or (args.limit is not None and args.limit < 1):
            parser.error('run-day requires --day and a positive optional --limit')
        run_day(args.day, args.limit)
