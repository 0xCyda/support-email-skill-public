#!/usr/bin/env python3
"""State and Gmail actions for __STORE_NAME__ pre-delivery size changes.

The inbox agent resolves the order and size, then queues a privacy-safe record.
Browser Harness owns WhatsApp sends and reply reads. This helper owns Gmail
size-change confirmations, waiting acknowledgements, and outcome emails.
"""

from __future__ import annotations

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
import base64
import copy
import hashlib
import importlib.util
import json
import os
import re
import sys
import subprocess
import tempfile
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone, timedelta
from email.utils import parseaddr
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support_runtime import atomic_json, file_lock, thread_lock, send_verified, action_id
import support_drafts
import support_cases
import support_thinner_profile as thinner
import support_shop_correction


ROOT = Path(_public_support.expand("__SUPPORT_WORKSPACE__"))
STATE_PATH = ROOT / "STORE/SYSTEMS/email/size-change-whatsapp-sent.json"
SUPPORT_HELPER = ROOT / "STORE/SYSTEMS/email/support-inbox-drafts.py"
GROUP_NAME = _public_support.expand("__WAREHOUSE_CHAT__")
REPLACEMENT_MODES = {"exchange", "upsell", "thinner"}
VALID_MODES = {"direct", "question"} | REPLACEMENT_MODES
FORWARD_APPROVALS = ROOT / "config/email/size-change-forward-approvals.json"


def weekend_direct_window(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ZoneInfo(_public_support.expand("__SUPPORT_TIMEZONE__")))
    return (stamp.weekday() == 4 and stamp.hour >= 17) or stamp.weekday() in {5, 6} or (stamp.weekday() == 0 and stamp.hour < 12)


def amendment_cutoff_reached(fulfillment_at, at=None):
    """Three completed Mon-Fri days after physical processing, in AWST.

    Processing day and weekends do not count. No holiday calendar is configured.
    The same time-of-day boundary is used by the existing business-day policy.
    """
    start = datetime.fromisoformat(fulfillment_at.replace('Z', '+00:00'))
    end = at or datetime.now(timezone.utc)
    if start.tzinfo is None or end.tzinfo is None:
        raise ValueError('Timezone-aware physical processing and check times required')
    cutoff = start.astimezone(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__')))
    remaining = 3
    while remaining:
        cutoff += timedelta(days=1)
        remaining -= cutoff.weekday() < 5
    return end >= cutoff


def guard_amendment_age(record, at=None):
    if record.get('mode') in REPLACEMENT_MODES or record.get('fulfillment_status') == 'UNFULFILLED':
        return
    if not record.get('fulfillment_at'):
        raise ValueError('Verified physical processing timestamp required before amendment')
    if amendment_cutoff_reached(record['fulfillment_at'], at):
        raise ValueError('Processed 3+ business days ago: provide the exchange process; no warehouse amendment enquiry')


def selected_record(record):
    selected = os.environ.get("STORE_SIZE_CHANGE_ORDER", "").strip()
    return not selected or record.get("order_number") == clean_order_number(selected)


def approved_forward(parent, record):
    """Project only an exact operator-authorised forward; never trust arbitrary quoted senders."""
    approvals = json.loads(FORWARD_APPROVALS.read_text()) if FORWARD_APPROVALS.exists() else []
    approval = next((a for a in approvals if a["gmail_message_id"] == parent.get("id")
                     and a["gmail_thread_id"] == record["gmail_thread_id"]
                     and a["order_number"] == record["order_number"]), None)
    if not approval:
        return parent
    if (not approval.get("operator_message_id") or
            parseaddr(support.header_map(parent).get("from", ""))[1].lower() != approval["forwarded_by"] or
            hashlib.sha256(support.extract_body(parent["payload"]).encode()).hexdigest() != approval["body_sha256"]):
        raise RuntimeError("Authorised forward no longer matches its reviewed evidence")
    projected = copy.deepcopy(parent)
    headers = [h for h in projected["payload"]["headers"] if h["name"].lower() not in {"from", "reply-to"}]
    headers.extend([{"name": "From", "value": approval["customer_from"]},
                    {"name": "Reply-To", "value": approval["customer_from"]}])
    projected["payload"] = {"mimeType": "text/plain", "headers": headers,
        "body": {"data": base64.urlsafe_b64encode(approval["request_text"].encode()).decode()}}
    return projected
VALID_STATUSES = {
    "sent", "queued_direct", "queued_question", "direct_sent",
    "awaiting_reply", "confirmed", "declined", "customer_notified", "queued_exchange", "exchange_sent", "queued_upsell", "upsell_sent", "exchange_required",
}


def load_support_module():
    spec = importlib.util.spec_from_file_location("support_inbox_drafts", SUPPORT_HELPER)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


support = load_support_module()


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"version": 2, "requests": []}
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    state.setdefault("requests", [])
    state["version"] = 2
    return state


def save_state(state: dict) -> None:
    atomic_json(STATE_PATH, state)


def clean_order_number(value: str) -> str:
    result = str(value or "").strip().upper().removeprefix("#")
    if not re.fullmatch(r"ORD\d+", result):
        raise ValueError("order_number must be ORD followed by digits")
    return result


def clean_warehouse_size(value: str) -> str:
    result = re.sub(r"\s+", "", str(value or "").strip().upper())
    if not re.fullmatch(r"US\d+", result):
        raise ValueError("warehouse_size must be a whole men's-US token such as US11")
    return result


def clean_customer_size(value: str) -> str:
    result = re.sub(r"\s+", " ", str(value or "").strip())
    if not result or len(result) > 80 or not re.search(r"(?i)\b(?:AU|US)\s*\d+\b", result):
        raise ValueError("customer_size must be a short resolved customer-facing size")
    return result


def clean_full_order_requirements(value: object, changed_quantity: int, changed_size: str, *, replacement_only=False) -> list[dict]:
    """Validate the final warehouse allocation for every SampleProduct pair in the order."""
    if not isinstance(value, list) or not value:
        raise ValueError("full_order_requirements must list every final SampleProduct size allocation")
    requirements = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Each full_order_requirements item must be an object")
        quantity = int(item.get("quantity", 0))
        if quantity < 1 or quantity > 20:
            raise ValueError("Each full_order_requirements quantity must be between 1 and 20")
        requirements.append({"quantity": quantity, "warehouse_size": clean_warehouse_size(item.get("warehouse_size"))})
    if sum(item["quantity"] for item in requirements) < changed_quantity:
        raise ValueError("full_order_requirements cannot omit the changed pairs")
    if not replacement_only and sum(item["quantity"] for item in requirements if item["warehouse_size"] == changed_size) < changed_quantity:
        raise ValueError("full_order_requirements must include every changed pair at its final size")
    return requirements


def warehouse_requirements_text(record: dict) -> str:
    return " + ".join(f"{item['quantity']}x {item['warehouse_size']}" for item in record["full_order_requirements"])


def key_for(record: dict) -> tuple:
    return (
        record.get("gmail_thread_id"), record.get("gmail_message_id"), record.get("order_number"),
        int(record.get("quantity", 0)), record.get("warehouse_size"),
        record.get("mode"),
    )


