"""Warehouse fact-finding questions, separate from size/replacement instructions."""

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
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from support_runtime import atomic_json, now_iso

STATE = Path(__file__).resolve().parent / 'warehouse-inquiries.json'
GROUP = _public_support.expand('__WAREHOUSE_CHAT__')
ACTIVE = {'queued', 'send_unknown', 'awaiting_reply'}


def guard_question_send(prompt):
    """13 October owner correction: no delay-only warehouse WhatsApp asks."""
    # Separate physical remedies still use their own guarded warehouse routes.
    operational = re.search(
        r'(?i)\b(?:exchange|missing|wrong|packing|packed|redirect|address)\b|'
        r'\b(?:size\s+change|change\s+(?:the\s+)?size)\b', prompt)
    delay = re.search(
        r'(?i)\b(?:delay(?:ed|s)?|stalled|overdue|late)\b|'
        r'\btracking\b[^\n.!?]*\b(?:stuck|unchanged|not moving)\b|'
        r'\bdispatch(?:ed)?\s+(?:status|update)\b|'
        r'\b(?:when|whether|has)\b[^\n.!?]*\b(?:dispatch(?:ed)?|sent|shipped)\b', prompt)
    if delay and not operational:
        raise RuntimeError('Delay warehouse WhatsApp enquiries are disabled by the 13 October owner instruction')


def read():
    return json.loads(STATE.read_text()) if STATE.exists() else {'version': 1, 'requests': []}


def save(state):
    atomic_json(STATE, state)


def fingerprint(message):
    return hashlib.sha256(f"{message.get('pre', '')}\n{message.get('full', '')}".encode()).hexdigest()


def verified_question(record):
    proof = record.get('outgoing_message', {})
    order = record.get('order_number', '')
    prompt = record.get('whatsapp_prompt', '')
    return bool(record.get('group') == GROUP and re.fullmatch(r'ORD\d+', order)
                and re.search(r'(?<![A-Za-z0-9])' + re.escape(order) + r'(?![A-Za-z0-9])', prompt)
                and record.get('status') == 'awaiting_reply'
                and proof.get('outgoing') is True and proof.get('accepted') is True
                and proof.get('pending') is False and proof.get('incoming') is False
                and proof.get('authored') == prompt and proof.get('pre') and proof.get('full')
                and record.get('whatsapp_message_fingerprint') == fingerprint(proof))


def has_verified_question(thread_id, message_id):
    return any(r.get('gmail_thread_id') == thread_id and r.get('gmail_message_id') == message_id
               and verified_question(r) for r in read()['requests'])


def guard_customer_send(thread_id, message_id, *, acknowledgement_body=None):
    for record in read()['requests']:
        if record.get('gmail_thread_id') != thread_id or record.get('gmail_message_id') != message_id:
            continue
        if record.get('status') in ACTIVE:
            if record.get('bundle_route') == 'question':
                raise RuntimeError('Bundle correction awaits warehouse outcome; no customer acknowledgement permitted')
            if (acknowledgement_body and record.get('response_action') == 'send_verified_followup'
                    and verified_question(record)
                    and record.get('acknowledgement_body') == acknowledgement_body):
                continue
            raise RuntimeError('Warehouse enquiry awaits an evidence-reviewed follow-up; do not send a speculative reply')
        if record.get('response_action') == 'draft_only' and record.get('status') == 'followup_drafted':
            raise RuntimeError('Warehouse follow-up was requested as a draft; explicit send approval is still required')


