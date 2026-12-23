#!/usr/bin/env python3
"""Checkpointed CWILL pickup and failed-delivery notices. API phases use Gateway exec.

Consumer: email-support/references/cwill-recovery.md and the authorised pickup job.
The order window is exhaustive; Shopify's shipping flags never filter the scan.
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
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import formataddr, getaddresses
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import sys

from support_runtime import action_id, atomic_json, file_lock, now_iso, send_verified
from support_customer_copy import tracking_number_label
from support_shopify import graphql, order_by_id, order_by_number

WORKSPACE = Path(__file__).resolve().parents[3]
RUNS = WORKSPACE / "logs/pickup-notices/runs"
NOTICE_LEDGER = RUNS.parent / "notices.json"
NOTICE_STATUSES = {"READY_FOR_PICKUP", "FAILED_ATTEMPT"}
GOFO_PHONE = "+1 949 688-6032"
GOFO_EMAIL = "cs@mail.gofo.com"
UNSUPPORTED_FAILED_ATTEMPT = (
    "Failed delivery requires verified GOFO US consignment and contact details; review other couriers"
)


def module_at(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


tracking_api = module_at("pickup_tracking_api", WORKSPACE / "STORE/API/parcelpanel/parcelpanel-tracking.py")


def run_path(run_id):
    if not re.fullmatch(r"\d{8}T\d{6}Z", run_id):
        raise ValueError("Use the exact run ID returned by begin")
    return RUNS / run_id


def read_json(path):
    return json.loads(Path(path).read_text())


def order_key(order):
    key = str(order["id"]).rsplit("/", 1)[-1]
    if not key.isdigit():
        raise ValueError("Invalid Shopify order identity")
    return key


def begin(order_numbers=None):
    started = datetime.now(timezone.utc).replace(microsecond=0)
    run_id = started.strftime("%Y%m%dT%H%M%SZ")
    folder = run_path(run_id)
    folder.mkdir(parents=True, mode=0o700, exist_ok=False)
    cutoff = started - timedelta(days=30)
    state = {"version": 1, "run_id": run_id, "started_at": started.isoformat(),
             "cutoff": cutoff.isoformat(), "shopify_complete": False, "orders": 0,
             "scope": "manual_orders" if order_numbers else "rolling_30_days"}
    atomic_json(folder / "state.json", state)
    orders, cursor, seen = [], None, set()
    query = '''query($q:String!,$cursor:String){orders(first:100,after:$cursor,query:$q,sortKey:CREATED_AT){
        nodes{id name createdAt updatedAt email cancelledAt displayFinancialStatus
        customer{email firstName lastName} shippingAddress{countryCode:countryCodeV2}
        fulfillments{status trackingInfo{number company url}}}
        pageInfo{hasNextPage endCursor}}}'''
    # Quote UTC timestamps: unquoted colons are search syntax, while bare dates
    # use the shop timezone rather than UTC. The exact interval is checked too.
    lower = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")
    upper = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    search = f'created_at:>="{lower}" created_at:<="{upper}"'
    with file_lock(folder / "state.json"):
        if order_numbers:
            exact = list(dict.fromkeys(str(n).lstrip('#').upper() for n in order_numbers))
            for number in exact:
                order = order_by_number(number)
                created = datetime.fromisoformat(order['createdAt'].replace('Z', '+00:00'))
                if not cutoff <= created <= started:
                    raise ValueError('Requested order is outside the 30-day courtesy window')
                orders.append(order)
            atomic_json(folder / 'orders.json', orders)
            state.update(orders=len(orders), requested_orders=exact, shopify_complete=True,
                         shopify_finished_at=now_iso())
            atomic_json(folder / 'state.json', state)
            return summary(run_id)
        while True:
            page = graphql(query, {"q": search, "cursor": cursor})["orders"]
            for order in page["nodes"]:
                if order["id"] in seen:
                    raise RuntimeError("Shopify pagination duplicated an order; coverage unverified")
                created = datetime.fromisoformat(order["createdAt"].replace("Z", "+00:00"))
                seen.add(order["id"])
                if not cutoff <= created <= started:
                    raise RuntimeError("Shopify did not respect the exact rolling order-date window")
                orders.append(order)
            atomic_json(folder / "orders.json", orders)
            state.update(orders=len(orders), boundary_exclusions=len(seen) - len(orders), last_page_at=now_iso())
            atomic_json(folder / "state.json", state)
            if not page["pageInfo"]["hasNextPage"]:
                break
            next_cursor = page["pageInfo"]["endCursor"]
            if not next_cursor or next_cursor == cursor:
                raise RuntimeError("Shopify pagination did not advance")
            cursor = next_cursor
        state.update(shopify_complete=True, shopify_finished_at=now_iso())
        atomic_json(folder / "state.json", state)
    return summary(run_id)


def fetch_one(order, attempts=0):
    try:
        # The tracking client owns connection/status retries and its full budget.
        # Do not multiply that budget with another immediate per-order loop.
        raw = tracking_api.fetch_tracking(order_number=order["name"], order_id=None)
        safe = tracking_api.privacy_safe_result(raw,
            (order.get("shippingAddress") or {}).get("countryCode"), order["name"], None)
        if not safe["requested_order_match"] or str(raw["order"].get("order_id")) != order_key(order):
            raise ValueError("CWILL returned a different order; coverage unverified")
        return {"checked_at": now_iso(), "attempts": attempts + 1,
                "outcome": "read", "tracking": safe, "raw": raw}
    except Exception as exc:
        not_found = isinstance(exc, tracking_api.ParcelPanelError) and str(exc) == "Order not found in ParcelPanel"
        # Do not persist arbitrary HTTP response bodies, URLs, or protected values.
        reason = "not_in_cwill" if not_found else (
            "proxy_auth_expired" if "407" in str(exc) else type(exc).__name__)
        return {"checked_at": now_iso(), "attempts": attempts + 1,
                "outcome": "not_found" if not_found else "error", "error": reason}


def scan_batch(run_id, limit=120, workers=4, retry_errors=False):
    folder = run_path(run_id)
    with file_lock(folder / "state.json"):
        state = read_json(folder / "state.json")
        if not state["shopify_complete"]:
            raise RuntimeError("Shopify pagination is incomplete; do not scan a partial order set")
        pending = []
        for order in read_json(folder / "orders.json"):
            path = folder / "tracking" / (order_key(order) + ".json")
            previous = read_json(path) if path.exists() else {}
            if not previous or (retry_errors and previous.get("outcome") == "error" and previous.get("attempts", 0) < 3):
                pending.append((order, previous.get("attempts", 0)))
            if len(pending) >= limit:
                break
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(fetch_one, order, attempts): order for order, attempts in pending}
            for future in as_completed(futures):
                order = futures[future]
                atomic_json(folder / "tracking" / (order_key(order) + ".json"), future.result())
        state.update(last_batch_at=now_iso())
        atomic_json(folder / "state.json", state)
    return summary(run_id)


def summary(run_id):
    folder = run_path(run_id)
    state = read_json(folder / "state.json")
    outcomes, statuses, ready, failed, actionable = Counter(), Counter(), [], [], []
    names = {order_key(o): o["name"].lstrip("#").upper() for o in read_json(folder / "orders.json")}
    identity_errors = 0
    for path in (folder / "tracking").glob("*.json"):
        item = read_json(path)
        outcomes[item["outcome"]] += 1
        if item["outcome"] == "read":
            actual_order = item["raw"]["order"]
            identity_errors += int(str(actual_order.get("order_id")) != path.stem
                or str(actual_order.get("order_number") or "").lstrip("#").upper() != names.get(path.stem))
        ships = item.get("tracking", {}).get("shipments", [])
        statuses.update(s.get("status") or "UNKNOWN" for s in ships)
        if any(s.get("status") == "READY_FOR_PICKUP" for s in ships):
            ready.append(path.stem)
        if any(s.get('status') == 'FAILED_ATTEMPT' for s in ships):
            failed.append(path.stem)
        if any(s.get('status') in NOTICE_STATUSES for s in ships):
            actionable.append(path.stem)
    result = {**state, "lookup_outcomes": dict(outcomes), "unread": state["orders"] - sum(outcomes.values()),
              "shipment_statuses": dict(statuses), "pickup_ready_orders": len(ready),
              "failed_attempt_orders": len(failed), "courtesy_candidate_orders": len(actionable)}
    result["identity_errors"] = identity_errors
    result["cwill_complete"] = bool(state["shopify_complete"] and result["unread"] == 0
                                    and not outcomes["error"] and not identity_errors)
    if (folder / "cases").exists():
        cases = [read_json(p) for p in (folder / "cases").glob("*.json")]
        result["case_outcomes"] = dict(Counter(c["status"] for c in cases))
        result["notices_sent_this_run"] = sum(c.get("send_result", {}).get("emails_sent", 0) for c in cases)
    atomic_json(folder / "coverage.json", result)
    return result


def mail_api():
    return module_at("pickup_support_mail", Path(__file__).with_name("support-inbox-drafts.py"))


def recipient(order):
    address = str(order.get("email") or "").strip().lower()
    # Header-safe exact address only, never a display name or a second recipient.
    if not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", address):
        raise ValueError("Order has no valid single customer email")
    return address


def eligible_shipments(order, item):
    if item.get("outcome") != "read":
        raise ValueError("No successful CWILL read")
    if order.get("cancelledAt") or order.get("displayFinancialStatus") in {"REFUNDED", "VOIDED"}:
        raise ValueError("Cancelled, refunded or void order")
    safe, raw = item["tracking"], item["raw"]["order"]
    if not all(safe.get(k) for k in ("requested_order_match", "expected_country_match", "supported_destination")):
        raise ValueError("Order or destination identity is unverified")
    if not (order.get("shippingAddress") or {}).get("countryCode"):
        raise ValueError("Missing Shopify destination")
    if str(raw.get("order_id")) != order_key(order):
        raise ValueError("CWILL order ID differs from Shopify")
    if str((raw.get("customer") or {}).get("email") or "").strip().lower() != recipient(order):
        raise ValueError("CWILL customer differs from the Shopify order recipient")
    found = {}
    for index, ship in enumerate(safe["shipments"]):
        if ship.get("status") not in NOTICE_STATUSES:
            continue
        mile = ship.get("last_mile") or {}
        # A domestic AusPost consignment may itself be the local shipment.
        # CWILL can omit last_mile or incorrectly identify that same number
        # as USPS. Use only its explicit official AusPost carrier evidence,
        # with matching live pickup events, never an inferred tracking URL.
        raw_ships = raw.get("shipments") or []
        physical = raw_ships[index] if index < len(raw_ships) else {}
        carrier = physical.get("carrier") or {}
        number = str(physical.get("tracking_number") or "").strip()
        verified, _ = tracking_api.verify_last_mile_url(
            carrier_code=carrier.get("code"), carrier_name=carrier.get("name"),
            carrier_url=carrier.get("url"))
        if ((order.get("shippingAddress") or {}).get("countryCode") == "AU"
                and tracking_api.normalise(carrier.get("code")) in
                    {"australia-post", "australiapost", "auspost"}
                and verified and number and number in carrier["url"]
                and physical.get("status") == "READY_FOR_PICKUP"
                and any(event.get("status") == "READY_FOR_PICKUP"
                        for event in physical.get("checkpoints", []))):
            mile = {"url_verified": True, "carrier_url": carrier["url"],
                    "carrier_name": carrier["name"], "tracking_number": number}
        elif ((order.get("shippingAddress") or {}).get("countryCode") == "AU"
                and tracking_api.normalise(mile.get("carrier_name")) not in
                    {"australia-post", "australiapost", "auspost"}):
            raise ValueError("Australian pickup shipment lacks verified AusPost evidence")
        tracking = str(mile.get("tracking_number") or "").strip()
        if (not mile.get("url_verified") or not mile.get("carrier_url") or not mile.get("carrier_name")
                or not re.fullmatch(r"[A-Za-z0-9-]{6,80}", tracking)):
            raise ValueError("Pickup shipment lacks verified official local-carrier details")
        failed_attempt = ship['status'] == 'FAILED_ATTEMPT'
        if failed_attempt and ((order.get('shippingAddress') or {}).get('countryCode') != 'US'
                or tracking_api.normalise(mile.get('carrier_name')) != 'gofo'
                or not tracking.startswith('GFUS') or tracking not in mile['carrier_url']):
            raise ValueError(UNSUPPORTED_FAILED_ATTEMPT)
        key = action_id("failed-attempt-shipment" if failed_attempt else "pickup-shipment", order["id"], tracking.upper())
        found[key] = {"key": key, "tracking_number": tracking, "carrier_name": mile["carrier_name"],
                      "carrier_url": mile["carrier_url"]}
        if failed_attempt:
            found[key].update(notice_type='failed_attempt', contact_phone=GOFO_PHONE, contact_email=GOFO_EMAIL)
    return list(found.values())


def gmail_context(service, mail, order, cutoff):
    address = recipient(order)
    number = str(order["name"]).lstrip("#")
    if not re.fullmatch(r"ORD\d+", number):
        raise ValueError("Unexpected order reference")
    after = int(datetime.fromisoformat(cutoff).timestamp()) - 86400
    query = f'after:{after} {{from:{address} to:{address} "{number}"}}'
    ids, token = set(), None
    while True:
        result = service.users().messages().list(userId="me", q=query, includeSpamTrash=True,
            maxResults=100, **({"pageToken": token} if token else {})).execute()
        ids.update(m["id"] for m in result.get("messages", []))
        token = result.get("nextPageToken")
        if not token:
            break
        if len(ids) >= 1000:
            raise RuntimeError("Customer history exceeds bounded review; do not send")
    context = []
    for message_id in sorted(ids):
        # Enforce owner/security holds on related conversations before using
        # their content or creating a separate courtesy email.
        meta = service.users().messages().get(userId='me', id=message_id, format='minimal').execute()
        mail.support_protection.assert_thread_actionable(service, meta['threadId'])
        message = service.users().messages().get(userId="me", id=message_id, format="full").execute()
        if mail.is_draft(message):
            raise ValueError('Related customer draft requires review before a courtesy notice')
        headers = mail.header_map(message)
        body, _ = mail.authored_body(mail.extract_body(message.get("payload", {})), headers)
        context.append({"id": message_id, "thread_id": message.get("threadId"),
            "date": message.get("internalDate"), "labels": message.get("labelIds", []),
            "from": headers.get("from", ""), "to": headers.get("to", ""),
            "subject": headers.get("subject", ""), "body": body})
    return sorted(context, key=lambda m: (int(m.get("date") or 0), m["id"]))


def context_hash(context):
    # Inbox/read-label changes do not change the customer's authored context.
    return action_id([{k: m[k] for k in ("id", "from", "to", "subject", "body")} for m in context])


def previous_notice(context, order, ship):
    """Only a Sent collection notice about this shipment is duplicate evidence.

    Unrelated marketing/support history is never an exclusion. Ambiguous pickup
    prose is held for review instead of being counted as a verified prior notice.
    """
    matched, ambiguous = [], []
    for item in context:
        to = {a.lower() for _, a in getaddresses([item["to"]])}
        sender = {a.lower() for _, a in getaddresses([item["from"]])}
        if "SENT" not in item["labels"] or recipient(order) not in to or _public_support.expand("__SUPPORT_EMAIL__") not in sender:
            continue
        body = item["body"]
        if ship["tracking_number"].casefold() not in body.casefold():
            continue
        if ship.get('notice_type') == 'failed_attempt':
            if (re.search(r'(?i)\bcontact\s+(?:GOFO|the courier)\b', body)
                    and re.search(r'(?i)delivery|collection|pick.?up', body)):
                (matched if (GOFO_EMAIL in body or GOFO_PHONE in body)
                 else ambiguous).append(item['id'])
            continue
        collection = re.search(r"(?i)ready for (?:collection|pickup)|ready to collect|awaiting collection|available for (?:collection|pickup)", body)
        if not collection:
            continue
        if (item["subject"].strip().casefold() == _public_support.expand("your __STORE_NAME__ order is ready for collection").casefold()
                and not re.search(r"(?i)\b(?:not|isn't|wasn't|no longer)\s+(?:yet\s+)?ready", body)):
            matched.append(item["id"])
        else:
            ambiguous.append(item["id"])
    return {"verified": matched, "review": ambiguous}


def prepare(run_id, limit=10, retry_blocked=False):
    folder = run_path(run_id)
    if not summary(run_id)["cwill_complete"]:
        raise RuntimeError("Complete CWILL coverage is required before preparing notices")
    state = read_json(folder / "state.json")
    mail = mail_api()
    service = mail.gmail_service()
    handled = 0
    with file_lock(folder / "state.json"):
        for original in read_json(folder / "orders.json"):
            scanned = read_json(folder / "tracking" / (order_key(original) + ".json"))
            if not any(s.get("status") in NOTICE_STATUSES for s in scanned.get("tracking", {}).get("shipments", [])):
                continue
            path = folder / "cases" / (order_key(original) + ".json")
            previous = read_json(path) if path.exists() else {}
            retryable = {"preparing", "blocked", "preflight_changed"}
            if previous and not (retry_blocked and previous["status"] in retryable):
                continue
            case = {"order_id": original["id"], "order_number": original["name"], "status": "preparing",
                    "created_at": original["createdAt"],
                    "preparation_attempts": previous.get("preparation_attempts", 0) + 1}
            if previous:
                atomic_json(folder / "previous-cases" / (order_key(original) + f"-{case['preparation_attempts'] - 1}.json"), previous)
            atomic_json(path, case)
            try:
                current = order_by_id(original["id"])
                latest = fetch_one(current)
                atomic_json(folder / "refresh" / (order_key(current) + ".json"), latest)
                ships = eligible_shipments(current, latest)
                case.update(order_updated_at=current["updatedAt"], recipient=recipient(current),
                            shipments=ships, refreshed_at=latest["checked_at"])
                if not ships:
                    case["status"] = "no_longer_pickup"
                else:
                    context = gmail_context(service, mail, current, state["cutoff"])
                    duplicates = {s["key"]: previous_notice(context, current, s) for s in ships}
                    pending = [s for s in ships if not duplicates[s["key"]]["verified"]]
                    case.update(context=context, context_hash=context_hash(context), prior_notices=duplicates,
                                pending_shipments=pending)
                    case["status"] = ("already_notified" if not pending else
                        "needs_duplicate_review" if any(duplicates[s["key"]]["review"] for s in pending) else "needs_review")
            except Exception as exc:
                case.update(status="blocked", error_type=type(exc).__name__, blocked_at=now_iso())
                if isinstance(exc, ValueError):
                    case["reason"] = str(exc)
            atomic_json(path, case)
            handled += 1
            if handled >= limit:
                break
    return summary(run_id)


def body_for(order, ships):
    if any(s.get('notice_type') == 'failed_attempt' for s in ships):
        lines = ['Hello,', '', _public_support.expand(f"I'm sorry the courier couldn't complete delivery of your __STORE_NAME__ order {order['name']}.")]
        for ship in ships:
            if ship.get('notice_type') == 'failed_attempt':
                lines.extend(['', 'Please contact the courier with your tracking number to confirm the delivery details and arrange another delivery attempt.',
                    '', f"Phone: {ship['contact_phone']}", f"Email: {ship['contact_email']}",
                    '', f"Tracking number: {ship['tracking_number']}", ship['carrier_url']])
            else:
                lines.extend(['', 'Your parcel is ready for collection. Please follow the collection instructions on the official tracking page:',
                              f"{tracking_number_label(ship['carrier_name'])}: {ship['tracking_number']}", ship['carrier_url']])
        lines.extend(['', 'If you need any further help, please reply to this email.'])
        return '\n'.join(lines)
    lines = ["Hello,", "", _public_support.expand(f"Your __STORE_NAME__ order {order['name']} is ready for collection at a local post office or collection point."), "",
             "You can view the collection details on the official carrier tracking page:"]
    for ship in ships:
        lines.extend(["", f"{tracking_number_label(ship['carrier_name'])}: {ship['tracking_number']}", ship["carrier_url"]])
    lines.extend(["", "Please follow the collection instructions shown on the tracking page."])
    return "\n".join(lines)


def notice_subject(ships):
    if any(s.get('notice_type') == 'failed_attempt' for s in ships):
        return _public_support.expand("Your __STORE_NAME__ delivery needs your attention")
    return _public_support.expand("Your __STORE_NAME__ order is ready for collection")


def message_for(mail, order, ships):
    body = mail.validate_plain_reply(body_for(order, ships))
    body = mail.ensure_support_signature(body)
    message = EmailMessage(policy=policy.SMTP)
    message["From"] = formataddr((_public_support.expand("__STORE_NAME__®"), mail.SUPPORT_EMAIL))
    message["To"] = recipient(order)
    message["Subject"] = notice_subject(ships)
    message.set_content(body, charset="utf-8")
    message.add_alternative(mail.build_html_reply(body), subtype="html", charset="utf-8")
    return message.as_bytes()


def review_blocked_exclusion(folder, key, case):
    """Record a no-notice decision, never approval to send from a blocked case."""
    if case.get("reason") != UNSUPPORTED_FAILED_ATTEMPT or not case.get("blocked_at"):
        raise ValueError("Only a freshly prepared failed-attempt carrier block can use this exclusion")
    path = folder / "blocked-review" / (key + ".json")
    if not path.is_file():
        raise ValueError("Save the exact, freshly reviewed official carrier evidence before excluding")
    proof = read_json(path)
    if (proof.get("disposition") != "exclude_no_action"
            or proof.get("order_id") != case["order_id"]
            or not str(proof.get("evidence") or "").strip()
            or not str(proof.get("reason") or "").strip()
            or not proof.get("checked_at")):
        raise ValueError("Carrier evidence does not establish a reviewed no-action disposition for this case")
    if not (datetime.fromisoformat(case["blocked_at"]) <= datetime.fromisoformat(proof["checked_at"])
            <= datetime.now(timezone.utc)):
        raise ValueError("Recheck carrier evidence after the case was blocked")
    latest = read_json(folder / "refresh" / (key + ".json"))
    physical = latest["raw"]["order"].get("shipments") or []
    candidates = [
        (index, ship["status"]) for index, ship in enumerate(latest["tracking"]["shipments"])
        if ship.get("status") in NOTICE_STATUSES
    ]
    if (not candidates or any(status != "FAILED_ATTEMPT" or index >= len(physical)
                              for index, status in candidates)):
        raise ValueError("A mixed or unverifiable shipment case cannot use this exclusion")
    expected = [str(physical[index].get("tracking_number") or "").strip() for index, _ in candidates]
    shipments = proof.get("shipments")
    if not isinstance(shipments, list) or not all(isinstance(ship, dict) for ship in shipments):
        raise ValueError("Record separate official carrier evidence for every failed-attempt shipment")
    matched = [str(ship.get("source_tracking") or "").strip() for ship in shipments]
    if not all(expected) or Counter(expected) != Counter(matched):
        raise ValueError("Carrier evidence does not match all refreshed failed-attempt shipments")
    for ship in shipments:
        url = str(ship.get("carrier_url") or "")
        consignment = str(ship.get("consignment") or "")
        verified, _ = tracking_api.verify_last_mile_url(
            carrier_code=ship.get("carrier_code"), carrier_name=ship.get("carrier_name"), carrier_url=url)
        if not (verified and consignment and consignment in url and str(ship.get("event") or "").strip()):
            raise ValueError("Each shipment needs an exact official carrier link, consignment and observed event")
    return {"path": str(path.relative_to(folder)), "proof": proof}


def review(run_id, order_ids, decision, reason):
    folder = run_path(run_id)
    if not reason.strip():
        raise ValueError("Record the evidence-based review decision")
    with file_lock(folder / "state.json"):
        for key in order_ids:
            if not key.isdigit():
                raise ValueError("Numeric Shopify order ID required")
            path = folder / "cases" / (key + ".json")
            case = read_json(path)
            if case["status"] == "blocked" and decision == "exclude":
                evidence = review_blocked_exclusion(folder, key, case)
                case.update(status="excluded_after_review",
                            review={"decision": decision, "reason": reason, "at": now_iso(),
                                    "carrier_evidence": evidence})
                atomic_json(path, case)
                continue
            if case["status"] not in {"needs_review", "needs_duplicate_review"}:
                raise ValueError("Only a prepared, unacted case can be reviewed")
            if decision == "approve" and case["status"] == "needs_duplicate_review":
                raise ValueError("Ambiguous prior notice requires reconciliation, not automatic approval")
            case.update(status="approved" if decision == "approve" else "excluded_after_review",
                        review={"decision": decision, "reason": reason, "at": now_iso(),
                                "context_hash": case["context_hash"]})
            atomic_json(path, case)
    return summary(run_id)


def notice_action(case):
    return ["pickup-notice-v2", case["order_id"], sorted(s["key"] for s in case["pending_shipments"])]


def send_batch(run_id, limit=5):
    folder = run_path(run_id)
    if not summary(run_id)["cwill_complete"]:
        raise RuntimeError("Cannot send without complete scan coverage")
    state = read_json(folder / "state.json")
    mail = mail_api()
    service = mail.gmail_service()
    handled = 0
    with file_lock(NOTICE_LEDGER):
        notices = read_json(NOTICE_LEDGER) if NOTICE_LEDGER.exists() else {"version": 1, "shipments": {}}
        for path in sorted((folder / "cases").glob("*.json")):
            case = read_json(path)
            if case["status"] not in {"approved", "send_unverified"}:
                continue
            ships = case["pending_shipments"]
            action = notice_action(case)
            current = {"id": case["order_id"], "name": case["order_number"], "email": case["recipient"]}
            raw = message_for(mail, current, ships)

            def preflight():
                if datetime.fromisoformat(case["created_at"].replace("Z", "+00:00")) < datetime.now(timezone.utc) - timedelta(days=30):
                    raise ValueError("Order has aged outside the 30-day notice window")
                latest_order = order_by_id(case["order_id"])
                if (latest_order["updatedAt"] != case["order_updated_at"]
                        or recipient(latest_order) != case["recipient"]):
                    raise ValueError("Order changed after review")
                latest = fetch_one(latest_order)
                atomic_json(folder / "presend" / (order_key(latest_order) + ".json"), latest)
                live = {s["key"]: s for s in eligible_shipments(latest_order, latest)}
                if any(live.get(s["key"]) != s for s in ships):
                    raise ValueError("Pickup status or local-carrier details changed after review")
                context = gmail_context(service, mail, latest_order, state["cutoff"])
                if context_hash(context) != case["review"]["context_hash"]:
                    raise ValueError("Customer context changed after review")
                for ship in ships:
                    prior = previous_notice(context, latest_order, ship)
                    if prior["verified"] or prior["review"] or ship["key"] in notices["shipments"]:
                        raise ValueError("Shipment has prior or ambiguous notice evidence")

            try:
                result = send_verified(service, raw, action, before_send=preflight,
                                       reconcile_only=case["status"] == "send_unverified")
                for ship in ships:
                    notices["shipments"][ship["key"]] = {"order_id": case["order_id"], "message_id": result["id"],
                                               "action": action, "verified_at": now_iso()}
                atomic_json(NOTICE_LEDGER, notices)
                case.update(status="sent_verified", send_result=result, sent_verified_at=now_iso(),
                            mime_sha256=hashlib.sha256(raw).hexdigest())
            except ValueError as exc:
                case.update(status="preflight_changed", reason=str(exc))
            except Exception as exc:
                # The send primitive's intent ledger owns retries/reconciliation.
                case.update(status="send_unverified", error_type=type(exc).__name__)
                atomic_json(path, case)
                raise
            atomic_json(path, case)
            handled += 1
            if handled >= limit:
                break
    return summary(run_id)


def verify_run(run_id):
    """Read every new Sent copy again and account for every pickup candidate."""
    folder = run_path(run_id)
    coverage = summary(run_id)
    cases = [read_json(path) for path in (folder / "cases").glob("*.json")]
    mail = mail_api()
    service = mail.gmail_service()
    verified_ids = []
    for case in cases:
        if case["status"] != "sent_verified":
            continue
        message_id = case["send_result"]["id"]
        actual = service.users().messages().get(userId="me", id=message_id, format="raw").execute()
        # Verify recipient, subject and MIME against the original send intent,
        # not today's template. Reconciliation cannot create a new email.
        raw = base64.urlsafe_b64decode(actual["raw"])
        received = BytesParser(policy=policy.SMTP).parsebytes(raw)
        if (getaddresses(received.get_all("To", [])) != [("", recipient({"email": case["recipient"]}))]
                or str(received["Subject"]).strip() != notice_subject(case["pending_shipments"])):
            raise RuntimeError("Final Gmail Sent recipient or subject differs from reviewed notice; do not resend")
        verified = send_verified(service, raw,
                               notice_action(case), reconcile_only=True)
        if verified["id"] != message_id:
            raise RuntimeError("Final Gmail Sent copy differs from verified notice; do not resend")
        verified_ids.append(message_id)
    terminal = {"sent_verified", "already_notified", "no_longer_pickup", "excluded_after_review"}
    complete = (coverage["cwill_complete"] and len(cases) == coverage["courtesy_candidate_orders"]
                and all(c["status"] in terminal for c in cases))
    report = {**coverage, "completed_at": now_iso(), "sent_copies_reverified": len(verified_ids),
              "all_current_pickup_orders_accounted": complete,
              "all_current_courtesy_orders_accounted": complete,
              "remaining_case_outcomes": dict(Counter(c["status"] for c in cases if c["status"] not in terminal))}
    atomic_json(folder / "completion.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    begin_cmd = commands.add_parser("begin")
    begin_cmd.add_argument('--orders', nargs='+', help='Explicit manual order scope only; default is the complete rolling 30-day scan')
    scan = commands.add_parser("scan-batch")
    scan.add_argument("--run", required=True)
    scan.add_argument("--limit", type=int, choices=range(1, 251), default=120, metavar="1..250")
    scan.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    scan.add_argument("--retry-errors", action="store_true")
    status = commands.add_parser("status")
    status.add_argument("--run", required=True)
    verify = commands.add_parser("verify")
    verify.add_argument("--run", required=True)
    for name in ("prepare", "send-batch"):
        command = commands.add_parser(name)
        command.add_argument("--run", required=True)
        command.add_argument("--limit", type=int, choices=range(1, 51), default=5)
        if name == "prepare":
            command.add_argument("--retry-blocked", action="store_true")
    approve = commands.add_parser("review")
    approve.add_argument("--run", required=True)
    approve.add_argument("--orders", nargs="+", required=True)
    approve.add_argument("--decision", choices=("approve", "exclude"), required=True)
    approve.add_argument("--reason", required=True)
    args = parser.parse_args()
    if args.command == "begin":
        result = begin(args.orders)
    elif args.command == "scan-batch":
        result = scan_batch(args.run, args.limit, args.workers, args.retry_errors)
    elif args.command == "prepare":
        result = prepare(args.run, args.limit, args.retry_blocked)
    elif args.command == "review":
        result = review(args.run, args.orders, args.decision, args.reason)
    elif args.command == "send-batch":
        result = send_batch(args.run, args.limit)
    elif args.command == "verify":
        result = verify_run(args.run)
    else:
        result = summary(args.run)
    print(json.dumps(result, sort_keys=True))
    if args.command == "verify" and not result["all_current_pickup_orders_accounted"]:
        raise SystemExit(2)


if __name__ == "__main__":
    main()