def validate_queue_payload(payload: dict) -> dict:
    mode = str(payload.get("mode", "")).strip().lower()
    if mode not in VALID_MODES:
        raise ValueError("Unknown warehouse handoff mode")
    error_source = payload.get('system_error_source')
    if error_source is not None and (error_source != 'shop_size_correction' or mode != 'upsell'
                                     or payload.get('shop_error_reviewed') is not True):
        raise ValueError('Shop correction evidence is only valid for a reviewed no-return system-error replacement')
    quantity = int(payload.get("quantity", 0))
    if quantity < 1 or quantity > 20:
        raise ValueError("quantity must be between 1 and 20")
    thread_id = str(payload.get("gmail_thread_id", "")).strip()
    message_id = str(payload.get("gmail_message_id", "")).strip()
    if not re.fullmatch(r"[a-f0-9]+", thread_id) or not re.fullmatch(r"[a-f0-9]+", message_id):
        raise ValueError("gmail_thread_id and gmail_message_id must be Gmail hex ids")
    fulfillment_at = str(payload.get("fulfillment_at", "")).strip()
    fulfillment_status = str(payload.get("fulfillment_status", "")).strip().upper()
    if not fulfillment_status:
        fulfillment_status = "FULFILLED" if fulfillment_at else "UNFULFILLED"
    requested_at = str(payload.get("requested_at", "")).strip()
    if fulfillment_status not in {"UNFULFILLED", "FULFILLED", "PARTIALLY_FULFILLED"}:
        raise ValueError(
            "fulfillment_status must be UNFULFILLED, FULFILLED, or PARTIALLY_FULFILLED"
        )
    if fulfillment_status != "UNFULFILLED" and not fulfillment_at:
        raise ValueError("fulfillment_at is required for fulfilled orders")
    for name, value in (("fulfillment_at", fulfillment_at), ("requested_at", requested_at)):
        if not value and name == "fulfillment_at" and fulfillment_status == "UNFULFILLED":
            continue
        try:
            stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if stamp.tzinfo is None or stamp > datetime.now(timezone.utc):
                raise ValueError("Timestamp must include timezone and cannot be in the future")
        except ValueError as exc:
            raise ValueError(f"{name} must be ISO-8601") from exc
    order_number = clean_order_number(payload.get("order_number"))
    warehouse_size = clean_warehouse_size(payload.get("warehouse_size"))
    customer_size = clean_customer_size(payload.get("customer_size"))
    guard_amendment_age(dict(mode=mode, fulfillment_status=fulfillment_status,
                             fulfillment_at=fulfillment_at),
                        datetime.fromisoformat(requested_at.replace('Z', '+00:00')))
    expected_mode = "direct" if fulfillment_status == "UNFULFILLED" else (
        "question" if (datetime.fromisoformat(requested_at.replace("Z", "+00:00")) -
                       datetime.fromisoformat(fulfillment_at.replace("Z", "+00:00"))).total_seconds() >= 86400 else "direct"
    )
    if weekend_direct_window(requested_at):
        expected_mode = "direct"
    if mode not in REPLACEMENT_MODES and mode != expected_mode:
        raise ValueError("mode conflicts with verified request/fulfilment timing")
    full_order_requirements = clean_full_order_requirements(
        payload.get("full_order_requirements"), quantity, warehouse_size, replacement_only=mode in REPLACEMENT_MODES
    )
    if type(payload.get('auto_send_customer_confirmation')) is not bool:
        raise ValueError('Explicit auto_send_customer_confirmation true/false is required; approved resolved changes use true')
    allocation = " + ".join(f"{item['quantity']}x {item['warehouse_size']}" for item in full_order_requirements)
    prompt = f"{order_number} {allocation}" if mode == "direct" else f"Can #{order_number} be changed to {allocation}?"
    postage = payload.get("return_postage_evidence") or {}
    receipt_id = str(payload.get("receipt_message_id") or postage.get("message_id", ""))
    if mode == "exchange":
        if not re.fullmatch(r"[a-f0-9]+", receipt_id):
            raise ValueError("Exchange requires return-postage Gmail message identity")
        if payload.get("receipt_present") is not True:
            if (postage.get("kind") not in {"shipped_statement", "tracking_number"}
                    or postage.get("reviewed_return_shipped") is not True
                    or postage.get("message_id") != receipt_id
                    or not str(postage.get("authored_body", "")).strip()):
                raise ValueError("Exchange requires a receipt or reviewed customer return-postage evidence")
        if sum(item["quantity"] for item in full_order_requirements) != quantity:
            raise ValueError("Exchange allocation must contain only the replacement pairs")
        prompt = f"Exchange {order_number}: send {allocation}"
    if mode == "upsell":
        if quantity != 1 or full_order_requirements != [{"quantity": 1, "warehouse_size": warehouse_size}]:
            raise ValueError("Known upsell error permits exactly one replacement pair")
        prompt = f"{order_number} 1X {warehouse_size} Please"
    if mode == "thinner":
        if (payload.get("thinner_request_reviewed") is not True or not isinstance(payload.get("thinner_request_quote"), str)
                or not payload["thinner_request_quote"].strip()
                or not payload.get("customer_context_fingerprint")):
            raise ValueError("Review the current explicit thinner-version request and its complete context")
        if sum(item["quantity"] for item in full_order_requirements) != quantity or warehouse_size != full_order_requirements[0]["warehouse_size"]:
            raise ValueError("List exactly the requested thinner pairs, with the first size as warehouse_size")
        thinner.require_available(full_order_requirements)
        prompt = thinner.instruction(order_number, full_order_requirements)
    return {
        "gmail_thread_id": thread_id,
        "gmail_message_id": message_id,
        "order_number": order_number,
        "quantity": quantity,
        "warehouse_size": warehouse_size,
        "full_order_requirements": full_order_requirements,
        "customer_size": customer_size,
        "fulfillment_status": fulfillment_status,
        "fulfillment_at": fulfillment_at or None,
        "requested_at": requested_at,
        "customer_context_fingerprint": payload.get("customer_context_fingerprint"),
        "notification_context_fingerprint": payload.get("customer_context_fingerprint"),
        "order_context_evidence": payload.get("order_context_evidence"),
        "whatsapp_group": GROUP_NAME,
        "whatsapp_prompt": prompt,
        "mode": mode,
        **({'system_error_source': error_source, 'shop_error_reviewed': True}
           if error_source == 'shop_size_correction' else {}),
        "status": "queued_exchange" if mode == "thinner" else "queued_" + mode,
        **({"thinner_request_quote": payload["thinner_request_quote"],
            "thinner_offer_message_id": payload.get("thinner_offer_message_id")} if mode == "thinner" else {}),
        **({"receipt_message_id": receipt_id, "receipt_present": payload.get("receipt_present") is True,
            "return_postage_evidence": postage} if mode == "exchange" else {}),
        "queued_at": now_iso(),
        "auto_send_customer_confirmation": payload['auto_send_customer_confirmation'],
    }


def queue(payload: dict) -> dict:
    candidate = validate_queue_payload(payload)
    state = load_state()
    if candidate["mode"] == "exchange":
        same_receipt = next((r for r in state["requests"] if r.get("mode") == "exchange"
            and r.get("order_number") == candidate["order_number"]
            and r.get("receipt_message_id") == candidate["receipt_message_id"]), None)
        if same_receipt and key_for(same_receipt) != key_for(candidate):
            raise RuntimeError("This receipt already has an exchange; reconcile it instead of duplicating replacement")
    existing = next((item for item in state["requests"] if key_for(item) == key_for(candidate)), None)
    if existing:
        if existing.get('system_error_source') != candidate.get('system_error_source'):
            raise RuntimeError('Replacement source changed; reconcile the existing handoff')
        if candidate["mode"] == "thinner" and existing["full_order_requirements"] != candidate["full_order_requirements"]:
            raise RuntimeError("Thinner-pair allocation changed; reconcile the existing handoff")
        confirmation_enabled = False
        if candidate['auto_send_customer_confirmation'] and not existing.get('auto_send_customer_confirmation'):
            if (existing.get('status') not in {'queued_direct', 'queued_question', 'queued_exchange', 'queued_upsell', 'direct_sent', 'exchange_sent', 'upsell_sent'}
                    or existing.get('full_order_requirements') != candidate['full_order_requirements']
                    or existing.get('customer_size') != candidate['customer_size']):
                raise RuntimeError('Confirmation recovery requires the identical verified allocation and a known warehouse state')
            service = support.gmail_service()
            parent, messages = original_parent(service, existing)
            support.check_customer_context(service, parent, existing['gmail_thread_id'], messages,
                                           candidate.get('customer_context_fingerprint'))
            existing.update(auto_send_customer_confirmation=True,
                notification_context_fingerprint=candidate['customer_context_fingerprint'])
            save_state(state)
            confirmation_enabled = True
        if existing.get("status") in {"queued_direct", "queued_question", "queued_exchange", "queued_upsell"} and candidate.get("customer_context_fingerprint"):
            existing["customer_context_fingerprint"] = candidate["customer_context_fingerprint"]
            existing["notification_context_fingerprint"] = candidate["customer_context_fingerprint"]
            if candidate.get("order_context_evidence"):
                existing["order_context_evidence"] = candidate["order_context_evidence"]
            if candidate.get("return_postage_evidence"):
                existing["return_postage_evidence"] = candidate["return_postage_evidence"]
            if candidate["mode"] == "thinner":
                existing["thinner_request_quote"] = candidate["thinner_request_quote"]
                existing["thinner_offer_message_id"] = candidate["thinner_offer_message_id"]
            save_state(state)
        return {"status": "duplicate_skipped", "workflow_status": existing.get("status"),
                'customer_confirmation_enabled': confirmation_enabled}
    # Known completed handoffs above may recover a missed confirmation without
    # another amendment. New queues must still be inside the execution window.
    guard_amendment_age(candidate)
    candidate_time = datetime.fromisoformat(candidate["requested_at"].replace("Z", "+00:00"))
    for item in state["requests"]:
        if item.get("order_number") != candidate["order_number"]:
            continue
        if (candidate.get('system_error_source') == 'shop_size_correction'
                and item.get('mode') in REPLACEMENT_MODES and item.get('status') != 'superseded'):
            raise RuntimeError('Existing replacement for this order requires reconciliation, not another shipment')
        if item.get("status") == "whatsapp_send_unknown":
            raise RuntimeError("Previous warehouse send is unknown; reconcile before replacing its queue entry")
        if "thinner" in (candidate["mode"], item.get("mode")):
            if item.get("mode") in REPLACEMENT_MODES and candidate["mode"] in REPLACEMENT_MODES and item.get("status") != "superseded":
                raise RuntimeError("Prior replacement for this order; reconcile it before requesting more pairs")
            continue  # A profile replacement is never a revision of a size amendment.
        if candidate["mode"] in REPLACEMENT_MODES and item.get("mode") != candidate["mode"]:
            continue  # A delivered-order exchange is not a revision of its old pre-delivery amendment.
        if item.get("gmail_message_id") == candidate["gmail_message_id"]:
            raise RuntimeError("Conflicting resolution for the same customer message; reconcile before queueing")
        previous_time = item.get("requested_at")
        if previous_time and datetime.fromisoformat(previous_time.replace("Z", "+00:00")) >= candidate_time:
            raise RuntimeError("A newer or simultaneous request already exists for this order")
        if item.get("status") not in {"customer_notified", "sent", "superseded"}:
            item["superseded_status"] = item.get("status")
            item["status"] = "superseded"
            item["superseded_at"] = now_iso()
    state["requests"].append(candidate)
    save_state(state)
    return {"status": "queued", "mode": candidate["mode"]}