def observe(record, messages):
    """Return evidence for model review, never classify an acknowledgement as an outcome."""
    anchors = [i for i, m in enumerate(messages)
               if m.get('outgoing') is True and m.get('accepted') is True
               and not m.get('pending') and fingerprint(m) == record.get('whatsapp_message_fingerprint')
               and m.get('authored') == record.get('whatsapp_prompt')]
    result = {'order_number': record['order_number'], 'gmail_thread_id': record['gmail_thread_id'],
              'gmail_message_id': record['gmail_message_id'], 'checked_at': now_iso(),
              'question': record['whatsapp_prompt'], 'anchor_visible': len(anchors) == 1,
              'response_action': record.get('response_action', 'draft_only'), 'incoming_after_question': []}
    if len(anchors) != 1:
        result['status'] = 'anchor_not_verified'
        return result
    for message in messages[anchors[0] + 1:]:
        # Consecutive/edited bubbles can lack WhatsApp's incoming tail marker.
        # Surface uncertain direction for inspection instead of silently losing
        # a possible answer; it must never become an automatic outcome.
        if message.get('outgoing') is True:
            continue
        text = message.get('full', '')
        orders = set(re.findall(r'(?i)(?<![A-Za-z0-9])ORD\d+(?![A-Za-z0-9])', text))
        associated = record['order_number'] in {o.upper() for o in orders}
        quoted = record['whatsapp_prompt'] in text
        result['incoming_after_question'].append({**message, 'direction_verified': message.get('incoming') is True,
            'exact_order_mentioned': associated,
            'exact_question_quoted': quoted, 'other_orders_mentioned': sorted(o for o in orders if o.upper() != record['order_number'])})
    result['status'] = 'reply_review_required' if result['incoming_after_question'] else 'waiting_no_reply'
    return result


def message_time(message):
    """Only unambiguous WhatsApp timestamps can join separate chat windows."""
    match = re.match(r'\[([^\]]+)\]', message.get('pre', ''))
    if not match:
        return None
    stamp = match[1].replace('\u202f', ' ').replace('\u200e', '')
    candidates = set()
    for fmt in ('%H:%M, %d/%m/%Y', '%H:%M, %m/%d/%Y',
                '%I:%M %p, %d/%m/%Y', '%I:%M %p, %m/%d/%Y'):
        try:
            parsed = datetime.strptime(stamp, fmt).replace(tzinfo=ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__')))
        except ValueError:
            continue
        if parsed <= datetime.now(timezone.utc):
            candidates.add(parsed)
    return next(iter(candidates)) if len(candidates) == 1 else None


def observe_snapshots(record, snapshots):
    """Join verified windows from the same exact chat without relaxing anchors."""
    views = [observe(record, messages) for messages in snapshots]
    result = next((view for view in views if view['anchor_visible']), None)
    if result is None:
        return observe(record, [])
    anchor_time = message_time(record.get('outgoing_message', {}))
    seen = {fingerprint(m) for m in result['incoming_after_question']}
    for messages in snapshots:
        for message in messages:
            key = fingerprint(message)
            if key in seen or message.get('outgoing') is True:
                continue
            text = message.get('full', '')
            orders = {o.upper() for o in re.findall(r'(?i)(?<![A-Za-z0-9])ORD\d+(?![A-Za-z0-9])', text)}
            if record['order_number'] not in orders:
                continue
            stamp = message_time(message)
            if not anchor_time or not stamp or stamp <= anchor_time:
                continue
            result['incoming_after_question'].append({**message,
                'direction_verified': message.get('incoming') is True,
                'exact_order_mentioned': True,
                'exact_question_quoted': record['whatsapp_prompt'] in text,
                'other_orders_mentioned': sorted(orders - {record['order_number']}),
                'separate_window_chronology_verified': True})
            seen.add(key)
    result['status'] = 'reply_review_required' if result['incoming_after_question'] else 'waiting_no_reply'
    return result


def observation_failures(results, cleanup_verified):
    """Privacy-safe counts for the native reporter, not outcome classification."""
    unknown = {fingerprint(m) for result in results for m in result.get('incoming_after_question', [])
               if (m.get('exact_order_mentioned') or m.get('exact_question_quoted'))
               and m.get('direction_verified') is not True}
    return {key: count for key, count in {
        'warehouse_question_not_verified': sum(r.get('anchor_visible') is not True for r in results),
        'warehouse_reply_direction_unverified': len(unknown),
        'warehouse_cleanup_unverified': int(not cleanup_verified),
    }.items() if count}