def thread_messages(service, thread_id: str) -> list[dict]:
    return support.thread_messages(service, thread_id)


def original_parent(service, record: dict, *, allow_newer_customer: bool = False) -> tuple[dict, list[dict]]:
    messages = thread_messages(service, record["gmail_thread_id"])
    parent = next((item for item in messages if item.get("id") == record["gmail_message_id"]), None)
    if parent is not None:
        parent = approved_forward(parent, record)
        messages = [parent if m.get("id") == parent["id"] else m for m in messages]
    if parent is None or support.from_support(parent) or support.is_draft(parent):
        raise RuntimeError("Original inbound Gmail message is unavailable")
    newer_customer = [
        item for item in messages
        if not support.from_support(item)
        and not support.is_draft(item)
        and support.message_timestamp(item) > support.message_timestamp(parent)
    ]
    if newer_customer and not allow_newer_customer:
        reviewed = record.get('acknowledgement_reviews') or {}
        for item in list(newer_customer):
            if item['id'] in reviewed:
                support.validate_acknowledgement_review(item, messages, reviewed[item['id']])
                newer_customer.remove(item)
    if newer_customer and not allow_newer_customer:
        raise RuntimeError("Customer replied again after the queued size-change message")
    return parent, messages


def first_name(parent: dict) -> str:
    return support.customer_first_name(parent)


def greeting(parent: dict) -> str:
    return support.customer_greeting(parent)


def pair_phrase(quantity: int) -> tuple[str, str]:
    if quantity == 1:
        return "the SampleProduct pair", "has"
    if quantity == 2:
        return "both SampleProduct pairs", "have"
    return f"all {quantity} SampleProduct pairs", "have"


def direct_completion_body(parent: dict, record: dict) -> str:
    subject, _ = pair_phrase(record["quantity"])
    split = sum(item["quantity"] for item in record.get("full_order_requirements", [])) > record["quantity"]
    if split:
        subject = f"{record['quantity']} SampleProduct pairs"
    order_prefix = f"order {record['order_number']}: " if record.get("order_number") else ""
    return (
        _public_support.expand(f"{greeting(parent)}\n\n"
        f"{half_size_explanation(parent)}"
        f"I've changed {order_prefix}{subject} to {record['customer_size']}.\n\n"
        "Regards,\n__SIGNATURE_NAME__")
    )


def half_size_explanation(parent):
    text = support.resolved_intent(parent)
    if re.search(r"(?<![\d.])\d{1,2}(?:[.,]5|½)(?!\d)|\bhalf[ -]size", text, re.I):
        return "As we don't stock half sizes, we go up to the next whole size. "
    return ""


def waiting_body(parent: dict, record: dict) -> str:
    subject, _ = pair_phrase(record["quantity"])
    need = "needs" if record["quantity"] == 1 else "need"
    return (
        _public_support.expand(f"{greeting(parent)}\n\n"
        f"{half_size_explanation(parent)}"
        f"Thanks for letting us know. I can see that {subject} {need} to be changed to {record['customer_size']}. "
        "We'll check with the warehouse if this hasn't been dispatched yet and confirm the outcome with you.\n\n"
        "Regards,\n__SIGNATURE_NAME__")
    )


def send_direct_completions() -> dict:
    state = load_state()
    if not any(r.get("status") in {"direct_sent", "exchange_sent", "upsell_sent"} and r.get("auto_send_customer_confirmation") and not r.get("direct_customer_notified_at") for r in state["requests"]):
        return {"status": "ok", "customer_confirmations_sent": 0, "errors": 0}
    service = support.gmail_service()
    sent_count = errors = 0
    for record in state["requests"]:
        if (
            not selected_record(record)
            or record.get("status") not in {"direct_sent", "exchange_sent", "upsell_sent"}
            or not record.get("auto_send_customer_confirmation")
            or record.get("direct_customer_notified_at")
        ):
            continue
        try:
            parent, _ = original_parent(service, record)
            body = direct_completion_body(parent, record)
            if record.get("mode") == "exchange":
                thanks = "Thanks for sending the receipt." if record.get('receipt_present') else "Thanks for confirming you've sent the return."
                body = (_public_support.expand(f"{greeting(parent)}\n\n{thanks} "
                        f"We've asked the warehouse to send {record['quantity']} replacement "
                        f"SampleProduct pairs in {record['customer_size']} for your exchange for order {record['order_number']}.\n\nRegards,\n__SIGNATURE_NAME__"))
            if record.get("mode") == "thinner":
                pairs = "one pair" if record["quantity"] == 1 else f"{record['quantity']} pairs"
                body = (_public_support.expand(f"{greeting(parent)}\n\nI've asked our warehouse to send {pairs} of the thinner SampleProduct "
                        f"insoles for order {record['order_number']}.\n\nRegards,\n__SIGNATURE_NAME__"))
            if record.get("mode") == "upsell":
                body = (_public_support.expand(f"{greeting(parent)}\n\nThere was an error in our system where the third insole upsell in "
                        f"order #{record['order_number']} didn't have the correct SKU configured, meaning a US5 was sent "
                        f"instead of a {record['customer_size']}. We'll dispatch another {record['customer_size']} to you "
                        "as soon as we can. No need to resend the wrong insoles as we wouldn't want to burden you due to our mistake."
                        "\n\nI sincerely apologise for this one.\n\nRegards,\n__SIGNATURE_NAME__"))
                if record.get('system_error_source') == 'shop_size_correction':
                    body = (_public_support.expand(f"{greeting(parent)}\n\nI'm sorry. A sizing error on our side changed your original "
                            f"{record['customer_size']} selection to men's US5 on order #{record['order_number']}. "
                            f"I've asked our warehouse to send you one replacement pair in {record['customer_size']}. "
                            "You don't need to return the wrong insoles.\n\n"
                            "I sincerely apologise for the mistake and inconvenience.\n\nRegards,\n__SIGNATURE_NAME__"))
            sent = send_existing_or_new(service, record, body)
            record["direct_customer_notified_at"] = now_iso()
            record["direct_customer_gmail_message_id"] = sent["id"]
            sent_count += sent["emails_sent"]
        except support.support_protection.ProtectedThreadError:
            continue
        except Exception as exc:
            errors += 1
            record["last_error"] = type(exc).__name__ + ": " + str(exc)
        save_state(state)
    return {
        "status": "ok" if not errors else "partial",
        "customer_confirmations_sent": sent_count,
        "errors": errors,
    }


def send_existing_or_new(service, record: dict, body: str) -> dict:
    with thread_lock(record["gmail_thread_id"]):
        return _send_existing_or_new(service, record, body)


def _send_existing_or_new(service, record: dict, body: str) -> dict:
    if not record.get("whatsapp_message_fingerprint") or record.get("status") not in {"direct_sent", "exchange_sent", "upsell_sent", "awaiting_reply", "confirmed", "declined", "exchange_required"}:
        raise RuntimeError("Verified warehouse message evidence is required before customer notification")
    if record.get('status') == 'exchange_required':
        if (record.get('exchange_reason') != 'processed_3_business_days_before_request'
                or record.get('amendment_previous_status') != 'awaiting_reply'
                or not record.get('ack_gmail_message_id')
                or not re.search(r'(?i)\bexchange\b', body)
                or not re.search(r'(?i)\breturn\b', body)
                or record['order_number'] not in body or record['customer_size'] not in body):
            raise RuntimeError('Exchange correction requires reviewed cutoff routing, prior acknowledgement and complete exchange copy')
    if record.get("status") in {"confirmed", "declined"} and record.get("reply_validation_version") != 2:
        raise RuntimeError("Outcome needs strict association and completion revalidation before sending")
    parent, messages = original_parent(service, record)
    expected_core = body.split("\n\n", 2)[1].strip()
    already_sent = next(
        (
            item for item in messages
            if support.from_support(item)
            and not support.is_draft(item)
            and "SENT" in item.get("labelIds", [])
            and support.message_timestamp(item) > support.message_timestamp(parent)
            and expected_core in support.extract_body(item.get("payload", {}))
        ),
        None,
    )
    if already_sent:
        if record.get('mode') == 'upsell':
            retain_upsell_followthrough(service, record, already_sent['id'])
        elif record['status'] != 'awaiting_reply':
            support.file_completed_reply(service, record['gmail_thread_id'], record['gmail_message_id'], already_sent['id'])
            support_cases.close(record['gmail_thread_id'])
        return {"id": already_sent["id"], "emails_sent": 0, "status": "duplicate_verified"}
    known_ids = {record.get(k) for k in ('ack_gmail_message_id', 'direct_customer_gmail_message_id', 'outcome_gmail_message_id')}
    if any(support.from_support(m) and 'SENT' in m.get('labelIds', [])
           and not support.is_automated(support.header_map(m))
           and support.message_timestamp(m) > support.message_timestamp(parent)
           and m.get('id') not in known_ids for m in messages):
        raise RuntimeError('Later support reply requires completion reconciliation; no regressive follow-up')
    context = support.customer_context(service, support.customer_identity(parent), {record['gmail_thread_id']: messages})
    if not context.get('complete'):
        raise RuntimeError('Related customer context unavailable before notification')
    if record.get('notification_context_fingerprint') != context['fingerprint']:
        related = [m for t in context.get('threads', []) if t['thread_id'] != record['gmail_thread_id']
                   for m in t['messages'] if not m.get('is_draft') and m['internal_date_ms'] > support.message_timestamp(parent)
                   and m['message_id'] not in known_ids]
        if related or any(t.get('earlier_messages_omitted') for t in context.get('threads', []) if t['thread_id'] != record['gmail_thread_id']):
            raise RuntimeError('Related conversation changed; reconcile before a customer follow-up')
    owned = support_drafts.owned(service, messages, record['gmail_message_id'])
    sent = send_verified(service, support.build_reply_message(parent, body, []),
        ["size-change", record["gmail_thread_id"], record["gmail_message_id"], record["status"]], record["gmail_thread_id"],
        draft_id=owned['draft_id'] if owned else None,
        before_send=(lambda: support_drafts.assert_unchanged(service, owned,
            validate_raw=lambda raw: support.validate_saved_reply(parent, raw))) if owned else None)
    if record.get('mode') == 'upsell':
        retain_upsell_followthrough(service, record, sent['id'])
    elif record['status'] != 'awaiting_reply':
        support.file_completed_reply(service, record['gmail_thread_id'], record['gmail_message_id'], sent['id'])
        support_cases.close(record['gmail_thread_id'])
    return sent


def retain_upsell_followthrough(service, record, sent_id):
    support_cases.record({'thread_id': record['gmail_thread_id'], 'message_id': record['gmail_message_id'],
        'customer_context_fingerprint': record['customer_context_fingerprint'],
        'disposition': 'waiting_tracking', 'blocking_reason': 'delivery_update_promised',
        'tracking_reply_message_id': sent_id,
        'next_action': f"Verify actual replacement dispatch for {record['order_number']} after accepted warehouse message "
            f"{record.get('whatsapp_message_id')}; original-order delivery is not replacement-delivery evidence. "
            'Do not resend the replacement instruction or customer explanation. Obtain replacement tracking from the warehouse.'})
    support.file_tracking_reply(service, record['gmail_thread_id'], record['gmail_message_id'], sent_id)
    record['dispatch_followup_required'] = True


def send_waiting_acks() -> dict:
    state = load_state()
    if not any(r.get("status") == "awaiting_reply" and not r.get("ack_sent_at") for r in state["requests"]):
        return {"status": "ok", "acknowledgements_sent": 0, "errors": 0}
    service = support.gmail_service()
    sent_count = errors = 0
    for record in state["requests"]:
        if record.get("status") != "awaiting_reply" or record.get("ack_sent_at"):
            continue
        try:
            parent, _ = original_parent(service, record)
            guard_amendment_age(record)
            sent = send_existing_or_new(service, record, waiting_body(parent, record))
            record["ack_sent_at"] = now_iso()
            record["ack_gmail_message_id"] = sent["id"]
            sent_count += sent["emails_sent"]
        except support.support_protection.ProtectedThreadError:
            continue
        except Exception as exc:
            errors += 1
            record["last_error"] = str(exc)
        save_state(state)
    return {"status": "ok" if not errors else "partial", "acknowledgements_sent": sent_count, "errors": errors}


def outcome_body(parent: dict, record: dict) -> str:
    if record["status"] == "confirmed":
        outcome = half_size_explanation(parent) + f"Good news, order {record['order_number']} has been successfully changed to {record['customer_size']}."
        tracking = record.get('outcome_tracking_number')
        if tracking:
            if not re.fullmatch(r'YT\d{16}', tracking):
                raise ValueError('Verified replacement consignment required')
            outcome += _public_support.expand(f"\n\nIt now has new tracking. You can follow it here:\nhttps://__STORE_DOMAIN__/apps/parcelpanel?nums={tracking}")
    else:
        outcome = (
            "Unfortunately, the parcel could not be changed before dispatch. "
            "Once it arrives, reply here and we'll help with the exchange."
        )
    return _public_support.expand(f"{greeting(parent)}\n\n{outcome}\n\nRegards,\n__SIGNATURE_NAME__")


def notify_outcomes() -> dict:
    state = load_state()
    if not any(r.get("status") in {"confirmed", "declined"} and not r.get("customer_notified_at") for r in state["requests"]):
        return {"status": "ok", "confirmed_emails_sent": 0, "declined_emails_sent": 0, "errors": 0}
    service = support.gmail_service()
    confirmed = declined = errors = 0
    for record in state["requests"]:
        if not selected_record(record) or record.get("status") not in {"confirmed", "declined"} or record.get("customer_notified_at"):
            continue
        status_before = record["status"]
        try:
            parent, _ = original_parent(service, record)
            sent = send_existing_or_new(service, record, outcome_body(parent, record))
            record["outcome"] = status_before
            record["status"] = "customer_notified"
            record["customer_notified_at"] = now_iso()
            record["outcome_gmail_message_id"] = sent["id"]
            confirmed += sent["emails_sent"] if status_before == "confirmed" else 0
            declined += sent["emails_sent"] if status_before == "declined" else 0
        except support.support_protection.ProtectedThreadError:
            continue
        except Exception as exc:
            errors += 1
            record["last_error"] = str(exc)
        save_state(state)
    return {"status": "ok" if not errors else "partial", "confirmed_emails_sent": confirmed, "declined_emails_sent": declined, "errors": errors}


def status_summary() -> dict:
    state = load_state()
    counts: dict[str, int] = {}
    for record in state["requests"]:
        status = str(record.get("status", "unknown"))
        counts[status] = counts.get(status, 0) + 1
    return {"status": "ok", "counts": counts, "total": len(state["requests"])}


def reconcile_pending():
    """No outbound effects. Reconcile before opening the browser or sending an ack."""
    state = load_state()
    active = {'queued_direct', 'queued_question', 'queued_exchange', 'queued_upsell', 'awaiting_reply',
              'direct_sent', 'exchange_sent', 'upsell_sent', 'confirmed', 'declined', 'reconciliation_required'}
    records = [r for r in state['requests'] if r.get('status') in active]
    if not records:
        return {'status': 'ok', 'reconciled': 0, 'needs_review': 0, 'errors': 0}
    service = support.gmail_service()
    reconciled = review = errors = 0
    protected = set()
    for record in records:
        try:
            messages = thread_messages(service, record['gmail_thread_id'])
            if record.get('mode') == 'upsell' and record.get('dispatch_followup_required'):
                continue  # Dedicated Follow-up obligation survives removal from the main Inbox.
            if not any('INBOX' in m.get('labelIds', []) for m in messages):
                record.update(archived_previous_status=record['status'], status='archived_inactive',
                              archived_at=now_iso())
                support_cases.close(record['gmail_thread_id'])
                save_state(state)
                reconciled += 1
                continue
            parent = approved_forward(next(m for m in messages if m['id'] == record['gmail_message_id']), record)
            messages = [parent if m.get('id') == parent['id'] else m for m in messages]
            context = support.customer_context(service, support.customer_identity(parent), {record['gmail_thread_id']: messages})
            if not context.get('complete'):
                raise RuntimeError('Complete related-case history required for reconciliation')
            later = [m for m in messages if not support.is_draft(m)
                     and support.message_timestamp(m) > support.message_timestamp(parent)
                     and not support.is_automated(support.header_map(m))]
            previous = record.get('reconciliation_previous_status') if record['status'] == 'reconciliation_required' else record['status']
            confirmed_ids = {record.get('direct_customer_gmail_message_id'), record.get('outcome_gmail_message_id')}
            expected_core = None
            if previous == 'direct_sent':
                expected_core = direct_completion_body(parent, record).split('\n\n', 2)[1].strip()
            elif previous in {'confirmed', 'declined'} and record.get('reply_validation_version') == 2:
                expected_core = outcome_body(parent, {**record, 'status': previous}).split('\n\n', 2)[1].strip()
            verified_sent = [m for m in later if support.from_support(m) and 'SENT' in m.get('labelIds', [])
                             and support.customer_identity(parent) in {a.lower() for _, a in support.getaddresses([support.header_map(m).get('to', '')])}
                             and (m['id'] in confirmed_ids or (expected_core and expected_core in support.strip_quoted_history(support.extract_body(m.get('payload', {})))))]
            if record.get('whatsapp_message_fingerprint') and verified_sent:
                record.update(status='customer_notified', reconciled_at=now_iso(),
                              outcome_gmail_message_id=verified_sent[-1]['id'])
                support_cases.close(record['gmail_thread_id'])
                reconciled += 1
                save_state(state)
                continue
            known_ids = {record.get(k) for k in ('ack_gmail_message_id', 'direct_customer_gmail_message_id', 'outcome_gmail_message_id')}
            reviewed_ack_ids = set()
            for m in later:
                review = (record.get('acknowledgement_reviews') or {}).get(m['id'])
                if review and not support.from_support(m):
                    support.validate_acknowledgement_review(m, messages, review)
                    reviewed_ack_ids.add(m['id'])
            unknown_replies = [m for m in later if m['id'] not in known_ids | reviewed_ack_ids]
            related_new = [m for t in context.get('threads', []) if t['thread_id'] != record['gmail_thread_id']
                           for m in t['messages'] if not m.get('is_draft') and m['internal_date_ms'] > support.message_timestamp(parent)
                           and m['message_id'] not in known_ids]
            if record.get('notification_context_fingerprint') != context['fingerprint']:
                unknown_replies += related_new
                if any(t.get('earlier_messages_omitted') for t in context.get('threads', []) if t['thread_id'] != record['gmail_thread_id']):
                    unknown_replies.append({'reason': 'related_history_requires_review'})
            if unknown_replies:
                # A later answer is a reason to reconcile, not proof an operation happened.
                record.update(reconciliation_previous_status=previous, status='reconciliation_required',
                              reconciliation_reason='conversation_changed', reconciliation_checked_at=now_iso())
                review += 1
            elif record.get('direct_customer_notified_at') or record.get('customer_notified_at'):
                confirmation_ids = {record.get('direct_customer_gmail_message_id'), record.get('outcome_gmail_message_id')}
                confirmed_mail = [m for m in later if m['id'] in confirmation_ids and support.from_support(m)
                                  and 'SENT' in m.get('labelIds', [])
                                  and support.customer_identity(parent) in {a.lower() for _, a in support.getaddresses([support.header_map(m).get('to', '')])}]
                if record.get('whatsapp_message_fingerprint') and confirmed_mail:
                    record.update(status='customer_notified', reconciled_at=now_iso())
                    reconciled += 1
                    support_cases.close(record['gmail_thread_id'])
                else:
                    raise RuntimeError('Recorded notification not found in actual Sent thread')
        except support.support_protection.ProtectedThreadError:
            protected.add(record['gmail_thread_id'])
            continue
        except Exception as exc:
            errors += 1
            record['last_error'] = 'Reconciliation read failed: ' + type(exc).__name__
        save_state(state)
    review_queue = [{'thread_id': r['gmail_thread_id'], 'message_id': r['gmail_message_id'],
                     'review_reason': 'workflow_reconciliation', 'previous_status': r.get('reconciliation_previous_status')}
                    for r in state['requests'] if r.get('status') == 'reconciliation_required' and r['gmail_thread_id'] not in protected]
    return {'status': 'partial' if errors else 'ok', 'reconciled': reconciled, 'needs_review': len(review_queue),
            'review_queue': review_queue, 'errors': errors}


def live_order_for(record):
    command = ['node', str(ROOT / 'STORE/API/shopify/support-order-lookup.mjs'),
               '--order-number', clean_order_number(record['order_number'])]
    lookup = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if lookup.returncode and 'HTTP 401' in getattr(lookup, 'stderr', ''):
        refreshed = subprocess.run(['node', str(ROOT / 'STORE/API/shopify/shopify-token-refresh.js')],
                                   capture_output=True, timeout=60)
        if refreshed.returncode:
            raise RuntimeError('Shopify authentication recovery failed')
        lookup = subprocess.run(command, capture_output=True, text=True, timeout=90)
    if lookup.returncode:
        raise RuntimeError('Fresh Shopify verification failed')
    data = json.loads(lookup.stdout)
    if not data.get('search_complete') or data.get('resolution') != 'unique':
        raise RuntimeError('Fresh order lookup incomplete or ambiguous')
    return data['orders'][0]


def physical_sampleproduct_lines(order):
    """Warehouse pairs, not paid Shopify units; a lone SampleProduct unit ships as two."""
    if order.get('line_items_complete') is not True:
        raise RuntimeError('Incomplete order line items')
    lines = [dict(item) for item in order['line_items']
             if 'sampleproduct' in item['title'].lower() and 'insole' in item['title'].lower()]
    if any(type(item.get('current_quantity', item.get('quantity'))) is not int or
           item.get('current_quantity', item.get('quantity')) < 0 for item in lines):
        raise RuntimeError('Invalid SampleProduct line quantity')
    for item in lines:
        item['quantity'] = item.get('current_quantity', item['quantity'])
        item['shopify_quantity'] = item['quantity']
    lines = [item for item in lines if item['quantity'] > 0]
    if sum(item['quantity'] for item in lines) == 1:
        next(item for item in lines if item['quantity'] == 1)['quantity'] = 2
    elif len(lines) == 2 and all(item['quantity'] == 1 for item in lines):
        # The verified AUD base offer ships two pairs; the post-purchase
        # discounted product adds one. Never double an ordinary two-line order.
        def price_is(item, field, amount):
            money = item.get(field) or {}
            try:
                return money.get('currencyCode') == 'AUD' and Decimal(money.get('amount', '')) == Decimal(amount)
            except (InvalidOperation, ValueError, TypeError):
                return False
        bases = [item for item in lines if item.get('main_bundle_offer') is True
                 and price_is(item, 'paid_unit_price', '59')
                 and price_is(item, 'original_unit_price', '59')]
        if len(bases) == 1:
            base = bases[0]
            extra = next(item for item in lines if item is not base)
            if (base.get('product_id') and extra.get('product_id')
                    and base['product_id'] != extra['product_id']
                    and extra.get('main_bundle_offer') is False
                    and price_is(extra, 'original_unit_price', '59')
                    and price_is(extra, 'paid_unit_price', '23.60')):
                base['quantity'] = 2
    return lines


def order_allocation(order):
    allocations = {}
    for item in physical_sampleproduct_lines(order):
        # Only explicit men's size labels have a safe deterministic conversion.
        match = re.search(r"(?i)\b(?:men(?:['’]s)?|mens|m)\s*(AU|US)\s*(\d+)\b", item['variant_title'])
        if not match:
            raise RuntimeError('Variant sizing requires explicit verification')
        size = int(match[2]) + (1 if match[1].upper() == 'AU' else 0)
        key = 'US' + str(size)
        allocations[key] = allocations.get(key, 0) + item['quantity']
    return allocations


def guard_existing_bare_size(body, order, record):
    """Stop a name-inferred axis from changing an already matching all-pair order."""
    if re.search(r"(?i)\b(?:men(?:'s)?|women(?:'s)?|male|female)\b", body):
        return
    match = re.search(r"(?i)\b(?:both|all)\b.{0,100}?\bsize\s*(\d{1,2})\b", body)
    if not match:
        return
    requested = int(match[1])
    lines = physical_sampleproduct_lines(order)
    if not lines or sum(line['quantity'] for line in lines) != record['quantity']:
        return
    axes = []
    for axis in ('M', 'W'):
        if all(re.search(rf"(?i)\b{axis}\s*AU\s*{requested}\b", line['variant_title']) for line in lines):
            axes.append(axis)
    proposed = {}
    for item in record['full_order_requirements']:
        size = item['warehouse_size']
        proposed[size] = proposed.get(size, 0) + item['quantity']
    if len(axes) == 1 and order_allocation(order) != proposed:
        raise RuntimeError('Bare requested size already matches every live variant; review the inferred sizing axis')


def reconcile_verified(payload):
    """Close a manually completed action only after live Sent + operational read-back."""
    state = load_state()
    records = [r for r in state['requests'] if r['gmail_thread_id'] == payload['thread_id']
               and r['gmail_message_id'] == payload['message_id']]
    if len(records) != 1 or payload.get('same_case_resolution_reviewed') is not True:
        raise RuntimeError('One exact reviewed case is required')
    record = records[0]
    service = support.gmail_service()
    messages = thread_messages(service, record['gmail_thread_id'])
    parent = next((m for m in messages if m['id'] == record['gmail_message_id']), None)
    if not parent or support.from_support(parent) or support.is_draft(parent):
        raise RuntimeError('Original inbound case is unavailable for reconciliation')
    support.check_customer_context(service, parent, record['gmail_thread_id'], messages, payload.get('customer_context_fingerprint'))
    sent = service.users().messages().get(userId='me', id=payload['resolution_message_id'], format='full').execute()
    recipient = support.customer_identity(parent)
    if ('SENT' not in sent.get('labelIds', []) or not support.from_support(sent)
            or support.is_automated(support.header_map(sent))
            or recipient not in {a.lower() for _, a in support.getaddresses([support.header_map(sent).get('to', '')])}
            or support.message_timestamp(sent) <= support.message_timestamp(parent)):
        raise RuntimeError('No later Sent resolution to this customer')
    actual_body = support.strip_quoted_history(support.extract_body(sent.get('payload', {}))).strip()
    if not payload.get('resolution_text') or payload['resolution_text'].strip() != actual_body:
        raise RuntimeError('Resolution text must match the actual unquoted Sent message')
    if not re.search(r"(?i)\b(?:changed|updated|arranged|confirmed|completed)\b", actual_body):
        raise RuntimeError('A waiting acknowledgement is not a completed resolution')
    if re.search(r"(?i)\b(?:not|never)\s+(?:been\s+)?(?:changed|updated|confirmed|completed)\b|\b(?:will check|still checking|waiting for|we'll check)\b", actual_body):
        raise RuntimeError('Waiting or negative wording cannot close a successful action')
    order = live_order_for(record)
    if not support.order_request_matches(parent, order):
        raise RuntimeError('Order identity unverified')
    previous = record.get('reconciliation_previous_status') if record['status'] == 'reconciliation_required' else record['status']
    warehouse_verified = bool(record.get('whatsapp_message_fingerprint') and
        (previous in {'direct_sent', 'exchange_sent', 'upsell_sent'} or
         (previous == 'confirmed' and record.get('reply_validation_version') == 2 and record.get('whatsapp_reply_fingerprint'))))
    if not warehouse_verified:
        if record.get('mode') in {'exchange', 'thinner'}:
            raise RuntimeError('Order size alone cannot prove a replacement handoff')
        expected = {}
        for item in record['full_order_requirements']:
            expected[item['warehouse_size']] = expected.get(item['warehouse_size'], 0) + item['quantity']
        if order_allocation(order) != expected:
            raise RuntimeError('Actual order does not reflect the complete requested allocation')
    record.update(status='customer_notified', customer_notified_at=now_iso(),
                  outcome_gmail_message_id=sent['id'], reconciliation_evidence='warehouse' if warehouse_verified else 'shopify_allocation',
                  reconciled_at=now_iso())
    record.pop('last_error', None)
    save_state(state)
    support_cases.close(record['gmail_thread_id'])
    later_customer = any(not support.from_support(m) and not support.is_draft(m)
                         and support.message_timestamp(m) > support.message_timestamp(sent) for m in messages)
    return {'status': 'workflow_reconciled' if later_customer else 'resolved_without_reply',
            'thread_id': record['gmail_thread_id'], 'preserve_new_inbound': later_customer, 'emails_sent': 0}


def review_pending(payload):
    """Model-reviewed unrelated replies can unblock a case without a human escalation."""
    if payload.get('same_case_still_unresolved') is not True:
        raise ValueError('Review whether the original request remains unresolved')
    state = load_state()
    records = [r for r in state['requests'] if r['gmail_thread_id'] == payload['thread_id'] and r['gmail_message_id'] == payload['message_id']]
    if len(records) != 1:
        raise RuntimeError('Exact pending case required')
    record = records[0]
    service = support.gmail_service()
    parent, messages = original_parent(service, record, allow_newer_customer=True)
    support.check_customer_context(service, parent, record['gmail_thread_id'], messages, payload.get('customer_context_fingerprint'))
    previous = record.get('reconciliation_previous_status') if record['status'] == 'reconciliation_required' else record['status']
    reviews = payload.get('acknowledgement_reviews') or {}
    for message_id, review in reviews.items():
        message = next((m for m in messages if m['id'] == message_id), None)
        if message is None:
            raise ValueError('Reviewed acknowledgement missing from exact thread')
        support.validate_acknowledgement_review(message, messages, review)
    if payload.get('route') == 'exchange':
        # Reclassify an old, incorrectly queued enquiry without pretending it was
        # declined by the warehouse or deleting its accepted-send history.
        parent, messages = original_parent(service, record)
        if not any('INBOX' in m.get('labelIds', []) for m in messages):
            raise RuntimeError('Archived history is not a new exchange task')
        known_ids = {record.get(k) for k in ('ack_gmail_message_id', 'direct_customer_gmail_message_id', 'outcome_gmail_message_id')}
        if any(support.from_support(m) and 'SENT' in m.get('labelIds', [])
               and support.message_timestamp(m) > support.message_timestamp(parent)
               and m['id'] not in known_ids for m in messages):
            raise RuntimeError('Later support answer requires reconciliation before exchange routing')
        if record.get('mode') not in {'direct', 'question'} or previous not in {'queued_direct', 'queued_question', 'awaiting_reply', 'exchange_required'}:
            raise RuntimeError('Only an unresolved amendment can be rerouted to exchange')
        order = live_order_for(record)
        if not support.order_request_matches(parent, order):
            raise RuntimeError('Exact current order reference required for exchange routing')
        validate_handoff_finances(order)
        times = physical_fulfillment_times(order, physical_sampleproduct_lines(order))
        first = times[0]
        if not amendment_cutoff_reached(first, datetime.fromisoformat(record['requested_at'].replace('Z', '+00:00'))):
            raise RuntimeError('A previously timely accepted handoff needs outcome reconciliation, not cutoff reclassification')
        support.support_protection.assert_thread_actionable(service, record['gmail_thread_id'])
        record.update(status='exchange_required', amendment_previous_status=previous,
                      fulfillment_at=first, auto_send_customer_confirmation=False,
                      exchange_routed_at=now_iso(),
                      exchange_reason='processed_3_business_days_before_request',
                      notification_context_fingerprint=payload['customer_context_fingerprint'],
                      customer_context_fingerprint=payload['customer_context_fingerprint'])
        save_state(state)
        return {'status': 'exchange_required', 'thread_id': record['gmail_thread_id'], 'emails_sent': 0,
                'warehouse_actions': 0, 'next_action': 'Provide verified market-specific exchange process; preserve human drafts'}
    if previous not in {'queued_direct', 'queued_question', 'queued_exchange', 'queued_upsell', 'awaiting_reply', 'direct_sent', 'exchange_sent', 'upsell_sent', 'confirmed', 'declined'}:
        raise RuntimeError('Unknown or completed action cannot be reset by a context review')
    record.update(status=previous, notification_context_fingerprint=payload['customer_context_fingerprint'],
                  customer_context_fingerprint=payload['customer_context_fingerprint'], context_reviewed_at=now_iso())
    if reviews:
        record['acknowledgement_reviews'] = reviews
    save_state(state)
    return {'status': 'pending_reviewed', 'thread_id': record['gmail_thread_id'], 'workflow_status': previous, 'emails_sent': 0}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "command",
        choices=[
            "queue-env",
            "revalidate-env",
            "reconcile",
            "reconcile-env",
            "review-pending-env",
            "send-direct-completions",
            "apply-direct-drafts",
            "send-waiting-acks",
            "notify-outcomes",
            "status",
        ],
    )
    return parser.parse_args()


def exchange_order_context_matches(service, parent, record, order, context):
    """Bind a reviewed receipt follow-up to an exact earlier customer order reference.

    Same sender or an order elsewhere in their history is not enough. The caller
    must identify the reviewed same-issue message, and its fresh context must
    still match. Never manufacture an order reference in the receipt itself.
    """
    evidence = record.get("order_context_evidence") or {}
    if (record.get("mode") != "exchange" or evidence.get("same_issue_verified") is not True
            or not context.get("complete") or not record.get("customer_context_fingerprint")
            or context.get("fingerprint") != record["customer_context_fingerprint"]):
        return False
    thread = next((t for t in context.get("threads", [])
                   if t["thread_id"] == evidence.get("thread_id")), None)
    if not thread or thread.get("earlier_messages_omitted"):
        return False
    if any(m.get("body_truncated") or m.get("intent_truncated") for m in thread["messages"]):
        return False
    messages = support.thread_messages(service, thread["thread_id"])
    source = next((m for m in messages if m.get("id") == evidence.get("message_id")), None)
    if (not source or support.from_support(source) or support.is_draft(source)
            or support.customer_identity(source) != support.customer_identity(parent)
            or support.message_timestamp(source) >= support.message_timestamp(parent)):
        return False
    body, _ = support.authored_body(support.extract_body(source.get("payload", {})), support.header_map(source))
    refs = set(re.findall(r"(?i)\bORD\d+\b", support.header_map(source).get("subject", "") + "\n" + body.upper()))
    number = str(order.get("name") or order.get("order_number") or "").lstrip("#").upper()
    return {r.upper() for r in refs} == {number} and number == record["order_number"]


def physical_fulfillment_times(order, sampleproduct):
    """Read only complete physical allocations, never a gift-card timestamp."""
    if order.get('line_items_complete') is not True:
        raise RuntimeError('Order line-item coverage is incomplete')
    if not sampleproduct or any(type(item.get('unfulfilled_quantity')) is not int or
           not 0 <= item['unfulfilled_quantity'] <= item['shopify_quantity'] or not item.get('id')
           for item in sampleproduct):
        raise RuntimeError('Physical SampleProduct fulfilment allocation is incomplete')
    affected_ids = {item['id'] for item in sampleproduct if item['unfulfilled_quantity'] < item['shopify_quantity']}
    times = []
    for fulfillment in order.get('fulfillments', []):
        if fulfillment.get('status') == 'CANCELLED' or fulfillment.get('requires_shipping') is False:
            continue
        if fulfillment.get('line_allocations_complete') is not True:
            raise RuntimeError('Physical fulfilment line allocation is incomplete')
        if any(item.get('line_item_id') in affected_ids and item.get('quantity', 0) > 0
               for item in fulfillment.get('line_allocations', [])):
            times.append(fulfillment['created_at'])
    if not times:
        raise RuntimeError('Fulfilled SampleProduct pair has no verified physical fulfilment timestamp')
    return sorted(times, key=lambda t: datetime.fromisoformat(t.replace('Z', '+00:00')))


class HandoffReviewRequired(RuntimeError):
    """A deterministic safety hold, not a transient provider failure."""


def validate_handoff_finances(order):
    """A settled, fully allocated shipping-only refund preserves product entitlement."""
    if order.get('cancelled_at') or order.get('financial_status') in {'REFUNDED', 'VOIDED'}:
        raise HandoffReviewRequired('Cancelled/refunded order requires review')
    if order.get('financial_status') != 'PARTIALLY_REFUNDED':
        return
    import support_shopify as shopify
    snapshot = shopify.graphql('''query($id:ID!){order(id:$id){cancelledAt displayFinancialStatus
        totalRefundedSet{presentmentMoney{amount currencyCode}}
        refunds{totalRefundedSet{presentmentMoney{amount currencyCode}}
          refundLineItems(first:250){nodes{quantity} pageInfo{hasNextPage}}
          refundShippingLines(first:250){nodes{subtotalAmountSet{presentmentMoney{amount currencyCode}}
            taxAmountSet{presentmentMoney{amount currencyCode}}} pageInfo{hasNextPage}}
          transactions(first:250){nodes{status kind amountSet{presentmentMoney{amount currencyCode}}}
            pageInfo{hasNextPage}}}}}''', {'id': order['order_id']})['order']
    def money(value):
        if value['currencyCode'] != currency:
            raise HandoffReviewRequired('Refund currency mismatch')
        amount = Decimal(value['amount'])
        if not amount.is_finite() or amount < 0:
            raise HandoffReviewRequired('Invalid refund amount')
        return amount
    currency = snapshot['totalRefundedSet']['presentmentMoney']['currencyCode']
    total = money(snapshot['totalRefundedSet']['presentmentMoney'])
    observed = Decimal('0')
    if snapshot['cancelledAt'] or snapshot['displayFinancialStatus'] != 'PARTIALLY_REFUNDED' or total <= 0 or not snapshot['refunds']:
        raise HandoffReviewRequired('Refund status changed or incomplete')
    for refund in snapshot['refunds']:
        lines, shipping, tx = (refund[k] for k in ('refundLineItems', 'refundShippingLines', 'transactions'))
        if any(c['pageInfo']['hasNextPage'] for c in (lines, shipping, tx)) or lines['nodes'] or not shipping['nodes'] or not tx['nodes']:
            raise HandoffReviewRequired('Refund is not verified shipping-only')
        amount = money(refund['totalRefundedSet']['presentmentMoney'])
        allocated = sum((money(n['subtotalAmountSet']['presentmentMoney']) + money(n['taxAmountSet']['presentmentMoney']) for n in shipping['nodes']), Decimal('0'))
        if any(n['status'] != 'SUCCESS' or n['kind'] != 'REFUND' for n in tx['nodes']):
            raise HandoffReviewRequired('Refund payment is unsettled')
        paid = sum((money(n['amountSet']['presentmentMoney']) for n in tx['nodes']), Decimal('0'))
        if amount != allocated or amount != paid:
            raise HandoffReviewRequired('Refund allocation mismatch')
        observed += amount
    if observed != total:
        raise HandoffReviewRequired('Refund coverage mismatch')


def revalidate_record(service, record):
    """Fresh read-only checks immediately before a warehouse side effect."""
    support.support_protection.assert_thread_actionable(service, record['gmail_thread_id'])
    if record.get("mode") == "thinner":
        thinner.require_available(record["full_order_requirements"])
    parent, messages = original_parent(service, record)
    if any(support.from_support(m) and 'SENT' in m.get('labelIds', [])
           and not support.is_automated(support.header_map(m))
           and support.message_timestamp(m) > support.message_timestamp(parent) for m in messages):
        raise RuntimeError('Later support reply requires reconciliation before warehouse action')
    context = support.check_customer_context(service, parent, record["gmail_thread_id"], messages,
                                   record.get("customer_context_fingerprint"))
    actual_request = support.message_timestamp(parent) / 1000
    queued_request = datetime.fromisoformat(record["requested_at"].replace("Z", "+00:00")).timestamp()
    if abs(actual_request - queued_request) > 120:
        raise RuntimeError("Queued request timestamp does not match the actual Gmail message")
    order = live_order_for(record)
    if not support.order_request_matches(parent, order) and not exchange_order_context_matches(service, parent, record, order, context):
        raise RuntimeError("Exact order reference unavailable; ask for the order number")
    validate_handoff_finances(order)
    if order.get("line_items_complete") is not True:
        raise RuntimeError("Order line-item coverage is incomplete")
    units = sum(item['quantity'] for item in physical_sampleproduct_lines(order))
    body, _ = support.authored_body(support.extract_body(parent.get("payload", {})), support.header_map(parent))
    allocated_units = sum(item["quantity"] for item in record["full_order_requirements"])
    if record.get("mode") == "thinner":
        if not any("INBOX" in m.get("labelIds", []) for m in messages):
            raise RuntimeError("No active Inbox request for a thinner replacement")
        support_drafts.owned(service, messages, parent["id"])
        thinner.verify_request(record, support.resolved_intent(parent, messages), context, support.message_timestamp(parent))
        thinner.verify_allocation(physical_sampleproduct_lines(order), record["full_order_requirements"])
        if allocated_units != record["quantity"]:
            raise RuntimeError("Thinner replacement quantity changed")
        record.update(status="queued_exchange", revalidated_at=now_iso(),
                      whatsapp_prompt=thinner.instruction(record["order_number"], record["full_order_requirements"]))
        return record
    if record.get('mode') == 'upsell':
        if record.get('system_error_source') == 'shop_size_correction':
            if not any('INBOX' in m.get('labelIds', []) for m in messages):
                raise RuntimeError('No current Inbox complaint for the Shop mistake')
            support_drafts.owned(service, messages, parent['id'])
            record['shop_correction_evidence'] = support_shop_correction.validate_replacement(order, record, body)
        else:
            validate_upsell_replacement(order, record, body)
        record.update(status='queued_upsell', revalidated_at=now_iso(),
                      whatsapp_prompt=f"{record['order_number']} 1X {record['warehouse_size']} Please")
        return record
    if record.get("mode") == "exchange":
        receipt = next((m for m in messages if m.get("id") == record.get("receipt_message_id")), None)
        if (not receipt or support.from_support(receipt) or support.is_draft(receipt)
                or support.customer_identity(receipt) != support.customer_identity(parent)):
            raise RuntimeError("Customer return-postage message is absent; retain exchange unsent")
        if not support.attachment_metadata(receipt):
            postage = record.get('return_postage_evidence') or {}
            authored, _ = support.authored_body(support.extract_body(receipt.get('payload', {})), support.header_map(receipt))
            if (postage.get('message_id') != receipt['id']
                    or postage.get('reviewed_return_shipped') is not True
                    or postage.get('kind') not in {'shipped_statement', 'tracking_number'}
                    or not authored.strip() or postage.get('authored_body') != authored
                    or not record.get('customer_context_fingerprint')):
                raise RuntimeError('Exact reviewed return-postage statement or tracking evidence required')
            if postage['kind'] == 'tracking_number':
                number = str(postage.get('tracking_number', ''))
                if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9 -]{5,49}', number) or number not in authored:
                    raise RuntimeError('Return tracking number is absent from the customer-authored message')
        if not 0 < allocated_units == record["quantity"] <= units:
            raise RuntimeError("Replacement quantity exceeds or conflicts with the order")
        record.update(status="queued_exchange", revalidated_at=now_iso(),
            whatsapp_prompt=f"Exchange {record['order_number']}: send {warehouse_requirements_text(record)}")
        return record
    if units != allocated_units:
        raise RuntimeError("Order quantity differs from the queued change; review line scope")
    guard_existing_bare_size(body, order, record)
    sampleproduct = physical_sampleproduct_lines(order)
    if sampleproduct and all(item.get('unfulfilled_quantity') == item['shopify_quantity'] for item in sampleproduct):
        raise RuntimeError('All current SampleProduct pairs are unfulfilled; change size in Shopify, not WhatsApp')
    fulfillment_times = physical_fulfillment_times(order, sampleproduct)
    first = datetime.fromisoformat(fulfillment_times[0].replace('Z', '+00:00'))
    guard_amendment_age({**record, 'fulfillment_status': 'FULFILLED',
                         'fulfillment_at': first.isoformat()})
    status = 'PARTIALLY_FULFILLED' if any(item['unfulfilled_quantity'] > 0 for item in sampleproduct) else 'FULFILLED'
    mode = "direct"
    if status != "UNFULFILLED" and not weekend_direct_window(record["requested_at"]):
        # The 24-hour route is defined by the customer's request time, not a
        # delayed worker retry. The live 3-business-day cutoff above still wins.
        if (datetime.fromisoformat(record['requested_at'].replace('Z', '+00:00')) - first).total_seconds() >= 86400:
            mode = "question"
    record.update(fulfillment_status=status, mode=mode, status="queued_" + mode,
                  revalidated_at=now_iso())
    line = f"{record['order_number']} {warehouse_requirements_text(record)}"
    record["whatsapp_prompt"] = line if mode == "direct" else f"Can #{line.split(' ', 1)[0]} be changed to {line.split(' ', 1)[1]}?"
    return record


class UpsellSizeMismatchError(RuntimeError):
    """Deterministic reviewed-size mismatch; do not retry as a browser outage."""


def upsell_customer_size_matches(value, intended):
    """Accept equivalent explicit men's AU/US labels, not conflicting sizes."""
    label = str(value or '').strip()
    if not re.fullmatch(r"men(?:['\u2019]s)?\s+(?:AU|US)\s*\d+(?:\s*/\s*(?:AU|US)\s*\d+)?", label, re.I):
        return False
    sizes = re.findall(r'(AU|US)\s*(\d+)', label.upper())
    return (len({system for system, _ in sizes}) == len(sizes)
            and all(int(number) + (system == 'AU') == intended for system, number in sizes))


def validate_upsell_replacement(order, record, body):
    """Only an explicitly configured historical upsell exception, not general replacements."""
    expected_sku = _public_support.settings().get('catalogue', {}).get('legacy_upsell_sku')
    if not expected_sku:
        raise RuntimeError('Configure your own historical upsell SKU before using this exception')
    lines = [i for i in order.get('line_items', []) if i.get('requires_shipping') is True
             and 'sampleproduct' in str(i.get('title', '')).lower()
             and not i.get('main_bundle_offer') and i.get('sku') == expected_sku]
    if (order.get('line_items_complete') is not True or len(lines) != 1
            or lines[0].get('quantity') != 1 or lines[0].get('current_quantity') != 1
            or record.get('quantity') != 1
            or record.get('full_order_requirements') != [{'quantity': 1, 'warehouse_size': record['warehouse_size']} ]):
        raise RuntimeError('Exact one-pair historical upsell allocation required')
    title = lines[0].get('variant_title', '')
    us = re.search(r'(?i)\bM\s*US\s*(\d+)\b', title)
    au = re.search(r'(?i)\bM\s*AU\s*(\d+)\b', title)
    intended = int(us.group(1)) if us else int(au.group(1)) + 1 if au else None
    if (intended is None or intended == 5 or record['warehouse_size'] != f'US{intended}'
            or not upsell_customer_size_matches(record.get('customer_size'), intended)):
        raise UpsellSizeMismatchError('Replacement must match the verified intended historical variant size')
    confirmed_size = re.search(r'(?i)\b(?:men[\x27\u2019]?s\s*)?US\s*' + str(intended) + r'\b', body)
    # An ordered-size statement is distinct from the customer's estimate of
    # the wrong pair received. Bind bare sizing to destination and the saved
    # variant; never infer the replacement from the reported received size.
    ordered = re.search(r'(?i)\border(?:ed|\s+in\s+for)\b[^.!?\n]{0,80}?\bsize\s*(\d{1,2})\s+but\s+got\b', body)
    country = order.get('destination_country_code')
    system = 'AU' if country == 'AU' else 'US'
    ordered_size_confirmed = bool(
        ordered and country and not re.search(r'(?i)\b(?:women|refund|cancel|instead|replace\s+with)\b', body)
        and int(ordered[1]) + (system == 'AU') == intended
        and re.search(rf'(?i)\bM\s*{system}\s*{ordered[1]}\b', title))
    # Replacing the known misconfigured small upsell does not require customers
    # to repeat a numeric size already verified on that historical order line.
    # Do not use this fallback for a new/conflicting size or refund instruction.
    recorded_size_replacement = (
        not re.search(r'(?i)\b(?:AU|US)\s*\d|\bsize\s*(?:is\s*)?\d|'
                      r'\b(?:replace\w*|instead|need|want)\b[^.!?\n]{0,50}\d|'
                      r'\b(?:cancel\w*|refund\w*)\b', body)
        and re.search(r'(?i)\b(?:wrong|incorrect)\b', body)
        and re.search(r'(?i)\bsmall\b', body)
        and re.search(r'(?i)\breplace(?:ment)?\b', body))
    if not confirmed_size and not recorded_size_replacement and not ordered_size_confirmed:
        raise UpsellSizeMismatchError('Current customer request must independently confirm the intended US size')


def main() -> int:
    args = parse_args()
    if args.command == "revalidate-env":
        return execute_command(args)  # Read-only; sender owns the state lock.
    with file_lock(STATE_PATH):
        return execute_command(args)


def execute_command(args) -> int:
    if args.command == 'reconcile':
        result = reconcile_pending()
    elif args.command == 'reconcile-env':
        result = reconcile_verified(json.loads(os.environ['STORE_SIZE_RECONCILE_PAYLOAD']))
    elif args.command == 'review-pending-env':
        result = review_pending(json.loads(os.environ['STORE_SIZE_RECONCILE_PAYLOAD']))
    elif args.command == "revalidate-env":
        value = os.environ.get("STORE_SIZE_CHANGE_VALIDATE_PAYLOAD", "")
        if not value: raise ValueError("STORE_SIZE_CHANGE_VALIDATE_PAYLOAD is required")
        try:
            result = revalidate_record(support.gmail_service(), json.loads(value))
        except support.support_protection.ProtectedThreadError:
            result = {'status': 'protected_sos', 'sends': 0}
        except UpsellSizeMismatchError:
            result = {'status': 'blocked', 'errors': 1, 'error_code': 'upsell_size_mismatch', 'sends': 0}
        except thinner.UnavailableSize:
            result = {'status': 'blocked', 'errors': 1, 'error_code': 'thinner_size_unavailable',
                      'retryable': False, 'sends': 0}
        except HandoffReviewRequired:
            result = {'status': 'blocked', 'errors': 1, 'error_code': 'order_financial_review_required',
                      'retryable': False, 'sends': 0}
    elif args.command == "queue-env":
        value = os.environ.get("STORE_SIZE_CHANGE_PAYLOAD", "")
        if not value:
            raise ValueError("STORE_SIZE_CHANGE_PAYLOAD is required")
        result = queue(json.loads(value))
    elif args.command in {"send-direct-completions", "apply-direct-drafts"}:
        result = send_direct_completions()
    elif args.command == "send-waiting-acks":
        result = send_waiting_acks()
    elif args.command == "notify-outcomes":
        result = notify_outcomes()
    else:
        result = status_summary()
    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 1 if result.get("errors") or result.get("status") == "partial" else 0


if __name__ == "__main__":
    raise SystemExit(main())
