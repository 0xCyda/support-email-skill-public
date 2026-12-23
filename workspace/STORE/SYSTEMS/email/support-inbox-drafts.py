#!/usr/bin/env python3
"""Deterministic Gmail helper for the __STORE_NAME__ support automation.

The model writes reply copy. This helper owns candidate selection, reply threading,
Spam candidate discovery and guarded rescue, reply creation, label application,
verified scheduled sends, and duplicate prevention.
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
import html
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timedelta
from email import policy
from email.mime.application import MIMEApplication
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.parser import BytesParser
from email.utils import formataddr, parseaddr, getaddresses
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
from support_runtime import send_verified, thread_lock, atomic_json, action_id
import support_drafts
import support_cases
import support_warehouse_inquiries
import support_confirmation_evidence
import support_protection
import support_content_security as content_security
from support_customer_copy import customer_courier_copy, with_one_greeting
import support_api_retry
import support_shopify
import support_thinner_profile


def order_request_matches(parent, order):
    """An exact order reference permits support even from a different email."""
    address = customer_identity(parent)
    emails = {str(order.get('email') or order.get('order_email') or '').strip().lower(),
              str((order.get('customer') or {}).get('email') or '').strip().lower()}
    if address and address.lower() in emails:
        return True
    number = str(order.get('name') or order.get('order_number') or '').lstrip('#').upper()
    text = header_map(parent).get('subject', '') + '\n' + extract_body(parent.get('payload', {}))
    references = {m.upper() for m in re.findall(r'(?i)\bORD\d+\b', text)}
    if number and number in references:
        return True
    # Shopify confirmation codes are exact order references too. Never accept
    # a substring, missing value, or a code supplied only by the caller.
    confirmation = str(order.get('confirmationNumber') or order.get('confirmation_number') or '').strip().upper()
    return bool(re.fullmatch(r'[A-Z0-9]{8,12}', confirmation) and
                re.search(r'(?<![A-Z0-9])' + re.escape(confirmation) + r'(?![A-Z0-9])', text.upper()))

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from google.oauth2 import service_account
from googleapiclient.discovery import build


WORKSPACE = Path(_public_support.expand("__SUPPORT_WORKSPACE__"))
SERVICE_ACCOUNT_FILE = WORKSPACE / "STORE/API/GA4/.ga-service-account.json"
SUPPORT_EMAIL = _public_support.expand("__SUPPORT_EMAIL__")
SUPPORT_SIGNATURE_NAME = _public_support.expand("__SIGNATURE_NAME__")
SUPPORT_SIGNATURE_IMAGE_URL = (
    ""
)
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.send",
]
LABEL_NAMES = {
    "actioned": "INBOX/Actioned",
    "complaints": "INBOX/Complaints",
    "returns": "INBOX/Returns",
}
SUPPORT_SKILL_ROOT = _public_support.REPO
ALLOWED_ATTACHMENT_ROOT = (SUPPORT_SKILL_ROOT / "assets").resolve()
SCAMADVISER_URL = _public_support.expand("https://www.scamadviser.com/check-website/__STORE_DOMAIN__")
SCAMADVISER_IMAGE = ALLOWED_ATTACHMENT_ROOT / "scamadviser-your-store-trust-score.png"
LEGITIMACY_CONCERN_PATTERN = re.compile(
    r"(?i)\b(?:scam(?:mers?|med|s)?|legit(?:imate)?|genuine|safe\s+to\s+(?:buy|order)|"
    r"suspicious\s+(?:web\s*)?page|security\s+warning|website\s+warning)\b"
)
PURE_THANK_YOU_PATTERN = re.compile(
    r"(?is)^\s*(?:(?:that(?:'s|\s+is)\s+)?(?:awesome|great|perfect)[,!\s]+)?(?:thanks?|thank\s+you|many\s+thanks|much\s+appreciated|appreciate\s+(?:it|the\s+(?:help|reply|update)))"
    r"(?:\s+(?:for\s+(?:(?:the|your)\s+)?(?:help|reply|update)|again|(?:so|very)\s+much))?[.!\s]*$"
)
AWST = ZoneInfo(_public_support.expand("__SUPPORT_TIMEZONE__"))
ORD_ONLY_PATTERN = re.compile(r"(?i)^#?ORD\d+$")
SHOPIFY_CONTACT_FORM_SENDER = "mailer@shopify.com"
SHOPIFY_CONTACT_FORM_MARKER = "You received a new message from your online store's contact form."
COLD_OUTREACH_LABEL_NAME = "REVIEWED/Cold Outreach"
FOLLOWUP_LABEL_NAME = "INBOX/Follow-up"


def followup_label_id(service, *, create=False):
    labels = service.users().labels().list(userId='me').execute().get('labels', [])
    existing = next((label['id'] for label in labels if label.get('name') == FOLLOWUP_LABEL_NAME), None)
    if existing or not create:
        return existing
    return service.users().labels().create(userId='me', body={
        'name': FOLLOWUP_LABEL_NAME, 'labelListVisibility': 'labelShow',
        'messageListVisibility': 'show'}).execute()['id']


def cold_outreach_label_id(service) -> str:
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    existing = next((label.get("id") for label in labels if label.get("name") == COLD_OUTREACH_LABEL_NAME), None)
    if existing:
        return existing
    created = service.users().labels().create(userId="me", body={
        "name": COLD_OUTREACH_LABEL_NAME, "labelListVisibility": "labelHide",
        "messageListVisibility": "hide",
    }).execute()
    if not created.get("id"):
        raise RuntimeError("Cold-outreach provenance label was not created")
    return created["id"]


def gmail_service():
    ca_file = os.environ.get("SSL_CERT_FILE")
    if ca_file:
        ca_path = Path(ca_file)
        if not ca_path.is_file():
            raise RuntimeError("SSL_CERT_FILE does not point to a readable CA bundle")
    def transport():
        credentials = _public_support.gmail_credentials(scopes=SCOPES)
        http = support_api_retry.GmailHttp(ca_certs=str(ca_path) if ca_file else None,
                                          timeout=support_api_retry.READ_TIMEOUT)
        return AuthorizedHttp(credentials, http=http, max_refresh_attempts=1)
    raw = build('gmail', 'v1', http=transport(), cache_discovery=False)
    retrying = support_api_retry.GmailReadResource(raw, transport)
    return support_protection.protect_service(retrying, owner_refund_review)


def header_map(message: dict) -> dict[str, str]:
    return {
        header.get("name", "").lower(): header.get("value", "")
        for header in message.get("payload", {}).get("headers", [])
    }


def decode_websafe(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def strip_html(value: str) -> str:
    return content_security.inspect_text(value, 'text/html')[0]


def extract_body(payload: dict) -> str:
    plain_parts: list[str] = []
    html_parts: list[str] = []

    for mime_type, data in content_security.body_parts(payload):
        try:
            decoded = content_security.decode_body(data)
            clean = content_security.inspect_text(decoded, mime_type)[0]
        except (ValueError, TypeError):
            clean = '[Body withheld: security inspection failed]'
        (plain_parts if mime_type == 'text/plain' else html_parts).append(clean)
    if plain_parts:
        return "\n\n".join(part.strip() for part in plain_parts if part.strip()).strip()
    return "\n\n".join(html_parts).strip()


def strip_quoted_history(value: str) -> str:
    """Return only the content authored in this message, not quoted thread history."""
    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    boundary_patterns = [
        # iPhone Mail indents the quoted-reply separator by one space.  Treat
        # that formatting exactly like the unindented RFC-style separator so
        # a short acknowledgement cannot inherit an old request.
        # Yahoo may place the first quoted sentence on the separator line.
        # Require the weekday/date and an email bracket before accepting that boundary.
        r"(?im)^[ \t]*On (?:Mon|Tue|Wed|Thu|Fri|Sat|Sun), [^\n]+<[^>\n]+> wrote:[ \t]*[^\n]*$",
        r"(?im)^[ \t]*On .+ wrote:\s*$",
        r"(?im)^-{2,}\s*Original Message\s*-{2,}\s*$",
        # Samsung Mail may join From: to the separator in the plain MIME part.
        r"(?im)^-{2,}\s*Original Message\s*-{2,}(?=From:)",
        r"(?im)^_{20,}\s*$",
        r"(?im)^From:\s.*\nSent:\s.*\nTo:\s.*\nSubject:\s.*$",
    ]
    cut = len(normalized)
    for pattern in boundary_patterns:
        match = re.search(pattern, normalized)
        if match:
            cut = min(cut, match.start())
    authored = normalized[:cut]
    authored_lines = [line for line in authored.split("\n") if not line.lstrip().startswith(">")]
    authored = "\n".join(authored_lines)
    authored = re.sub(r"\n{3,}", "\n\n", authored).strip()
    return authored


def shopify_contact_form(value: str, headers: dict[str, str]) -> dict[str, str] | None:
    """Extract the customer's authored fields from Shopify's repeated mail wrapper."""
    sender = parseaddr(headers.get("from", ""))[1].lower()
    if sender != SHOPIFY_CONTACT_FORM_SENDER or SHOPIFY_CONTACT_FORM_MARKER not in value:
        return None

    normalized = value.replace("\r\n", "\n").replace("\r", "\n")
    labels = ("Country Code", "Name", "Email", "Phone Number", "Comment")
    fields: dict[str, str] = {}
    for index, label in enumerate(labels):
        following = labels[index + 1 :]
        if following:
            boundary = "|".join(re.escape(item) for item in following)
            pattern = rf"(?ims)^{re.escape(label)}:\s*(.*?)(?=^(?:{boundary}):\s*|\Z)"
        else:
            pattern = rf"(?ims)^{re.escape(label)}:\s*(.*?)\Z"
        match = re.search(pattern, normalized)
        if match:
            fields[label.casefold().replace(" ", "_")] = match.group(1).strip()

    comment = fields.get("comment", "").strip()
    customer_email = parseaddr(fields.get("email", ""))[1]
    if not comment or not customer_email:
        return None
    fields["email"] = customer_email
    return fields


def authored_body(value: str, headers: dict[str, str]) -> tuple[str, dict[str, str] | None]:
    """Return the actual customer-authored body plus structured form metadata, if any."""
    unquoted = strip_quoted_history(value)
    form = shopify_contact_form(unquoted, headers)
    return (form["comment"], form) if form else (unquoted, None)


def attachment_metadata(message: dict) -> list[dict]:
    """Expose attachment presence without reading or assessing receipt contents."""
    found = []
    def walk(part):
        mime = part.get("mimeType", "")
        data = part.get("body", {})
        if (content_security.is_attachment(part) or
                ((mime == 'application/pdf' or mime.startswith('image/')) and
                 (data.get('attachmentId') or data.get('data')))):
            found.append({"part_id": part.get("partId", ""), "filename": part.get("filename", ""),
                          "mime_type": mime, "size": data.get("size", 0),
                          "handling": "receipt_context_required_for_gmail_pdf_preview" if mime == 'application/pdf' else 'metadata_only'})
        for child in part.get("parts", []): walk(child)
    walk(message.get("payload", {}))
    return found


def customer_first_name(message: dict) -> str:
    """Only a current authored signature or structured form name, never an email token."""
    body, form = authored_body(extract_body(message.get("payload", {})), header_map(message))
    # A standard trailing device footer is not prose after the signed name.
    # Match the entire final footer only; retain any later customer request.
    body = re.sub(r"(?i)(?:^|\n)[ \t]*(?:(?:get|sent from) outlook for (?:ios|android)(?:\s*<https://aka\.ms/[^>\s]+>)?|sent from (?:my )?(?:iphone|ipad|android|galaxy))\s*$", "", body).rstrip()
    def name(value):
        value = value.strip().strip(",.! ")
        if value.casefold() in {'regards', 'kind regards', 'best regards', 'thanks', 'thank you', 'cheers', 'sincerely', 'yours', 'customer', 'return address', 'order number'}:
            return ""
        if re.fullmatch(r"[A-Z][A-Za-z'-]{1,}(?:[ \t]+[A-Z][A-Za-z'-]{1,}){0,3}", value):
            return value.split()[0]
        return ""
    for match in re.finditer(r"(?im)^[ \t]*(?:kind regards|regards|cheers|thank you|thanks|best regards)[,.! \t]*(?:\n[ \t]*(?:\n[ \t]*)*|[ \t]+)([^\n]+)", body):
        candidate = name(match.group(1))
        if candidate and not body[match.end():].strip() and candidate.casefold() not in {'please', 'return', 'order', 'sent', 'regards', 'thanks', 'thank', 'kind', 'best', 'cheers', 'customer', 'hello', 'hi'}:
            return candidate
    # An arbitrary capitalised final line can be a sign-off or product name.
    # Require a signature marker or structured form field; otherwise use Hello.
    return name(form.get("name", "")) if form else ""


def customer_greeting(message: dict) -> str:
    name = customer_first_name(message)
    return f"Hi {name}," if name else "Hello,"


def is_pure_thank_you(message: dict) -> bool:
    """True only for a short acknowledgement with no new request or issue."""
    text, form = authored_body(extract_body(message.get("payload", {})), header_map(message))
    if form or len(text) > 500 or "?" in text or attachment_metadata(message):
        return False
    # iPhone Mail can place its signature after a non-breaking space on the
    # acknowledgement line instead of starting a new line.
    text = re.sub(r"(?im)(?:^|\s+)sent\s+from\s+(?:my\s+)?(?:iphone|ipad|android|galaxy).*$", "", text).strip()
    # Strip only the standard Outlook footer at the end; keep any new prose.
    text = re.sub(r"(?i)(?:^|\s+)(?:get|sent from) outlook for (?:ios|android)(?:\s*<https://aka\.ms/[^>\s]+>)?\s*$", "", text).strip()
    # A normal signed acknowledgement, e.g. "Thank you\n\nLouise Thompson",
    # is still an acknowledgement.  Treat only a conventional name-only final
    # line as the signature; any additional prose remains actionable.
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    # Remove only a recognised final signature, never arbitrary trailing prose.
    if len(lines) >= 2 and customer_first_name(message) and re.fullmatch(r"[A-Z][A-Za-z'-]{1,}(?:\s+[A-Z][A-Za-z'-]{1,}){0,3}", lines[-1]):
        lines = lines[:-1]
        if lines and re.fullmatch(r"(?i)(?:kind regards|regards|cheers)[,.!]*", lines[-1]):
            lines = lines[:-1]
        text = "\n".join(lines)
    return bool(PURE_THANK_YOU_PATTERN.fullmatch(text))


def is_unsubscribe_only(message: dict, messages=None) -> bool:
    """Recognise standalone opt-outs, not campaign footers or mixed support."""
    if is_draft(message) or from_support(message):
        return False
    headers = header_map(message)
    text, form = authored_body(extract_body(message.get('payload', {})), headers)
    text = re.sub(r"(?im)(?:^|\s+)sent\s+from\s+(?:my\s+)?(?:iphone|ipad|android|galaxy)[^\n]*\s*$", '', text).strip()
    text = re.sub(r"(?i)(?:^|\s+)(?:get|sent from) outlook for (?:ios|android)(?:\s*<https://aka\.ms/[^>\s]+>)?\s*$", '', text).strip()
    if re.fullmatch(r"(?i)(?:please\s+)?unsubscribe(?:\s+me(?:\s+from\s+(?:your|the|this)\s+(?:mailing|email)\s+list)?)?(?:\s+please)?[.!]*", text):
        return True
    if (not form and re.fullmatch(r'Apple Mail sent this email to unsubscribe from the message [“"].+[”"]\.', text)):
        return True
    return bool(not form and not text and resolved_intent(message, messages).startswith('Subject: ')
                and headers.get('subject', '').strip().casefold().rstrip('.!') == 'unsubscribe')


def message_timestamp(message: dict) -> int:
    return int(message.get("internalDate", "0"))


def from_support(message: dict) -> bool:
    address = parseaddr(header_map(message).get("from", ""))[1].lower()
    return address == SUPPORT_EMAIL


def is_draft(message: dict) -> bool:
    return "DRAFT" in message.get("labelIds", [])


def is_automated(headers: dict[str, str]) -> bool:
    auto_submitted = headers.get("auto-submitted", "").lower()
    precedence = headers.get("precedence", "").lower()
    sender = parseaddr(headers.get("from", ""))[1].lower()
    if auto_submitted and auto_submitted != "no":
        return True
    if precedence in {"bulk", "junk", "list"}:
        return True
    if sender.startswith(("mailer-daemon@", "postmaster@")):
        return True
    return False


def customer_identity(message):
    headers = header_map(message)
    _, form = authored_body(extract_body(message.get("payload", {})), headers)
    address = form.get("email", "") if form else parseaddr(headers.get("from", ""))[1]
    address = address.strip().lower()
    if address in {SUPPORT_EMAIL, SHOPIFY_CONTACT_FORM_SENDER}:
        return ""
    return address if re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", address) else ""


def customer_context(service, address, known_threads=None):
    """Recent direct/form conversations, including answered and archived threads.

    Same identity is only a review signal, never evidence of a duplicate issue.
    """
    if not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", address):
        raise ValueError("A valid exact customer email is required")
    known = dict(known_threads or {})
    ids, page_token = set(), None
    while True:
        page = service.users().threads().list(userId="me", q=f'in:anywhere "{address}" {{newer_than:30d in:inbox}}',
            maxResults=100, pageToken=page_token).execute()
        ids.update(x["id"] for x in page.get("threads", []))
        page_token = page.get("nextPageToken")
        if not page_token: break
        if len(ids) >= 500:
            raise RuntimeError("Customer thread cross-check is incomplete; review before sending")
    # Preserve older outstanding Inbox threads as well as recent history.
    ids.update(t for t, messages in known.items() if any(customer_identity(m) == address for m in messages if not is_draft(m)))
    missing = sorted(ids - known.keys())
    for start in range(0, len(missing), 50):
        batch, results = service.new_batch_http_request(), {}
        def fetched(request_id, response, exception): results[request_id] = (response, exception)
        for tid in missing[start:start+50]:
            batch.add(service.users().threads().get(userId="me", id=tid, format="full"), request_id=tid, callback=fetched)
        batch.execute()
        for tid in missing[start:start+50]:
            response, error = results.get(tid, (None, RuntimeError("Missing related-thread response")))
            if error: raise RuntimeError("Related customer thread read failed") from error
            known[tid] = response.get("messages", [])
    threads, revisions = [], []
    protected_ids = support_protection.sos_label_ids(service)
    for tid in sorted(ids):
        if support_protection.contains_sos(known[tid], protected_ids):
            continue
        messages = []
        for m in sorted(known[tid], key=message_timestamp):
            h = header_map(m)
            body, form = authored_body(extract_body(m.get("payload",{})), h)
            outbound = from_support(m) and address in {a.lower() for _,a in getaddresses([h.get("to", "")])}
            inbound = customer_identity(m) == address
            if not (inbound or outbound) or (is_automated(h) and not form and not is_unsubscribe_only(m, known[tid])): continue
            if outbound and "SENT" not in m.get("labelIds",[]) and not is_draft(m): continue
            item = {"message_id":m["id"], "internal_date_ms":message_timestamp(m),
                "direction":"outbound" if outbound else "inbound", "is_draft":is_draft(m),
                "source_type":"shopify_contact_form" if form else "email",
                "subject":h.get("subject", ""),
                "intent_text":resolved_intent(m, known[tid])[:4000],
                "intent_truncated":len(resolved_intent(m, known[tid]))>4000,
                "body":body[:4000], "body_truncated":len(body)>4000,
                "attachments":attachment_metadata(m)}
            item['content_security'] = content_security.message_security(m)
            messages.append(item)
            revisions.append((tid, m["id"], message_timestamp(m), is_draft(m), action_id(h.get("subject", ""), body)))
        if messages:
            threads.append({"thread_id":tid,"messages":messages[-8:], "earlier_messages_omitted":max(0,len(messages)-8)})
    return {"complete":True, "fingerprint":action_id(sorted(revisions)), "threads":threads,
            "note":"Same customer is not automatically the same issue. Compare request, order, chronology and actual sent resolution; automatic receipts are excluded."}


def check_customer_context(service, parent, thread_id, messages, fingerprint):
    address = customer_identity(parent)
    if not address:
        raise RuntimeError("Customer identity is unresolved; cross-thread check requires review")
    context = customer_context(service, address, {thread_id:messages})
    if any(t["thread_id"] != thread_id for t in context["threads"]):
        if fingerprint != context["fingerprint"]:
            raise RuntimeError("Related direct/form threads need a fresh cross-check before action")
    return context


def label_ids(service) -> dict[str, str]:
    labels = service.users().labels().list(userId="me").execute().get("labels", [])
    by_name = {label.get("name"): label.get("id") for label in labels}
    missing = [name for name in LABEL_NAMES.values() if not by_name.get(name)]
    if missing:
        raise RuntimeError(f"Missing Gmail labels: {', '.join(missing)}")
    return {key: by_name[name] for key, name in LABEL_NAMES.items()}


def thread_messages(service, thread_id: str) -> list[dict]:
    support_protection.assert_thread_unprotected(service, thread_id)
    thread = service.users().threads().get(
        userId="me",
        id=thread_id,
        format="full",
    ).execute()
    return sorted(thread.get("messages", []), key=message_timestamp)


def standard_return_request(messages):
    """13 October: an upset customer may still ask for the normal return path.

    This is intent routing, not return eligibility or authority to pay early.
    Cancellation, payment/legal/compensation disputes and return-bypass demands
    retain review even when the same message mentions sending goods back.
    """
    inbound = [m for m in messages if not is_draft(m) and not from_support(m)
               and (not is_automated(header_map(m)) or
                    shopify_contact_form(extract_body(m.get('payload', {})), header_map(m)))]
    if not inbound:
        return False
    latest = max(inbound, key=message_timestamp)
    text = resolved_intent(latest, messages).replace('’', "'")
    return_intent = re.search(r"(?i)\breturn(?:s|ing|ed)?\b|\bsend\b[^.!?\n]{0,50}\bback\b|\brefund\s+(?:process|procedure|instructions|steps)\b", text)
    conflict = re.search(
        r"(?i)\bcancel(?:led|ed|lation)?\b|\b(?:chargeback|compensat\w*|lawyer|legal\s+action|"
        r"unauthori[sz]ed\s+(?:charge|payment)|payment\s+dispute)\b|"
        r"\b(?:won't|will\s+not|refuse\s+to|without|don't\s+(?:want|intend|need)\s+to|"
        r"do\s+not\s+(?:want|intend|need)\s+to)\s+(?:\w+\s+){0,3}"
        r"(?:return\w*|send\b[^.!?\n]{0,35}\bback)\b|"
        r"\b(?:refund|money\s+back)\b[^.!?\n]{0,70}\bbefore\s+(?:I\s+)?return\w*\b|"
        r"\b(?:refund|money\s+back)\b[^.!?\n]{0,40}\b(?:immediately|right\s+now|today)\b|"
        r"\b(?:immediate|instant)\s+refund\b", text)
    return bool(return_intent and not conflict)


def owner_refund_review(messages):
    """Conservative escalation hint; model review still catches nonliteral anger."""
    inbound = [m for m in messages if not is_draft(m) and not from_support(m)
               and (not is_automated(header_map(m)) or
                    shopify_contact_form(extract_body(m.get('payload', {})), header_map(m)))]
    if not inbound:
        return False
    latest = max(inbound, key=message_timestamp)
    # An exact owner decision already paid and confirmed is not undecided
    # simply because the old complaint remains in the delivery follow-up queue.
    refund_journal = Path(__file__).resolve().parent / 'support-refund-actions.json'
    if refund_journal.exists():
        for record in json.loads(refund_journal.read_text()).get('actions', {}).values():
            if (record.get('mode') == 'owner_approved_adjustment' and record.get('status') == 'confirmed'
                    and record.get('message_id') == latest['id']
                    and record.get('payment_status') in {'SUCCESS', 'PENDING'}
                    and any(m['id'] == record.get('confirmation_message_id') and from_support(m)
                            and 'SENT' in m.get('labelIds', [])
                            and message_timestamp(m) > message_timestamp(latest) for m in messages)):
                return False
    text = resolved_intent(latest, messages).replace('’', "'")
    remedy = re.search(r"(?i)\b(?:refund(?:ed)?|cancel(?:led|ed|lation)?|money\s+back)\b", text)
    anger = re.search(r"(?i)\b(?:angry|furious|frustrat\w*|unhappy|dissatisf\w*|disappoint\w*|"
                      r"unacceptable|ridiculous|disgust\w*|scam\w*|ignored|ignoring|"
                      r"no\s+(?:reply|response)|not\s+(?:received|had|getting)\s+(?:any\s+|a\s+)?(?:reply|response)|"
                      r"haven't\s+(?:received|had)\s+(?:any\s+|a\s+)?(?:reply|response))\b", text)
    return bool(remedy and anger and not standard_return_request(messages))


def record_owner_refund_review(service, thread_id, messages, context):
    if not context.get('complete') or not context.get('fingerprint'):
        raise RuntimeError('Owner-review case needs complete customer context')
    parent = max((m for m in messages if not is_draft(m) and not from_support(m)), key=message_timestamp)
    return record_case(service, {'thread_id': thread_id, 'message_id': parent['id'],
        'customer_context_fingerprint': context['fingerprint'], 'disposition': 'exception',
        'blocking_reason': 'angry_refund',
        'next_action': 'Owner to decide angry refund/cancellation request; no automated reply, refund or warehouse action'})


def candidate_from_thread(service, thread_id: str, messages=None, protected_ids=None) -> tuple[dict | None, str]:
    messages = thread_messages(service, thread_id) if messages is None else sorted(messages, key=message_timestamp)
    if protected_ids is not None and support_protection.contains_sos(messages, protected_ids):
        return None, 'protected_sos'
    non_drafts = [message for message in messages if not is_draft(message)
                  and not (from_support(message) and is_automated(header_map(message)))]
    if not non_drafts:
        return None, "empty_thread"

    latest = non_drafts[-1]
    owner_review = owner_refund_review(messages)
    if from_support(latest) and not owner_review:
        return None, "already_replied"
    if from_support(latest):
        latest = max((m for m in non_drafts if not from_support(m)), key=message_timestamp)

    latest_timestamp = message_timestamp(latest)
    security = content_security.thread_security(messages)
    existing_draft = any(is_draft(message) for message in messages)
    resumable = None
    if existing_draft:
        try:
            resumable = support_drafts.owned(service, messages, latest['id'])
        except RuntimeError:
            pass

    headers = header_map(latest)
    body, contact_form = authored_body(extract_body(latest.get("payload", {})), headers)
    if is_automated(headers) and not contact_form and not security['requires_review'] and not is_unsubscribe_only(latest, messages):
        return None, "automated_message"
    history = []
    for message in non_drafts:
        message_headers = header_map(message)
        history_body, history_form = authored_body(
            extract_body(message.get("payload", {})), message_headers
        )
        history.append({
            "message_id": message.get("id"),
            "direction": "outbound" if from_support(message) else "inbound",
            "from": message_headers.get("from", ""),
            "to": message_headers.get("to", ""),
            "date": message_headers.get("date", ""),
            "subject": message_headers.get("subject", ""),
            "body": history_body,
            "attachments": attachment_metadata(message),
            "content_security": content_security.message_security(message),
            "source_type": "shopify_contact_form" if history_form else "email",
        })
    return {
        "thread_id": thread_id,
        "message_id": latest.get("id"),
        "internal_date_ms": latest_timestamp,
        "from": headers.get("from", ""),
        "customer_email": customer_identity(latest),
        "reply_to": headers.get("reply-to", headers.get("from", "")),
        "subject": headers.get("subject", ""),
        "date": headers.get("date", ""),
        "message_id_header": headers.get("message-id", ""),
        "references": headers.get("references", ""),
        "body": body,
        "intent_text": resolved_intent(latest, messages),
        "content_security": security,
        "requires_review": security['requires_review'] or owner_review or (existing_draft and not resumable),
        "review_reason": content_security.review_reason(security) if security['requires_review'] else ("angry_refund" if owner_review else ("human_or_unowned_draft" if existing_draft and not resumable else None)),
        "automation_draft": resumable,
        "source_type": "shopify_contact_form" if contact_form else "email",
        "contact_form_name": contact_form.get("name", "") if contact_form else "",
        "contact_form_country_code": contact_form.get("country_code", "") if contact_form else "",
        "snippet": body[:200],
        "attachments": attachment_metadata(latest),
        "greeting": customer_greeting(latest),
        "requested_delivery_carrier": requested_delivery_carrier(latest, messages),
        "thread_history": history,
    }, "candidate"


def is_size_change_candidate(candidate: dict) -> bool:
    """Conservative worklist hint, never authority to change an order."""
    intent = candidate.get('intent_text') or ''
    if support_thinner_profile.PROFILE.search(intent):
        return True
    size_reference = re.search(
        r"(?i)\bsizes?\b|\b(?:AU|US|UK)\s*\d{1,2}(?:\.5)?\b|"
        r"\b(?:men|women)(?:['’]?s)?\s*(?:(?:AU|US|UK)\s*)?\d{1,2}(?:\.5)?\b",
        intent)
    correction = re.search(
        r'(?i)\b(?:wrong|incorrect|change|changed|switch|update|updated|'
        r'adjust|amend|replace|need|want|wanted|instead|different)\b|'
        r'\bshould\s+be\b', intent)
    # Order-summary corrections need not say "size" or "change": for example,
    # "Both appear to be AU9, but I selected AU11 for both". Surface the case;
    # only current customer context and live physical fulfilments decide action.
    selection_mismatch = (re.search(r'(?i)\b(?:selected|ordered|chose|chosen)\b', intent)
                          and re.search(r'(?i)\b(?:but|instead|appear|appears|show|shows|'
                                        r'showing|should|incorrect|wrong)\b', intent))
    return bool(size_reference and (correction or selection_mismatch))


def priority_size_worklist(scan: dict) -> dict:
    """Keep size requests visible without dumping every Inbox message twice."""
    matches = [item for item in scan.get('candidates', []) + scan.get('review_queue', [])
               if is_size_change_candidate(item)]
    return {'status': scan['status'], 'coverage_complete': scan['coverage_complete'],
            'next_page_token': scan['next_page_token'], 'failures': scan['failures'],
            'candidate_count': len(matches), 'candidates': matches,
            'size_change_routing_rule': (
                'Check latest intent, live physical fulfilments and delivery before choosing a route. '
                'An order-summary/selected-size mismatch before delivery is an amendment, '
                'not evidence of a delivered wrong-size dispute. Follow entrypoint-06: '
                'unfulfilled pairs use Shopify; eligible younger fulfilled pairs use the '
                'guarded warehouse direct/question route, including the weekend rule. '
                'No original-confirmation PDF is required for a pre-delivery correction. '
                'Preserve cutoff, SOS/security, draft, current-context and duplicate guards; '
                'explicit thinner-profile requests retain their separate priority route.')}


def awaiting_clarification(entry, parent, history, context):
    """Require only the original question and its verified reminders after inbound."""
    if (entry.get('disposition') != 'waiting_customer' or not entry.get('clarification_message_id')
            or context.get('complete') is not True or not context.get('fingerprint')
            or context['fingerprint'] != entry.get('customer_context_fingerprint')
            or from_support(parent) or not message_timestamp(parent) or any(is_draft(m) for m in history)):
        return False
    later = [m for m in history if message_timestamp(m) > message_timestamp(parent)]
    expected = [entry.get('original_clarification_message_id') or entry['clarification_message_id'],
                *entry.get('reminder_message_ids', [])]
    if ([m['id'] for m in later] != expected or expected[-1] != entry['clarification_message_id']
            or any(not from_support(m) for m in later)):
        return False
    if any('SENT' not in m.get('labelIds', []) or
           set(m.get('labelIds', [])).intersection({'TRASH', 'SPAM', 'DRAFT'}) for m in later):
        return False
    return all(requests_customer_information(m) for m in later)


def requests_customer_information(message):
    text = strip_quoted_history(extract_body(message.get('payload', {})))
    return bool(re.search(r'(?i)\?|\bplease\s+(?:confirm|send|reply|provide|let|email\s+us)\b', text))


def scan_candidates(service, max_threads: int, newer_than_days: int, page_token=None) -> dict:
    # max_threads is the page size, never the coverage limit. Include old
    # unresolved mail and miscategorised customers; classify each actual thread.
    query = "in:inbox" + (f" newer_than:{newer_than_days}d" if newer_than_days else "")
    candidates, reviews, failures = [], [], []
    protected_ids = support_protection.sos_label_ids(service)
    protected_threads = set()
    skipped, seen, pages, known_threads = {}, set(), 0, {}
    while True:
        page = service.users().threads().list(userId="me", q=query,
            maxResults=max(1, min(max_threads, 100)), pageToken=page_token).execute()
        refs = [r["id"] for r in page.get("threads", []) if r["id"] not in seen]
        # Batch only reads. Gmail recommends no more than 50 requests per batch.
        for start in range(0, len(refs), 50):
            items = {}
            batch = service.new_batch_http_request()
            def fetched(request_id, response, exception):
                items[request_id] = (response, exception)
            for thread_id in refs[start:start + 50]:
                batch.add(service.users().threads().get(userId="me", id=thread_id, format="full"),
                          request_id=thread_id, callback=fetched)
            batch.execute()
            for thread_id in refs[start:start + 50]:
                seen.add(thread_id)
                response, error = items.get(thread_id, (None, RuntimeError("Missing batch response")))
                if error:
                    failures.append({"thread_id": thread_id, "error_type": type(error).__name__})
                    continue
                known_threads[thread_id] = response.get("messages", [])
                candidate, reason = candidate_from_thread(service, thread_id, response.get("messages", []), protected_ids)
                if reason == 'protected_sos':
                    protected_threads.add(thread_id)
                    known_threads.pop(thread_id, None)
                if candidate:
                    (reviews if candidate["requires_review"] else candidates).append(candidate)
                else:
                    skipped[reason] = skipped.get(reason, 0) + 1
        pages += 1
        page_token = page.get("nextPageToken")
        if not page_token or len(seen) >= 2000:
            break
    contexts = {}
    for candidate in candidates + reviews:
        address = candidate.get("customer_email")
        if not address: continue
        if address not in contexts:
            try: contexts[address] = customer_context(service, address, known_threads)
            except Exception as exc:
                contexts[address] = {"complete":False,"error_type":type(exc).__name__}
        candidate["customer_context"] = contexts[address]
        if candidate.get('review_reason') == 'angry_refund' and contexts[address].get('complete'):
            record_owner_refund_review(service, candidate['thread_id'], known_threads[candidate['thread_id']], contexts[address])
        previous = support_cases.read()['cases'].get(action_id(candidate['thread_id']))
        if previous and contexts[address].get('fingerprint'):
            candidate['case_state'] = support_cases.view(previous, contexts[address]['fingerprint'])
        candidate["cross_thread_review_required"] = (not contexts[address]["complete"] or
            any(t["thread_id"] != candidate["thread_id"] for t in contexts[address].get("threads",[])))
    pending_cases = []
    pending_entries = support_cases.pending_views()
    followup_dispositions = {'waiting_tracking', 'waiting_customer'}
    followup_id = (followup_label_id(service)
                   if any(entry.get('disposition') in followup_dispositions for entry in pending_entries)
                   else None)
    followup_threads = set()
    for entry in pending_entries:
        try:
            history = thread_messages(service, entry['thread_id'])
            labelled_followup = (entry.get('disposition') in followup_dispositions and followup_id
                and any(followup_id in m.get('labelIds', []) for m in history))
            if labelled_followup:
                followup_threads.add(entry['thread_id'])
            if not any('INBOX' in m.get('labelIds', []) for m in history) and not labelled_followup:
                support_cases.close(entry['thread_id'], outside_inbox=True)
                continue
            parent = next(m for m in history if m['id'] == entry['message_id'])
            context = customer_context(service, customer_identity(parent), {entry['thread_id']: history})
            if not context.get('complete'):
                raise RuntimeError('Pending-case context incomplete')
            case = support_cases.view(entry, context['fingerprint'])
            if case.get('overdue') and awaiting_clarification(entry, parent, history, context):
                case['awaiting_verified_clarification'] = True
            pending_cases.append({'thread_id': entry['thread_id'], 'message_id': entry['message_id'], **case})
        except support_protection.ProtectedThreadError:
            protected_threads.add(entry['thread_id'])
        except Exception as exc:
            failures.append({'thread_id': entry['thread_id'], 'error_type': type(exc).__name__})
    # The general scan keeps the same full case data, but places time-sensitive
    # size corrections first so they are not buried under longer tracking cases.
    candidates.sort(key=lambda item: not is_size_change_candidate(item))
    for item in candidates + reviews:
        if (is_size_change_candidate(item)
                and not support_thinner_profile.PROFILE.search(item.get('intent_text') or '')):
            item['size_change_routing_hint'] = 'verify_pre_delivery_amendment_before_selection_dispute'
    return {"status": "partial" if failures or page_token else "ok", "query": query,
        "coverage_complete": not failures and not page_token, "next_page_token": page_token,
        "pages_read": pages, "threads_checked": len(seen), "candidate_count": len(candidates),
        "review_count": len(reviews), "review_queue": reviews, "failures": failures,
        "skipped": skipped, "candidates": candidates, 'pending_cases': pending_cases,
        'protected_sos_count': len(protected_threads),
        'inbox_thread_ids': sorted(seen - protected_threads),
        'followup_thread_ids': sorted(followup_threads - protected_threads)}


def record_case(service, payload):
    messages = thread_messages(service, payload['thread_id'])
    parent = next((m for m in messages if m['id'] == payload['message_id']), None)
    if not parent or from_support(parent) or is_draft(parent):
        raise RuntimeError('Exact inbound case unavailable')
    check_customer_context(service, parent, payload['thread_id'], messages, payload.get('customer_context_fingerprint'))
    later_inbound = [m for m in messages if not from_support(m) and not is_draft(m)
                     and message_timestamp(m) > message_timestamp(parent)]
    for later in later_inbound:
        if payload.get('disposition') != 'waiting_tracking':
            raise RuntimeError('New customer message requires reconsideration')
        # Restore/refresh only an evidence-bound delivery promise after exact
        # acknowledgement review. New requests and changed text still fail closed.
        validate_acknowledgement_review(later, messages,
            (payload.get('acknowledgement_reviews') or {}).get(later['id']))
    if payload.get('disposition') == 'waiting_customer':
        clarification = next((m for m in messages if m['id'] == payload.get('clarification_message_id')), None)
        if not clarification or not from_support(clarification) or 'SENT' not in clarification.get('labelIds', []) or message_timestamp(clarification) <= message_timestamp(parent):
            raise RuntimeError('Waiting for customer requires a verified Sent clarification')
        if not requests_customer_information(clarification):
            raise RuntimeError('Sent message does not request customer information')
    if payload.get('disposition') == 'waiting_warehouse':
        state_path = Path(__file__).resolve().parent / 'size-change-whatsapp-sent.json'
        records = json.loads(state_path.read_text()).get('requests', []) if state_path.exists() else []
        resend_path = Path(__file__).resolve().parent / 'delay-resends.json'
        resends = json.loads(resend_path.read_text()).get('requests', {}) if resend_path.exists() else {}
        from support_runtime import same_message_lines
        accepted_resend = any(
            r.get('thread_id') == payload['thread_id'] and r.get('message_id') == payload['message_id']
            and r.get('customer_context_fingerprint') == payload.get('customer_context_fingerprint')
            and r.get('status') in {'warehouse_accepted', 'acknowledged'}
            and r.get('group') == _public_support.expand('__WAREHOUSE_CHAT__') and r.get('prompt')
            and (proof := r.get('outgoing_message', {})).get('outgoing') is True
            and proof.get('incoming') is False and proof.get('accepted') is True
            and proof.get('pending') is False and proof.get('pre') and proof.get('full')
            and same_message_lines(proof.get('authored'), r['prompt'])
            for r in resends.values())
        if not (any(r.get('gmail_thread_id') == payload['thread_id']
                    and (r.get('gmail_message_id') == payload['message_id']
                         or (is_pure_thank_you(parent) and any(
                             m['id'] == r.get('gmail_message_id')
                             and message_timestamp(m) < message_timestamp(parent) for m in messages)))
                    and r.get('status') == 'awaiting_reply' and r.get('whatsapp_message_fingerprint') for r in records)
                or support_warehouse_inquiries.has_verified_question(payload['thread_id'], payload['message_id'])
                or accepted_resend):
            raise RuntimeError('Waiting for warehouse requires a verified outgoing question or accepted resend')
    if payload.get('disposition') == 'waiting_tracking':
        reply = next((m for m in messages if m['id'] == payload.get('tracking_reply_message_id')), None)
        if (not reply or not from_support(reply) or 'SENT' not in reply.get('labelIds', [])
                or 'TRASH' in reply.get('labelIds', [])
                or message_timestamp(reply) <= message_timestamp(parent)):
            raise RuntimeError('Tracking follow-through requires a verified later Sent reply')
        followup_id = followup_label_id(service)
        if not any('INBOX' in m.get('labelIds', []) or
                   (followup_id and followup_id in m.get('labelIds', [])) for m in messages):
            raise RuntimeError('Tracking follow-through requires Inbox or the dedicated Follow-up label')
    result = support_cases.record(payload)
    if payload.get('disposition') == 'waiting_tracking':
        result['filing'] = file_tracking_reply(service, payload['thread_id'], payload['message_id'],
                                             payload['tracking_reply_message_id'])
    elif (payload.get('disposition') == 'waiting_customer'
          and payload.get('blocking_reason') == 'delivery_photo_location'):
        result['filing'] = file_followup_reply(service, payload['thread_id'], payload['message_id'],
            payload['clarification_message_id'], 'waiting_customer')
    return result


def release_standard_return_case(service, payload):
    """Reclassify only the exact current return held by the superseded gate."""
    if payload.get('reviewed_standard_return') is not True:
        raise ValueError('A reviewed standard return is required')
    thread_id, message_id = payload['thread_id'], payload['message_id']
    with thread_lock(thread_id):
        messages = thread_messages(service, thread_id)
        latest = max((m for m in messages if not from_support(m) and not is_draft(m)), key=message_timestamp)
        if latest['id'] != message_id or 'INBOX' not in latest.get('labelIds', []):
            raise RuntimeError('Exact current Inbox return required')
        context = check_customer_context(service, latest, thread_id, messages,
                                         payload.get('customer_context_fingerprint'))
        if not context.get('complete') or not standard_return_request(messages) or owner_refund_review(messages):
            raise RuntimeError('This case still requires owner review')
        return support_cases.release_standard_return(thread_id, message_id, context['fingerprint'])


def spam_rescue(
    service,
    max_messages: int,
    newer_than_days: int,
    dry_run: bool,
    only_hour: int | None,
    page_token=None,
) -> dict:
    now = datetime.now(AWST)
    if only_hour is not None and now.hour != only_hour:
        return {
            "status": "skipped_outside_hour",
            "current_awst_hour": now.hour,
            "required_awst_hour": only_hour,
            "messages_checked": 0,
            "exact_ord_matches": 0,
            "body_exact_matches": 0,
            "subject_exact_matches": 0,
            "rescued_to_inbox": 0,
            "left_in_spam": 0,
            "dry_run": dry_run,
            "emails_sent": 0,
        }

    query = "in:spam" + (f" newer_than:{newer_than_days}d" if newer_than_days else "")
    message_refs: list[dict] = []
    while True:
        response = service.users().messages().list(
            userId="me",
            q=query,
            maxResults=max(1, min(100, max_messages)),
            pageToken=page_token,
        ).execute()
        message_refs.extend(response.get("messages", []))
        page_token = response.get("nextPageToken")
        if not page_token or len(message_refs) >= 2000:
            break

    exact_matches = 0
    body_exact_matches = 0
    subject_exact_matches = 0
    rescued = 0
    left_in_spam = 0
    review_candidates: list[dict] = []
    remaining_message_ids: list[str] = []
    sos_ids = support_protection.sos_label_ids(service)
    for reference in message_refs:
        message = service.users().messages().get(
            userId="me",
            id=reference["id"],
            format="full",
        ).execute()
        if support_protection.contains_sos([message], sos_ids):
            left_in_spam += 1
            continue
        if sos_ids and message.get('threadId'):
            try:
                support_protection.assert_thread_unprotected(service, message['threadId'])
            except support_protection.ProtectedThreadError:
                left_in_spam += 1
                continue
        headers = header_map(message)
        body, contact_form = authored_body(
            extract_body(message.get("payload", {})), headers
        )
        subject = headers.get("subject", "").strip()
        body_exact = bool(ORD_ONLY_PATTERN.fullmatch(body.strip()))
        subject_exact = bool(ORD_ONLY_PATTERN.fullmatch(subject))
        is_exact_ord = body_exact or subject_exact
        if not is_exact_ord:
            left_in_spam += 1
            remaining_message_ids.append(message["id"])
            sender = parseaddr(headers.get("from", ""))[1]
            if sender and not is_automated(headers) and not from_support(message):
                review_candidates.append({
                    "message_id": message.get("id", ""),
                    "thread_id": message.get("threadId", ""),
                    "from": headers.get("from", "")[:500],
                    "reply_to": headers.get("reply-to", headers.get("from", ""))[:500],
                    "subject": subject[:300],
                    "date": headers.get("date", "")[:200],
                    "body": body[:4000],
                    "source_type": "shopify_contact_form" if contact_form else "email",
                })
            continue

        exact_matches += 1
        body_exact_matches += int(body_exact)
        subject_exact_matches += int(subject_exact)
        if dry_run:
            continue
        service.users().messages().modify(
            userId="me",
            id=message["id"],
            body={"addLabelIds": ["INBOX"], "removeLabelIds": ["SPAM"]},
        ).execute()
        rescued += 1

    return {
        "status": "partial" if page_token else ("dry_run" if dry_run else "completed"),
        "coverage_complete": not page_token,
        "next_page_token": page_token,
        "query": query,
        "current_awst_hour": now.hour,
        "required_awst_hour": only_hour,
        "messages_checked": len(message_refs),
        "exact_ord_matches": exact_matches,
        "body_exact_matches": body_exact_matches,
        "subject_exact_matches": subject_exact_matches,
        "rescued_to_inbox": rescued,
        "would_rescue": exact_matches if dry_run else 0,
        "left_in_spam": left_in_spam,
        "remaining_message_ids": remaining_message_ids,
        "review_candidate_count": len(review_candidates),
        "review_candidates": review_candidates,
        "dry_run": dry_run,
        "emails_sent": 0,
    }


def restore_verified_spam(service, payload: dict) -> dict:
    """Restore one specifically verified customer message from Spam to Inbox."""
    message_id = str(payload.get("message_id", "")).strip()
    thread_id = str(payload.get("thread_id", "")).strip()
    verification = str(payload.get("verification", "")).strip()
    allowed_verifications = {
        "shopify_order_match",
        "clear_your-store_customer_enquiry",
    }
    if not message_id or not thread_id:
        raise ValueError("message_id and thread_id are required")
    if verification not in allowed_verifications:
        raise ValueError(
            "verification must be shopify_order_match or clear_your-store_customer_enquiry"
        )

    message = service.users().messages().get(
        userId="me",
        id=message_id,
        format="full",
    ).execute()
    if message.get("threadId") != thread_id:
        raise RuntimeError("Spam message thread changed; rescan before restoring")
    labels = set(message.get("labelIds", []))
    if "TRASH" in labels:
        raise RuntimeError("Refusing to restore a message from Trash")
    if "SPAM" not in labels:
        return {
            "status": "already_not_spam",
            "message_id": message_id,
            "thread_id": thread_id,
            "emails_sent": 0,
        }

    headers = header_map(message)
    body, _ = authored_body(extract_body(message.get("payload", {})), headers)
    if not parseaddr(headers.get("from", ""))[1] or not body.strip():
        raise RuntimeError("Spam message no longer has a valid sender and authored body")
    if from_support(message) or is_automated(headers):
        raise RuntimeError("Refusing to restore an automated or support-originated message")

    service.users().messages().modify(
        userId="me",
        id=message_id,
        body={"addLabelIds": ["INBOX"], "removeLabelIds": ["SPAM"]},
    ).execute()
    return {
        "status": "restored_to_inbox",
        "message_id": message_id,
        "thread_id": thread_id,
        "verification": verification,
        "emails_sent": 0,
    }


def clear_reviewed_spam(service, payload: dict) -> dict:
    """Move an explicitly reviewed scan snapshot from Spam to recoverable Trash."""
    message_ids = payload.get("message_ids")
    if (not isinstance(message_ids, list) or not message_ids
            or len(message_ids) > 2000 or len(set(message_ids)) != len(message_ids)
            or any(not isinstance(mid, str) or not mid.strip() for mid in message_ids)):
        raise ValueError("Supply 1–2000 unique reviewed Spam message IDs")
    cleared = 0
    skipped = 0
    protected = 0
    for mid in message_ids:
        message = service.users().messages().get(userId="me", id=mid, format="full").execute()
        labels = set(message.get("labelIds", []))
        if "SPAM" not in labels:
            skipped += 1
            continue
        if "INBOX" in labels or "TRASH" in labels:
            raise RuntimeError("Refusing to clear a message outside ordinary Spam")
        headers = header_map(message)
        body, _ = authored_body(extract_body(message.get("payload", {})), headers)
        if ORD_ONLY_PATTERN.fullmatch(body.strip()) or ORD_ONLY_PATTERN.fullmatch(headers.get("subject", "").strip()):
            raise RuntimeError("Exact ORD customer candidate must be rescued before Spam clearing")
        service.users().messages().trash(userId="me", id=mid).execute()
        saved = service.users().messages().get(userId="me", id=mid, format="minimal").execute()
        if "TRASH" not in saved.get("labelIds", []) or "SPAM" in saved.get("labelIds", []):
            raise RuntimeError("Spam clearing was not verified; inspect before retry")
        cleared += 1
    return {"status": "completed", "moved_to_trash": cleared,
            "already_not_spam": skipped, "protected_in_spam": protected, "emails_sent": 0}


def trash_reviewed_unsubscribe(service, payload: dict) -> dict:
    """30 November: no reply; trash only the exact reviewed unsubscribe message."""
    required = ('thread_id', 'message_id', 'expected_customer_email', 'expected_body',
                'expected_intent', 'customer_context_fingerprint', 'unsubscribe_request_quote')
    if (payload.get('unsubscribe_only_reviewed') is not True
            or any(not isinstance(payload.get(key), str) or not payload[key].strip()
                   for key in required if key != 'expected_body')
            or not isinstance(payload.get('expected_body'), str)):
        raise ValueError('Exact current unsubscribe-only review and customer context are required')
    thread_id, message_id = payload['thread_id'], payload['message_id']
    with thread_lock(thread_id):
        messages = thread_messages(service, thread_id)
        if not messages or any(is_draft(m) for m in messages):
            raise RuntimeError('Preserve drafts and review the current thread before disposal')
        parent = messages[-1]
        if parent.get('id') != message_id or from_support(parent):
            raise RuntimeError('Unsubscribe request is no longer the latest message')
        body, form = authored_body(extract_body(parent.get('payload', {})), header_map(parent))
        intent = resolved_intent(parent, messages)
        if (body != payload['expected_body'] or intent != payload['expected_intent']
                or customer_identity(parent) != payload['expected_customer_email'].lower()
                or (is_automated(header_map(parent)) and not form and not is_unsubscribe_only(parent, messages))):
            raise RuntimeError('Authored unsubscribe intent or identity changed; review again')
        # A footer URL or inherited subject must never authorise disposal.
        quote = ' '.join(payload['unsubscribe_request_quote'].split())
        current = ' '.join(intent.split())
        direct = re.search(r"(?i)\b(?:please\s+unsubscribe(?:\s+me)?|unsubscribe\s+me|"
                           r"please\s+remove\s+me\s+from\s+(?:your|the|this)\s+(?:mailing|email)\s+list)\b", quote)
        if (quote not in current or not (direct or is_unsubscribe_only(parent, messages))
                or re.search(r"(?i)\b(?:don't|don’t|do\s+not|not\s+to)\s+unsubscribe\b", quote)):
            raise RuntimeError('Quote must be a current explicit unsubscribe request, not footer text')
        context = check_customer_context(service, parent, thread_id, messages,
                                         payload['customer_context_fingerprint'])
        if (not context.get('complete')
                or context.get('fingerprint') != payload['customer_context_fingerprint']):
            raise RuntimeError('Review the unchanged complete direct/form/Sent context first')
        labels = set(parent.get('labelIds', []))
        if 'TRASH' in labels and 'INBOX' not in labels:
            return {'status': 'already_trashed', 'message_id': message_id, 'emails_sent': 0}
        if 'INBOX' not in labels or labels.intersection({'SENT', 'DRAFT', 'SPAM', 'TRASH'}):
            raise RuntimeError('Only the exact current inbound Inbox request may be trashed')
        support_protection.assert_thread_actionable(service, thread_id)
        service.users().messages().trash(userId='me', id=message_id).execute()
        saved = service.users().messages().get(userId='me', id=message_id, format='minimal').execute()
        if 'TRASH' not in saved.get('labelIds', []) or 'INBOX' in saved.get('labelIds', []):
            raise RuntimeError('Unsubscribe disposal not verified; inspect current state before retry')
        return {'status': 'moved_to_trash', 'thread_id': thread_id,
                'message_id': message_id, 'emails_sent': 0}


def mark_reviewed_cold_outreach(service, payload: dict) -> dict:
    """Move one freshly reviewed, standalone non-customer enquiry to Spam."""
    thread_id = payload.get("thread_id", "")
    message_id = payload.get("message_id", "")
    if (not thread_id or not message_id or payload.get("classification") != "confirmed_cold_outreach"
            or payload.get("reviewed_non_customer") is not True
            or not payload.get("expected_body") or not payload.get("expected_customer_email")):
        raise ValueError("Exact message and reviewed cold-outreach evidence are required")
    with thread_lock(thread_id):
        messages = thread_messages(service, thread_id)
        if payload.get("owner_classified_spam") is True:
            # Explicit owner classification may cover outreach we already answered.
            # Bind the entire review, preserve Sent, and retain all write guards.
            snapshot = [{"id": m["id"], "body": authored_body(
                extract_body(m.get("payload", {})), header_map(m))[0]}
                for m in messages]
            if snapshot != payload.get("reviewed_thread"):
                raise RuntimeError("Owner-reviewed thread changed; review again")
            inbound = [m for m in messages if not from_support(m)]
            if (not inbound or inbound[-1]["id"] != message_id
                    or any(is_draft(m) or "TRASH" in m.get("labelIds", []) for m in messages)
                    or any(customer_identity(m) != payload["expected_customer_email"].lower()
                           for m in inbound)
                    or snapshot[-1]["body"] != payload["expected_body"]):
                raise RuntimeError("Owner-classified outreach identity or latest message mismatch")
            support_protection.assert_thread_actionable(service, thread_id)
            label_id = cold_outreach_label_id(service)
            for message in inbound:
                service.users().messages().modify(userId="me", id=message["id"], body={
                    "addLabelIds": ["SPAM", label_id], "removeLabelIds": ["INBOX"]}).execute()
            saved = thread_messages(service, thread_id)
            saved_by_id = {m["id"]: m for m in saved}
            if (set(saved_by_id) != {m["id"] for m in messages}
                    or any("SPAM" not in saved_by_id[m["id"]].get("labelIds", [])
                           or "INBOX" in saved_by_id[m["id"]].get("labelIds", []) for m in inbound)
                    or any(set(saved_by_id[m["id"]].get("labelIds", [])) != set(m.get("labelIds", []))
                           for m in messages if from_support(m))):
                raise RuntimeError("Owner-classified Spam move not verified; inspect before retry")
            return {"status": "moved_to_spam", "thread_id": thread_id,
                    "inbound_messages": len(inbound), "emails_sent": 0}
        if len(messages) != 1 or messages[0].get("id") != message_id:
            raise RuntimeError("Thread changed or contains other conversation; review before marking Spam")
        message = messages[0]
        labels = set(message.get("labelIds", []))
        if "SPAM" in labels:
            return {"status": "already_spam", "thread_id": thread_id, "message_id": message_id,
                    "emails_sent": 0}
        if "INBOX" not in labels or labels.intersection({"SENT", "DRAFT", "TRASH"}):
            raise RuntimeError("Only a standalone live Inbox enquiry may be marked Spam")
        headers = header_map(message)
        body, _ = authored_body(extract_body(message.get("payload", {})), headers)
        if body != payload["expected_body"] or customer_identity(message) != payload["expected_customer_email"].lower():
            raise RuntimeError("Message identity or authored content changed; review again")
        if re.search(r"(?i)\bORD\d+\b", headers.get("subject", "") + "\n" + body):
            raise RuntimeError("Order-referenced enquiry requires customer review")
        context = customer_context(service, customer_identity(message), {thread_id: messages})
        if not context["complete"] or any(item["thread_id"] != thread_id for item in context["threads"]):
            raise RuntimeError("Related customer conversation requires review")
        label_id = cold_outreach_label_id(service)
        service.users().messages().modify(userId="me", id=message_id,
            body={"addLabelIds": ["SPAM", label_id], "removeLabelIds": ["INBOX"]}).execute()
        saved = service.users().messages().get(userId="me", id=message_id, format="minimal").execute()
        if ("SPAM" not in saved.get("labelIds", []) or label_id not in saved.get("labelIds", [])
                or "INBOX" in saved.get("labelIds", [])):
            raise RuntimeError("Spam move not verified; inspect current message before retry")
        return {"status": "moved_to_spam", "thread_id": thread_id, "message_id": message_id,
                "emails_sent": 0}


def safe_attachment(path_value: str) -> Path:
    path = Path(path_value)
    if not path.is_absolute():
        path = ALLOWED_ATTACHMENT_ROOT / path.relative_to("assets") if path.parts and path.parts[0] == "assets" else WORKSPACE / path
    resolved = path.resolve(strict=True)
    if ALLOWED_ATTACHMENT_ROOT not in resolved.parents:
        raise ValueError(f"Attachment is outside the approved support asset directory: {path_value}")
    if not resolved.is_file():
        raise ValueError(f"Attachment is not a file: {path_value}")
    return resolved


def verify_tax_invoice_attachment(path: Path, data: bytes, body: str) -> None:
    invoice_root = ALLOWED_ATTACHMENT_ROOT / "tax-invoices"
    if invoice_root not in path.parents and not path.name.lower().startswith("tax-invoice-"):
        return
    invoice = re.fullmatch(r"tax-invoice-(ORD\d+)\.pdf", path.name)
    if invoice_root not in path.parents or not invoice:
        raise ValueError("Attach only the generated invoice PDF from the support tax-invoices directory")
    order_number = invoice.group(1)
    try:
        manifest_path = safe_attachment(str(path.with_suffix(".json")))
        manifest = json.loads(manifest_path.read_text())
    except (OSError, ValueError):
        raise ValueError("Regenerate the tax invoice and stage its matching generator JSON beside the PDF") from None
    if (not isinstance(manifest, dict) or manifest.get("format") != "your-store-tax-invoice-v2"
            or manifest.get("orderName") != "#" + order_number or not data.startswith(b"%PDF-")
            or manifest.get("pdfSha256") != hashlib.sha256(data).hexdigest()):
        raise ValueError("Tax invoice PDF does not match the current generator output; regenerate and review")
    references = set(re.findall(r"\bORD\d+\b", body.upper()))
    if references and order_number not in references:
        raise ValueError("Tax invoice does not match the order referenced in the reply")


def resolved_intent(parent: dict, messages=None) -> str:
    """Read a new email's subject and body together; inherited subjects are context.

    Do not let device signatures, identifiers or an ordinary body hide a request
    written in the subject. Keep both authored fields labelled for review, with
    substantive body text taking precedence when they conflict. Reply subjects
    remain available separately to callers, but never revive an old request.
    """
    headers = header_map(parent)
    body, form = authored_body(extract_body(parent.get("payload", {})), headers)
    subject = headers.get("subject", "").strip()
    prior = [m for m in (messages or []) if not is_draft(m)
             and not (from_support(m) and is_automated(header_map(m)))
             and message_timestamp(m) < message_timestamp(parent)]
    first = (not prior and not headers.get("in-reply-to") and not headers.get("references")
             and not re.match(r"(?i)^(?:re|fw|fwd)\s*:", subject))
    if first and subject and not form:
        return f"Subject: {subject}\n\nBody: {body}".strip()
    return body


def enforce_required_inline_media(
    parent: dict,
    body: str,
    attachments: list[str],
    inline_images: list[str],
    messages=None,
) -> list[str]:
    """Enforce the approved proof block for scam or website-trust concerns."""
    trust_context = resolved_intent(parent, messages)
    if not LEGITIMACY_CONCERN_PATTERN.search(trust_context):
        return inline_images

    if SCAMADVISER_URL not in body:
        raise ValueError("Scam or legitimacy replies must include the official ScamAdviser URL")
    attachment_paths = [safe_attachment(value) for value in attachments]
    if SCAMADVISER_IMAGE in attachment_paths:
        raise ValueError("The ScamAdviser screenshot must be inline, not a detached attachment")

    resolved_inline = [safe_attachment(value) for value in inline_images]
    if SCAMADVISER_IMAGE not in resolved_inline:
        inline_images = [*inline_images, str(SCAMADVISER_IMAGE)]
    return inline_images


def ensure_support_signature(body: str) -> str:
    """Return a plain-text reply ending in the configured __SIGNATURE_NAME__ sign-off."""
    value = body.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    signed_pattern = re.compile(
        rf"(?is)(?:^|\n)\s*(?:kind\s+)?regards,\s*\n+\s*{re.escape(SUPPORT_SIGNATURE_NAME)}\s*$"
    )
    if signed_pattern.search(value):
        return signed_pattern.sub(f"\n\nRegards,\n{SUPPORT_SIGNATURE_NAME}", value).lstrip("\n")

    regards_pattern = re.compile(r"(?is)(?:^|\n)\s*(?:kind\s+)?regards,\s*$")
    if regards_pattern.search(value):
        return regards_pattern.sub(
            f"\n\nRegards,\n{SUPPORT_SIGNATURE_NAME}", value
        ).lstrip("\n")

    return f"{value}\n\nRegards,\n{SUPPORT_SIGNATURE_NAME}".lstrip()


def inline_image_cid(path: Path, index: int) -> str:
    safe_name = re.sub(r"[^a-z0-9]+", "-", path.stem.casefold()).strip("-")
    return f"your-store-inline-{index}-{safe_name or 'image'}"


def build_html_reply(signed_body: str, inline_images: list[Path] | None = None) -> str:
    """Render reply copy, inline evidence images, and __SIGNATURE_NAME__'s signature."""
    lines = signed_body.splitlines()
    if lines and lines[-1].strip().casefold() == SUPPORT_SIGNATURE_NAME.casefold():
        lines = lines[:-1]
    if lines and re.fullmatch(r"(?i)(?:kind\s+)?regards,", lines[-1].strip()):
        lines = lines[:-1]
    content = "\n".join(lines).rstrip()
    escaped = html.escape(content)
    # The draft contract uses **...** for bold address lines. Escape first so
    # customer-provided text cannot inject HTML through the formatting path.
    escaped = re.sub(r"\*\*([^*\n]+)\*\*", r"<strong>\1</strong>", escaped).replace("\n", "<br>")
    inline_blocks = "".join(
        '<div style="margin:16px 0 20px">'
        f'<img src="cid:{inline_image_cid(path, index)}" '
        f'alt="{html.escape(path.stem.replace("-", " ").title())}" '
        'style="display:block;max-width:100%;height:auto;border:0">'
        '</div>'
        for index, path in enumerate(inline_images or [], start=1)
    )
    signature = (
        '<div><span style="font-size:x-small;color:rgb(34,34,34)">'
        f'<img width="420" height="165" alt="{SUPPORT_SIGNATURE_NAME}" '
        f'src="{html.escape(SUPPORT_SIGNATURE_IMAGE_URL, quote=True)}"><br>'
        "</span></div>"
    ) if SUPPORT_SIGNATURE_IMAGE_URL else f"<div>{html.escape(SUPPORT_SIGNATURE_NAME)}</div>"
    return (
        f'<div dir="ltr"><div>{escaped}</div>'
        f'{inline_blocks}<br><br><div>Regards,</div><br>{signature}</div>'
    )


def build_reply_message(
    parent: dict,
    body: str,
    attachments: list[str],
    inline_images: list[str] | None = None,
    *, delivery_photo_order: str | None = None,
) -> bytes:
    # Copy is plain text. Reject encoded input before it can be escaped again
    # or disguise wording from an operational-completion guard.
    body = validate_plain_reply(body)
    guard_payment_reassurance(parent, body)
    # All automated/draft paths share the same greeting policy. Never preserve
    # a model-generated email-derived name, even when an alternate helper sends.
    body = with_one_greeting(body, customer_greeting(parent))
    headers = header_map(parent)
    reply_to = parseaddr(headers.get("reply-to", headers.get("from", "")))[1]
    _, contact_form = authored_body(extract_body(parent.get("payload", {})), headers)
    if contact_form:
        form_address = parseaddr(contact_form.get("email", ""))[1]
        if not form_address or "@" not in form_address:
            raise ValueError("Contact form has no verified customer reply address")
        explicit_reply = parseaddr(headers.get("reply-to", ""))[1]
        if explicit_reply and explicit_reply.lower() != form_address.lower():
            raise ValueError("Contact form recipient conflicts with Reply-To; review required")
        reply_to = form_address
    if not reply_to:
        raise ValueError("Parent message has no valid reply address")

    subject = headers.get("subject", "").strip()
    if not re.match(r"(?i)^re\s*:", subject):
        subject = f"Re: {subject}" if subject else _public_support.expand("Re: Your __STORE_NAME__ enquiry")

    inline_paths = [safe_attachment(value) for value in (inline_images or [])]
    attachment_paths = [safe_attachment(value) for value in attachments]
    photo_root = ALLOWED_ATTACHMENT_ROOT / 'delivery-photos'
    if delivery_photo_order is not None or any(photo_root in p.parents for p in attachment_paths + inline_paths):
        if (not isinstance(delivery_photo_order, str) or not re.fullmatch(r'ORD\d+', delivery_photo_order)
                or not attachment_paths or inline_paths or '?' not in body):
            raise ValueError('Delivery location questions require the exact order, a question and attached photos')
        if any(p.parent != photo_root / delivery_photo_order or p.suffix.lower() not in {'.jpg', '.jpeg', '.png', '.webp'}
               for p in attachment_paths):
            raise ValueError('Attach only reviewed delivery images from this order')
        inbound_body, _ = authored_body(extract_body(parent.get('payload', {})), headers)
        references = set(re.findall(r'\bORD\d+\b', (subject + '\n' + inbound_body).upper()))
        if references and delivery_photo_order not in references:
            raise ValueError('Delivery photos do not match the referenced order')
        order = support_shopify.order_by_number(delivery_photo_order)
        if not support_shopify.identity_matches(reply_to, order):
            raise ValueError('Delivery photos may only go to a verified order email')
    message = MIMEMultipart("mixed") if attachments else (
        MIMEMultipart("related") if inline_paths else MIMEMultipart("alternative")
    )
    message["To"] = reply_to
    message["From"] = formataddr((_public_support.expand("__STORE_NAME__®"), SUPPORT_EMAIL))
    message["Subject"] = subject
    parent_message_id = headers.get("message-id", "").strip()
    if parent_message_id:
        message["In-Reply-To"] = parent_message_id
        references = headers.get("references", "").strip()
        message["References"] = f"{references} {parent_message_id}".strip()

    signed_body = ensure_support_signature(body)
    content_container = (
        MIMEMultipart("related") if attachments and inline_paths else (
            MIMEMultipart("alternative") if attachments else message
        )
    )
    alternative = (
        MIMEMultipart("alternative") if inline_paths else content_container
    )
    plain_body = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", signed_body)
    alternative.attach(MIMEText(plain_body, "plain", "utf-8"))
    alternative.attach(MIMEText(build_html_reply(signed_body, inline_paths), "html", "utf-8"))

    if inline_paths:
        content_container.attach(alternative)
        for index, path in enumerate(inline_paths, start=1):
            part = MIMEImage(path.read_bytes(), name=path.name)
            part.add_header("Content-ID", f"<{inline_image_cid(path, index)}>")
            part.add_header("Content-Disposition", "inline", filename=path.name)
            content_container.attach(part)

    if attachments:
        message.attach(content_container)
        for path in attachment_paths:
            data = path.read_bytes()
            verify_tax_invoice_attachment(path, data, body)
            if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".gif", ".webp"}:
                part = MIMEImage(data, name=path.name)
            else:
                part = MIMEApplication(data, _subtype="pdf" if path.suffix.lower() == ".pdf" else "octet-stream", name=path.name)
            part.add_header("Content-Disposition", "attachment", filename=path.name)
            message.attach(part)
    return message.as_bytes(policy=policy.SMTP)


def create_draft(service, payload: dict) -> dict:
    with thread_lock(str(payload.get('thread_id', ''))):
        return _create_draft(service, payload)


def _create_draft(service, payload: dict) -> dict:
    thread_id = str(payload.get("thread_id", "")).strip()
    parent_message_id = str(payload.get("message_id", "")).strip()
    body = str(payload.get("body", "")).strip()
    labels = payload.get("labels", [])
    attachments = payload.get("attachments", [])
    inline_images = payload.get("inline_images", [])
    if not thread_id or not parent_message_id or not body:
        raise ValueError("thread_id, message_id, and body are required")
    if not isinstance(labels, list) or any(label not in LABEL_NAMES for label in labels):
        raise ValueError(f"labels must be selected from: {', '.join(LABEL_NAMES)}")
    if not isinstance(attachments, list):
        raise ValueError("attachments must be a list")
    if not isinstance(inline_images, list):
        raise ValueError("inline_images must be a list")

    messages = thread_messages(service, thread_id)
    parent = next((message for message in messages if message.get("id") == parent_message_id), None)
    if parent is None or is_draft(parent) or from_support(parent):
        raise ValueError("Parent message is not a valid inbound message in the requested thread")
    if is_unsubscribe_only(parent, messages):
        raise RuntimeError('Unsubscribe request must be trashed without a reply or draft')
    if is_pure_thank_you(parent):
        raise RuntimeError("Pure thank-you must be filed without a reply or draft")
    inline_images = enforce_required_inline_media(
        parent, body, attachments, inline_images, messages
    )
    parent_timestamp = message_timestamp(parent)
    if any(is_draft(message) for message in messages):
        return {
            "status": "duplicate_skipped",
            "thread_id": thread_id,
            "message_id": parent_message_id,
        }
    newer_non_drafts = [
        message for message in messages
        if not is_draft(message) and message_timestamp(message) > parent_timestamp
        and not (from_support(message) and is_automated(header_map(message)))
    ]
    if newer_non_drafts:
        raise RuntimeError("Thread changed after candidate scan; rescan before drafting")

    guard_agreed_exchange(parent, messages, body)
    attachments = support_confirmation_evidence.enforce(
        payload, attachments, safe_attachment=safe_attachment,
        order_matches=lambda order: order_request_matches(parent, order),
    )
    raw = base64.urlsafe_b64encode(
        build_reply_message(parent, body, attachments, inline_images, delivery_photo_order=payload.get('delivery_photo_order'))
    ).decode("ascii")
    draft = service.users().drafts().create(
        userId="me",
        body={"message": {"raw": raw, "threadId": thread_id}},
    ).execute()
    support_drafts.remember(service, draft['id'], parent_message_id,
                            str(payload.get('blocking_reason', 'needs_fact_check')))

    requested_labels = ["actioned", *[label for label in labels if label != "actioned"]]
    ids = label_ids(service)
    service.users().threads().modify(
        userId="me",
        id=thread_id,
        body={"addLabelIds": [ids[label] for label in dict.fromkeys(requested_labels)]},
    ).execute()

    return {
        "status": "draft_created",
        "draft_id": draft.get("id"),
        "thread_id": thread_id,
        "message_id": parent_message_id,
        "labels_applied": [LABEL_NAMES[label] for label in dict.fromkeys(requested_labels)],
        "attachments": [Path(value).name for value in attachments],
        "inline_images": [Path(value).name for value in inline_images],
        "signature_name": SUPPORT_SIGNATURE_NAME,
        "signature_embedded": True,
    }


def guard_payment_reassurance(parent: dict, body: str) -> None:
    """Keep routine amendment charge checks internal unless costs were asked."""
    if not re.search(r"(?i)\b(?:size|exchange)\b|\b(?:changed|updated)\b[^\n.]*\border\b", body):
        return
    reassurance = re.search(
        r"(?i)\b(?:paid|original|order)\s+total\s+(?:is\s+|remains?\s+|stays?\s+)?unchanged\b|"
        r"\b(?:no|without(?:\s+any)?)\s+(?:extra|additional|further)\s+(?:charge|cost|payment)s?\b|"
        r"\b(?:nothing|anything)\s+extra\s+to\s+pay\b|"
        r"\bat\s+no\s+(?:extra|additional)\s+cost\b",
        body,
    )
    if not reassurance:
        return
    current, _ = authored_body(extract_body(parent.get('payload', {})), header_map(parent))
    headers = header_map(parent)
    # A first message may ask about costs in its subject. An inherited reply
    # subject or quoted old question must not authorise unsolicited reassurance.
    if not headers.get('in-reply-to') and not headers.get('references') and not re.match(r'(?i)^re\s*:', headers.get('subject', '')):
        current = headers.get('subject', '') + '\n' + current
    if not re.search(r"(?i)\b(?:cost|charge|fee|price|pay|payment|total|balance)s?\b", current):
        raise ValueError('Omit unsolicited total/no-extra-payment reassurance from size-change and exchange confirmations; keep charge checks internal')


def validate_saved_reply(parent: dict, raw: bytes) -> None:
    """Validate the actual saved MIME, not just replacement payload copy."""
    message = BytesParser(policy=policy.default).parsebytes(raw)
    parts = list(message.walk())
    plain = [part.get_content() for part in parts if part.get_content_type() == 'text/plain']
    rendered = [strip_html(part.get_content()) for part in parts if part.get_content_type() == 'text/html']
    for body in plain + rendered:
        guard_payment_reassurance(parent, strip_quoted_history(body))


def validate_plain_reply(body: str) -> str:
    """Check the original text and return its customer-facing copy."""
    # A deployment may restrict particular tracking formats. No origin/country
    # restriction is inherited from another merchant.
    suffixes = _public_support.settings().get('tracking', {}).get('restricted_origin_suffixes', [])
    if not isinstance(suffixes, list) or any(not isinstance(s, str) or not re.fullmatch(r'[A-Z]{2}', s) for s in suffixes):
        raise ValueError('Tracking suffix policy must contain explicit two-letter uppercase codes')
    if suffixes and re.search(r'(?i)(?<![a-z0-9])[a-z]{2}\d{9}(?:' + '|'.join(suffixes) + r')(?![a-z0-9])', unquote(body)):
        raise ValueError('Origin tracking identifier is restricted by your configured customer-link policy')
    if re.search(r"(?i)\b(?:made|manufactured|produced)\s+in\b|\bsourced\s+from\b|\bcountry\s+of\s+origin\b|\b[a-z]+[- ]made\b", body):
        raise ValueError('Product-origin claims require human review and verified facts under your local policy')
    if re.search(r"(?i)\bi\s+(?:don['’]t|do\s+not)\s+want\s+to\s+assume\b", body):
        raise ValueError("State verified support facts directly; check unresolved details before asking the customer")
    if "\u2014" in body:
        raise ValueError("Em dashes are not allowed in support replies; rewrite with a full stop, comma or parentheses")
    if html.unescape(body) != body:
        raise ValueError("Reply body must be plain text, not HTML entities; use literal apostrophes")
    return customer_courier_copy(body)


def file_completed_reply(service, thread_id, parent_id, sent_id, labels=()):
    """File a verified completed reply, preserving new inbound mail and drafts.

    Callers decide completion from their domain evidence, never from a label.
    Only snapshot message IDs are modified so a racing reply stays in Inbox.
    """
    messages = thread_messages(service, thread_id)
    parent = next((m for m in messages if m['id'] == parent_id), None)
    sent = next((m for m in messages if m['id'] == sent_id), None)
    if not parent or not sent or not from_support(sent) or 'SENT' not in sent.get('labelIds', []) or is_automated(header_map(sent)):
        raise RuntimeError('Verified parent and substantive Sent reply required before filing')
    if message_timestamp(sent) <= message_timestamp(parent):
        raise RuntimeError('Completion must follow the inbound request')
    if any(is_draft(m) or (not from_support(m) and message_timestamp(m) > message_timestamp(sent)) for m in messages):
        return {'status': 'new_work_retained', 'archived': False}
    ids = label_ids(service)
    selected = list(dict.fromkeys(['actioned', *labels]))
    mids = [m['id'] for m in messages]
    service.users().messages().batchModify(userId='me', body={
        'ids': mids, 'addLabelIds': [ids[k] for k in selected], 'removeLabelIds': ['INBOX']}).execute()
    for mid in mids:
        saved = service.users().messages().get(userId='me', id=mid, format='minimal').execute()
        if 'INBOX' in saved.get('labelIds', []) or ids['actioned'] not in saved.get('labelIds', []):
            raise RuntimeError('Sent reply filing not verified; do not resend')
    current = thread_messages(service, thread_id)
    if not any('INBOX' in m.get('labelIds', []) for m in current):
        support_cases.close(thread_id)
    return {'status': 'completed_reply_archived', 'archived': True}


def file_tracking_reply(service, thread_id, parent_id, sent_id):
    return file_followup_reply(service, thread_id, parent_id, sent_id, 'waiting_tracking')


def file_followup_reply(service, thread_id, parent_id, sent_id, disposition):
    """File an answered enquiry, not its unresolved follow-up obligation.

    Only the reviewed prefix is filed. Any newer inbound stays in Inbox.
    The labelled, durable case is explicitly consumed by scan_candidates.
    """
    messages = thread_messages(service, thread_id)
    parent = next((m for m in messages if m['id'] == parent_id), None)
    sent = next((m for m in messages if m['id'] == sent_id), None)
    if (not parent or not sent or not from_support(sent) or is_automated(header_map(sent))
            or 'SENT' not in sent.get('labelIds', []) or 'TRASH' in sent.get('labelIds', [])
            or message_timestamp(sent) <= message_timestamp(parent)):
        raise RuntimeError('A retained substantive Sent reply is required for Follow-up filing')
    if any(is_draft(m) for m in messages):
        raise RuntimeError('Preserve drafts before Follow-up filing')
    case = support_cases.read()['cases'].get(action_id(thread_id), {})
    sent_field = {'waiting_tracking': 'tracking_reply_message_id', 'waiting_customer': 'clarification_message_id'}[disposition]
    if (case.get('disposition') != disposition or case.get('message_id') != parent_id
            or case.get(sent_field) != sent_id):
        raise RuntimeError('Exact durable obligation required before Follow-up filing')
    followup_id = followup_label_id(service, create=True)
    actioned_id = label_ids(service)['actioned']
    mids = [m['id'] for m in messages if message_timestamp(m) <= message_timestamp(sent)]
    service.users().messages().batchModify(userId='me', body={
        'ids': mids, 'addLabelIds': [actioned_id, followup_id], 'removeLabelIds': ['INBOX']}).execute()
    for mid in mids:
        saved = service.users().messages().get(userId='me', id=mid, format='minimal').execute()
        labels = saved.get('labelIds', [])
        if 'INBOX' in labels or not {actioned_id, followup_id}.issubset(labels):
            raise RuntimeError('Follow-up filing not verified; do not resend')
    return {'status': 'answered_tracking_filed' if disposition == 'waiting_tracking' else 'customer_question_filed',
            'followup_retained': True}


def validate_resolved_forward(message, review, resolution, messages, order):
    """A reviewed transport copy is not a new request; never infer this from age."""
    body = extract_body(message.get('payload', {}))
    if (not isinstance(review, dict) or review.get('no_new_request') is not True
            or not isinstance(review.get('reason'), str) or not review['reason'].strip()
            or review.get('resolution_message_id') != resolution['id']
            or review.get('body_sha256') != hashlib.sha256(body.encode()).hexdigest()
            or attachment_metadata(message)
            or content_security.message_security(message)['requires_review']):
        raise ValueError('Exact reviewed duplicate-forward evidence is required')
    sender = parseaddr(header_map(message).get('from', ''))[1].lower()
    if sender not in {SUPPORT_EMAIL, _public_support.expand('partnerships@__STORE_DOMAIN__'), 'owner@example.invalid'}:
        raise ValueError('Only a reviewed internal forward may use transport-copy filing')
    # Match the whole body. Added commentary, nested forwards and new requests
    # outside the reviewed quoted body must not disappear during extraction.
    forwarded = re.fullmatch(
        r'\s*-{5,} Forwarded message -{5,}\s*\nFrom: ([^\n]+)\n'
        r'Date: ([^\n]+)\nSubject: ([^\n]+)\nTo: ([^\n]+)\n\s*\n(.+)',
        body.replace('\r\n', '\n').replace('\r', '\n'), re.DOTALL)
    if not forwarded or 'Forwarded message' in forwarded.group(5):
        raise ValueError('A standalone complete forwarded request is required')
    address = parseaddr(forwarded.group(1))[1].lower()
    # Gmail can repeat an unquoted email as the display name. Python's strict
    # address parser rejects that otherwise unambiguous generated header.
    repeated_address = re.fullmatch(r'([^\s<>]+@[^\s<>]+)\s*<\1>', forwarded.group(1), re.IGNORECASE)
    if not address and repeated_address:
        address = repeated_address.group(1).lower()
    recipients = {a.lower() for _, a in getaddresses([header_map(resolution).get('to', '')])}
    number = str((order or {}).get('name') or (order or {}).get('order_number') or '').lstrip('#').upper()
    references = lambda text: {v.upper() for v in re.findall(r'(?i)\bORD\d+\b', text)}
    if (not number or address not in recipients
            or references(forwarded.group(3) + '\n' + forwarded.group(5)) != {number}
            or references(header_map(resolution).get('subject', '') + '\n'
                          + extract_body(resolution.get('payload', {}))) != {number}
            or not any(not from_support(m) and not is_draft(m)
                       and customer_identity(m) == address
                       and message_timestamp(m) < message_timestamp(resolution)
                       and number in references(header_map(m).get('subject', '') + '\n'
                                                + extract_body(m.get('payload', {})))
                       for m in messages)):
        raise ValueError('Forward must match the verified order and original resolved customer')


def validate_reply_chain_identity(message, review, resolution, messages, address):
    """Link this case's alternate sender, not a reusable alias or a newer request."""
    if not isinstance(review, dict):
        raise ValueError('Exact reviewed alternate-sender reply-chain evidence is required')
    linked = next((m for m in messages if m['id'] == review.get('linked_message_id')), None)
    if (review.get('same_issue_verified') is not True
            or not str(review.get('reason') or '').strip()
            or review.get('resolution_message_id') != resolution['id']
            or review.get('body_sha256') != hashlib.sha256(extract_body(message.get('payload', {})).encode()).hexdigest()
            or not linked or linked['id'] == message['id']
            or review.get('linked_body_sha256') != hashlib.sha256(extract_body(linked.get('payload', {})).encode()).hexdigest()
            or customer_identity(linked) != address or not customer_identity(message)
            or from_support(message) or from_support(linked) or is_draft(message) or is_draft(linked)
            or is_automated(header_map(message)) or is_automated(header_map(linked))
            or content_security.message_security(message)['requires_review']
            or content_security.message_security(linked)['requires_review']):
        raise ValueError('Exact reviewed alternate-sender reply-chain evidence is required')
    reference = str(review.get('case_reference') or '').upper()
    if not re.fullmatch(r'(?:ORD|SIN|SUS|YT)\d+', reference):
        raise ValueError('A shared exact order or tracking reference is required')
    for item in (message, linked, resolution):
        if not re.search(r'(?<![A-Z0-9])' + re.escape(reference) + r'(?![A-Z0-9])',
                         header_map(item).get('subject', '').upper()):
            raise ValueError('Reply-chain messages and resolution must share the exact case reference')
    def message_id(item):
        value = header_map(item).get('message-id', '').strip()
        return value if re.fullmatch(r'<[^<>\s]+@[^<>\s]+>', value) else None
    def reply_ids(item):
        headers = header_map(item)
        return set(re.findall(r'<[^<>\s]+@[^<>\s]+>',
                              headers.get('in-reply-to', '') + ' ' + headers.get('references', '')))
    source_id, linked_id = message_id(message), message_id(linked)
    if (not source_id or not linked_id or source_id == linked_id
            or not ((source_id in reply_ids(linked) and message_timestamp(message) < message_timestamp(linked))
                    or (linked_id in reply_ids(message) and message_timestamp(linked) < message_timestamp(message)))
            or max(message_timestamp(message), message_timestamp(linked)) >= message_timestamp(resolution)):
        raise ValueError('A real earlier RFC reply chain is required; newer enquiries stay open')


def file_resolved_case(service, payload: dict) -> dict:
    """Archive explicitly reviewed copies of one resolved enquiry, without sends.

    Semantic same-issue review belongs to the caller. Immutable message ID
    snapshots, exact identity and a Sent resolution are enforced. Explicitly
    reviewed internal forwards may postdate that resolution, not new requests.
    Modify only reviewed message IDs so a concurrently arriving reply stays open.
    """
    if payload.get("same_issue_verified") is not True or not payload.get("resolution_evidence"):
        raise ValueError("Reviewed same-issue resolution evidence is required")
    snapshots = payload.get("threads", [])
    if not snapshots or len(snapshots) > 20:
        raise ValueError("Supply 1–20 reviewed thread snapshots")
    loaded = {}
    for item in snapshots:
        tid = item["thread_id"]
        messages = thread_messages(service, tid)
        if sorted(m["id"] for m in messages) != sorted(item["message_ids"]):
            raise RuntimeError("Case changed after review; rescan before filing")
        if any(is_draft(m) for m in messages):
            raise RuntimeError("Existing draft requires review before filing")
        loaded[tid] = messages
    resolution = next((m for ms in loaded.values() for m in ms
                       if m["id"] == payload.get("resolution_message_id")), None)
    if (not resolution or not from_support(resolution) or "SENT" not in resolution.get("labelIds", [])
            or 'TRASH' in resolution.get('labelIds', []) or is_automated(header_map(resolution))):
        raise ValueError("A substantive verified Sent resolution is required")
    address = str(payload.get("customer_email", "")).lower()
    if not address or address not in {a.lower() for _, a in getaddresses([header_map(resolution).get("to", "")])}:
        raise ValueError("Resolution recipient must match the exact customer")
    identity_order = None
    identity_evidence = payload.get('order_identity_evidence') or {}
    if identity_evidence:
        import support_shopify
        identity_order = support_shopify.order_by_number(identity_evidence.get('order_number'))
        if not order_request_matches(resolution, identity_order):
            raise ValueError('Sent resolution must concern the exact verified order')
    all_messages = [m for ms in loaded.values() for m in ms]
    email_source_thread = None
    email_source_sender = None
    email_evidence = payload.get('shopify_email_change')
    if email_evidence:
        parent = next((m for m in all_messages if m['id'] == payload.get('resolution_parent_id')), None)
        if not parent or from_support(parent):
            raise ValueError('Exact acknowledgement parent required')
        verify_shopify_email_completion(service, parent, extract_body(resolution.get('payload', {})).strip(), email_evidence)
        email_source_thread = email_evidence['request_thread_id']
        request = next((m for m in loaded.get(email_source_thread, []) if m['id'] == email_evidence['request_message_id']), None)
        if not request:
            raise ValueError('Original correction must be in the filing snapshot')
        email_source_sender = customer_identity(request)
    forward_reviews = {r['message_id']: r for r in payload.get('resolved_forward_reviews', [])}
    ack_reviews = {r['message_id']: r for r in payload.get('acknowledgement_reviews', [])}
    identity_reviews = {r['message_id']: r for r in payload.get('reply_chain_identity_reviews', [])}
    if len(identity_reviews) != len(payload.get('reply_chain_identity_reviews', [])):
        raise ValueError('Each alternate-sender message needs one unambiguous review')
    for mid, review in identity_reviews.items():
        message = next((m for m in all_messages if m['id'] == mid and not from_support(m)), None)
        if message is None:
            raise ValueError('Reviewed alternate sender must be in the exact filing snapshot')
        validate_reply_chain_identity(message, review, resolution, all_messages, address)
    for mid, review in forward_reviews.items():
        message = next((m for m in all_messages if m['id'] == mid and not from_support(m)), None)
        if message is None:
            raise ValueError('Reviewed forward must be in the exact filing snapshot')
        validate_resolved_forward(message, review, resolution, all_messages, identity_order)
    for mid, review in ack_reviews.items():
        message = next((m for m in all_messages if m['id'] == mid), None)
        if message is None or review.get('resolution_message_id') != resolution['id']:
            raise ValueError('Reviewed acknowledgement must match this resolution and snapshot')
        validate_acknowledgement_review(message, all_messages, review)
    for tid, messages in loaded.items():
        inbound = [m for m in messages if not from_support(m)]
        if not inbound or any(customer_identity(m) != address and
                              not (tid == email_source_thread and customer_identity(m) == email_source_sender) and
                              m['id'] not in forward_reviews and
                              m['id'] not in identity_reviews and
                              not (identity_order and order_request_matches(m, identity_order)) for m in inbound):
            raise ValueError("Each case thread must belong to the same verified customer")
        if any(message_timestamp(m) > message_timestamp(resolution)
               and m['id'] not in forward_reviews and m['id'] not in ack_reviews for m in inbound):
            raise RuntimeError("New customer follow-up remains actionable")
    ids = label_ids(service)
    message_ids = list(dict.fromkeys(m["id"] for ms in loaded.values() for m in ms))
    service.users().messages().batchModify(userId="me", body={
        "ids": message_ids, "addLabelIds": [ids["actioned"]], "removeLabelIds": ["INBOX"]
    }).execute()
    for mid in message_ids:
        saved = service.users().messages().get(userId="me", id=mid, format="minimal").execute()
        labels = saved.get("labelIds", [])
        if "INBOX" in labels or ids["actioned"] not in labels:
            raise RuntimeError("Resolved-case filing not verified; do not resend")
    resolution_tid = next(tid for tid, messages in loaded.items() if any(m['id'] == resolution['id'] for m in messages))
    cases = support_cases.read()['cases']
    carried_tracking = cases.get(action_id(resolution_tid), {}).get('disposition') == 'waiting_tracking'
    for tid in loaded:
        case = cases.get(action_id(tid), {})
        if case.get('disposition') != 'waiting_tracking' or (tid != resolution_tid and carried_tracking):
            support_cases.close(tid)
    return {"status": "resolved_case_archived", "threads": len(loaded), 'thread_ids': list(loaded), "messages": len(message_ids), "emails_sent": 0}


def validate_acknowledgement_review(parent, messages, review):
    """Bind semantic review of a non-template thank-you to its exact text and reply."""
    import hashlib
    text, form = authored_body(extract_body(parent.get('payload', {})), header_map(parent))
    if (not isinstance(review, dict) or review.get('no_new_request') is not True
            or not isinstance(review.get('reason'), str) or not review['reason'].strip()
            or form or attachment_metadata(parent) or '?' in text
            or not re.search(r'(?i)\b(?:thanks?|thank\s*you|appreciat\w*)\b', text)
            or review.get('body_sha256') != hashlib.sha256(text.encode()).hexdigest()):
        raise ValueError('Exact reviewed acknowledgement text with no new request is required')
    sent = next((m for m in messages if m['id'] == review.get('resolution_message_id')), None)
    if (not sent or not from_support(sent) or 'SENT' not in sent.get('labelIds', [])
            or is_automated(header_map(sent)) or message_timestamp(sent) >= message_timestamp(parent)
            or customer_identity(parent) not in {a.lower() for _, a in getaddresses([header_map(sent).get('to', '')])}):
        raise ValueError('A preceding verified customer resolution is required')


def file_thank_you(service, payload: dict) -> dict:
    """Label and archive one verified thank-you-only reply without sending mail."""
    thread_id = str(payload.get("thread_id", "")).strip()
    message_id = str(payload.get("message_id", "")).strip()
    if not thread_id or not message_id:
        raise ValueError("thread_id and message_id are required")
    with thread_lock(thread_id):
        messages = thread_messages(service, thread_id)
        parent = next((message for message in messages if message.get("id") == message_id), None)
        if parent is None or from_support(parent) or is_draft(parent):
            raise ValueError("Message is not a valid inbound message in the requested thread")
        if not is_pure_thank_you(parent):
            validate_acknowledgement_review(parent, messages, payload.get('acknowledgement_review'))
        if any(is_draft(m) for m in messages):
            raise RuntimeError('Existing draft requires review before filing')
        later_inbound = [
            message for message in messages
            if not from_support(message) and not is_draft(message)
            and message_timestamp(message) > message_timestamp(parent)
        ]
        if later_inbound:
            raise RuntimeError("A newer customer message exists; do not file this thread")
        ids = label_ids(service)
        case = support_cases.read()['cases'].get(action_id(thread_id), {})
        keep_followup = (case.get('disposition') == 'waiting_tracking' or
                         case.get('blocking_reason') == 'delivery_photo_location')
        added = [ids['actioned']]
        if keep_followup:
            added.append(followup_label_id(service, create=True))
        # Limit filing to reviewed IDs so a concurrently arriving reply stays open.
        service.users().messages().batchModify(userId="me", body={
            "ids": [m['id'] for m in messages], "addLabelIds": added, "removeLabelIds": ["INBOX"]}).execute()
        for message in messages:
            verified = service.users().messages().get(userId='me', id=message['id'], format='minimal').execute()
            labels = set(verified.get('labelIds', []))
            if ids['actioned'] not in labels or 'INBOX' in labels:
                raise RuntimeError('Thank-you filing verification failed')
        if not keep_followup and not any('INBOX' in m.get('labelIds', []) for m in thread_messages(service, thread_id)):
            support_cases.close(thread_id)
        return {"status": "filed_no_reply", "thread_id": thread_id, "message_id": message_id, "emails_sent": 0}


def requested_delivery_carrier(parent, messages=None):
    """A carrier-choice question needs a live carrier check, not an amendment."""
    text = resolved_intent(parent, messages)
    if re.search(r'(?i)\b(?:via|with|using|use|by|through)\s+(?:auspost|australia\s+post)\b', text):
        return 'Australia Post'
    return None


def validate_courier_delivery_reply(parent, messages, body, evidence):
    requested = requested_delivery_carrier(parent, messages)
    if not evidence:
        existing_order = re.search(r'(?i)\bORD\d+\b', header_map(parent).get('subject', '') + ' ' + resolved_intent(parent, messages))
        if requested and existing_order:
            raise ValueError('AusPost carrier-choice enquiry requires fresh courier_delivery_evidence before replying')
        return
    checked = datetime.fromisoformat(str(evidence.get('checked_at', '')).replace('Z', '+00:00'))
    now = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__')))
    url = str(evidence.get('url', ''))
    parsed = urlparse(url)
    number = str(evidence.get('tracking_number', ''))
    order = str(evidence.get('order_number', ''))
    if (checked.tzinfo is None or not 0 <= (now - checked).total_seconds() <= 900
            or evidence.get('rendered_match') is not True or evidence.get('order_tracking_match') is not True
            or evidence.get('destination_country_code') != 'AU'
            or evidence.get('carrier_name') != 'Australia Post'
            or parsed.scheme != 'https' or parsed.hostname not in {'auspost.com.au', 'www.auspost.com.au'}
            or parsed.username or parsed.password
            or not re.fullmatch(r'[A-Za-z0-9]{6,80}', number)
            or parsed.path != '/mypost/track/details/' + number
            or not re.fullmatch(r'ORD\d+', order) or order not in body or url not in body
            or not str(evidence.get('actual_event', '')).strip()
            or not re.search(r'(?i)\b(?:Australia Post|AusPost)\b', body)):
        raise ValueError('Fresh exact matched AusPost result, order, event and full link required')
    start = evidence.get('estimated_delivery_start')
    if start:
        first = datetime.fromisoformat(start).date()
        end = datetime.fromisoformat(evidence.get('estimated_delivery_end') or start).date()
        shown = str(evidence.get('estimate_text', ''))
        day = str(first.day)
        month = first.strftime('%b')
        date_pattern = rf'\b{day}\s+{month}(?:[a-z]+)?\b|\b{re.escape(first.isoformat())}\b'
        if (first < now.date() or end < first
                or not re.search(rf'\b{day}\b', shown) or month.lower() not in shown.lower()
                or not re.search(date_pattern, body, re.IGNORECASE)
                or not re.search(r'(?i)estimat|expect|as early as', body)):
            raise ValueError('Reply must include the earliest current courier delivery date as an estimate')
        if re.search(r"(?i)get back to you|we'll check|will check|shipping insurance|refund your payment in full", body):
            raise ValueError('A current courier date replaces generic investigation and insurance boilerplate')
    elif evidence.get('estimate_status') != 'not_published':
        raise ValueError('Record the courier estimate or explicitly verified absence, not an unverified lookup')


def send_reply(service, payload: dict) -> dict:
    with thread_lock(payload.get("thread_id", "")):
        return _send_reply(service, payload)


def address_clarification_body(parent, messages, evidence, order):
    """22 October: ask about an address exception, never choose a remedy/address."""
    checked = datetime.fromisoformat(str(evidence.get('checked_at', '')).replace('Z', '+00:00'))
    if (checked.tzinfo is None or not 0 <= (datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))) - checked).total_seconds() <= 900
            or evidence.get('rendered_match') is not True
            or evidence.get('current_exception') is not True
            or evidence.get('reviewed_address_resolution') is not True
            or not order_request_matches(parent, order) or order.get('cancelledAt')):
        raise ValueError('Fresh matched tracking, reviewed address intent and exact live order required')
    event = str(evidence.get('actual_event', ''))
    if not re.search(r'(?i)(?:incorrect|insufficient|incomplete|invalid|wrong)[ /-]*(?:shipping[ /-]*)?address', event):
        raise ValueError('Tracking must actually report an incorrect/incomplete address')
    text = resolved_intent(parent, messages).replace('’', "'")
    conflict = re.search(r"(?i)\bcancel\w*\b|\b(?:chargeback|lawyer|legal\s+action|compensat\w*|payment\s+dispute)\b|"
                         r"\b(?:immediate|instant)\s+refund\b|\brefund\b[^.!?\n]{0,25}\b(?:now|today|immediately)\b", text)
    conditional = re.search(r"(?i)\bif\s+(?:not|you\s+(?:can't|cannot|don't|do\s+not)|this\s+(?:can't|cannot|isn't|is\s+not))\b|"
                            r"\b(?:resolve|fix|deliver)\w*\b[^.!?\n]{0,60}\bor\s+(?:a\s+)?refund\b", text)
    if conflict or (owner_refund_review(messages) and not conditional):
        raise RuntimeError('Unconditional refund/cancellation or dispute still needs owner review')
    number = str(evidence.get('tracking_number', ''))
    tracking = support_shopify.graphql('query($id:ID!){order(id:$id){fulfillments{displayStatus trackingInfo{number}}}}',
                                       {'id': order['id']})['order']
    numbers = {str(t.get('number') or '') for f in (tracking or {}).get('fulfillments', [])
               for t in f.get('trackingInfo', [])}
    url = urlparse(str(evidence.get('url', '')))
    if (not number or number not in numbers or url.scheme != 'https' or not url.hostname
            or url.username or url.password or number not in unquote(url.path + '?' + url.query)):
        raise ValueError('Tracking evidence must match this physical fulfilment and its exact result URL')
    if any(f.get('displayStatus') == 'DELIVERED' and any(str(t.get('number') or '') == number
               for t in f.get('trackingInfo', [])) for f in (tracking or {}).get('fulfillments', [])):
        raise RuntimeError('Already delivered tracking is not a current address exception')
    address = (support_shopify.address(order) if order.get('shippingAddress') else
               dict.fromkeys(support_shopify.ADDRESS_FIELDS, ''))
    lines = [address['address1'], address['address2'],
             ' '.join(filter(None, (address['city'], address['provinceCode'], address['zip']))), address['countryCode']]
    saved = ('\n'.join('**' + line.strip() + '**' for line in lines if line.strip()) or
             '**No delivery address is saved on this order.**')
    name = str((order.get('customer') or {}).get('firstName') or address['firstName']).strip()
    body = (f"Hi {name or 'there'},\n\nI'm sorry you're having trouble with the delivery of {order['name']}. "
            "The tracking reports an incorrect or incomplete address.\n\n"
            "Could you please confirm the delivery address supplied on your order:\n\n" + saved)
    alternative = str(evidence.get('suggested_address', '')).strip()
    if alternative:
        source = urlparse(str(evidence.get('address_check_url', '')))
        if evidence.get('address_check_reviewed') is not True or source.scheme != 'https' or not source.hostname:
            raise ValueError('An alternative address needs a reviewed address-check source')
        body += ("\n\nAn address lookup suggests a different location:\n\n" +
                 '\n'.join('**' + line.strip() + '**' for line in alternative.splitlines() if line.strip()) +
                 "\n\nWhich address is correct? Please include any missing unit or delivery details.")
    else:
        body += "\n\nPlease confirm the full delivery address, including any unit number, street, city, state and postcode."
    return body + "\n\nRegards,"


def send_address_clarification(service, payload):
    """Narrow send-only authority; retain all payment/order/filing owner holds."""
    if not isinstance(service, support_protection.ProtectedGmail):
        raise ValueError('Protected Gmail service required')
    thread_id, message_id = payload['thread_id'], payload['message_id']
    with thread_lock(thread_id):
        messages = thread_messages(service, thread_id)
        parent = max((m for m in messages if not from_support(m) and not is_draft(m)), key=message_timestamp)
        if parent['id'] != message_id or 'INBOX' not in parent.get('labelIds', []):
            raise RuntimeError('Exact current Inbox request required')
        context = check_customer_context(service, parent, thread_id, messages,
                                         payload.get('customer_context_fingerprint'))
        if not context.get('complete'):
            raise RuntimeError('Complete current customer context required')
        if any(is_draft(m) for m in messages):
            raise RuntimeError('Preserve existing drafts; address clarification needs draft review')
        held = support_cases.read()['cases'].get(action_id(thread_id), {})
        if held.get('blocking_reason') == 'angry_refund' and any(
                held.get(k) != v for k, v in (('message_id', message_id),
                    ('customer_context_fingerprint', context['fingerprint']))):
            raise RuntimeError('An older or unrelated owner decision must remain held')
        evidence = payload['address_clarification_evidence']
        order = support_shopify.order_by_number(evidence['order_number'])
        body = address_clarification_body(parent, messages, evidence, order)
        previous = service.owner_authorizer
        def authorize(current_service, tid, operation):
            if tid != thread_id or operation != 'send':
                return False
            current = thread_messages(current_service, tid)
            check_customer_context(current_service, parent, tid, current, context['fingerprint'])
            if any(not is_draft(m) and message_timestamp(m) > message_timestamp(parent) for m in current):
                raise RuntimeError('Thread changed before address clarification send')
            return True
        service.owner_authorizer = authorize
        try:
            return _send_reply(service, {**payload, 'body': body, 'labels': [], 'attachments': [],
                'inline_images': [], 'delay_followup': False, 'warehouse_acknowledgement': False,
                '_address_clarification': True, 'send_authorized': True,
                'resolution_status': 'verified', 'escalation_required': False})
        finally:
            service.owner_authorizer = previous


def guard_agreed_exchange(parent, messages, body):
    """Do not turn an explicit or continuing exchange into refund-and-reorder."""
    validate_plain_reply(body)
    current_body, _ = authored_body(extract_body(parent.get("payload", {})), header_map(parent))
    if re.search(r"(?i)\brefund\b", current_body):
        return  # Customer explicitly asks to change remedy; normal policy QA applies.
    explicit_exchange = re.search(
        r"(?is)\bexchange\b|\b(?:send|return)\b.{0,100}\bback\b.{0,100}\b(?:get|size|men.s|women.s)\b",
        current_body,
    )
    continuing = re.search(r"(?i)\b(?:receipt|proof|postage|replacement|correct\s+size)\b", current_body)
    if not explicit_exchange and not continuing:
        return
    prior = [m for m in messages if from_support(m) and not is_draft(m)
             and message_timestamp(m) < message_timestamp(parent)]
    agreed = "\n".join(strip_quoted_history(extract_body(m.get("payload", {}))) for m in prior)
    exchange = re.search(r"(?is)\b(?:exchange|replacement)\b|\b(?:ship|shipped|send|sent)\b.{0,100}\b(?:size|US\s*\d+)\b|\bUS\s*\d+\b.{0,50}\bshipped\b", agreed)
    remedy_text = re.sub(r"(?i)\bno need to (?:place|pay for) (?:a )?(?:new|another) order\b", "", body)
    if (explicit_exchange or exchange) and re.search(r"(?i)\brefund(?:ed)?\b|\b(?:place|pay\s+for)\s+(?:a\s+)?(?:new|another)\s+order\b|\breorder\b", remedy_text):
        raise RuntimeError("Requested or agreed exchange must not become a refund or new purchase")


def verify_gift_card_completion(parent, thread_id, body, evidence):
    """A resend claim requires the exact provider-accepted notification journal."""
    path = WORKSPACE / 'STORE/SYSTEMS/email/support-gift-card-actions.json'
    state = json.loads(path.read_text()) if path.exists() else {'actions': {}}
    record = state['actions'].get(evidence.get('plan_id'), {})
    if (record.get('status') not in {'accepted', 'confirmed'} or not record.get('accepted_at')
            or record.get('provider_card_id') != record.get('card_id')
            or record.get('thread_id') != thread_id or record.get('message_id') != parent['id']
            or record.get('target_email') != customer_identity(parent)
            or body != record.get('confirmation_body')):
        raise RuntimeError('Gift-card confirmation requires its exact accepted Shopify notification evidence')


def verify_shopify_email_request(service, parent: dict, evidence: dict) -> dict:
    """Bind the requested address to the original correction and current answer."""
    number = str(evidence.get('order_number', '')).lstrip('#').upper()
    email = str(evidence.get('expected_email', '')).strip().lower()
    if not re.fullmatch(r'ORD\d+', number) or not re.fullmatch(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", email):
        raise ValueError('Exact order and requested email required')
    source_id = evidence.get('request_thread_id')
    source = thread_messages(service, source_id)
    request = next((m for m in source if m['id'] == evidence.get('request_message_id')), None)
    if not request or from_support(request) or is_draft(request):
        raise ValueError('Original customer email-change request required')
    text, _ = authored_body(extract_body(request.get('payload', {})), header_map(request))
    answer, _ = authored_body(extract_body(parent.get('payload', {})), header_map(parent))
    explicit = re.search(r'(?is)\b(?:correct|change|update)\b.{0,180}\bemail\b|\bemail\b.{0,180}\b(?:correct|change|update)\b', text)
    addresses = lambda value: {a.lower().rstrip('.') for a in re.findall(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+", value)}
    if (not explicit or email not in addresses(text + '\n' + answer)
            or customer_identity(parent) != email or message_timestamp(request) > message_timestamp(parent)):
        raise ValueError('Requested email must appear in the authored correction or its current clarification')
    support_protection.assert_thread_actionable(service, source_id)
    context = check_customer_context(service, request, source_id, source, evidence.get('request_context_fingerprint'))
    if not context.get('complete') or context['fingerprint'] != evidence.get('request_context_fingerprint'):
        raise RuntimeError('Fresh original correction context required')
    if any(message_timestamp(m) > message_timestamp(parent) and not is_draft(m)
           and not from_support(m) and not is_automated(header_map(m)) for m in source):
        raise RuntimeError('Newer source correspondence requires review')
    order = support_shopify.order_by_number(number)
    # A clarification may inherit a mistyped confirmation code. A preceding
    # verified Sent lookup can bind it to the exact canonical order, not a fuzzy code.
    linked_reply = any(from_support(m) and 'SENT' in m.get('labelIds', [])
        and not is_automated(header_map(m))
        and message_timestamp(request) < message_timestamp(m) <= message_timestamp(parent)
        and customer_identity(request) in {a.lower() for _, a in getaddresses([header_map(m).get('to', '')])}
        and number in {v.upper() for v in re.findall(r'(?i)\bORD\d+\b',
            strip_quoted_history(extract_body(m.get('payload', {}))))} for m in source)
    if not (order_request_matches(request, order) or order_request_matches(parent, order) or linked_reply):
        raise RuntimeError('Correction is not bound to the exact Shopify order')
    return order


def shopify_email_confirmation_body(parent, number, email):
    return (_public_support.expand(f"{customer_greeting(parent)}\n\nI'm sorry we didn't confirm this sooner. "
            f"We've updated the email address for order #{number} to {email}.\n\nRegards,\n__SIGNATURE_NAME__"))


def verify_shopify_email_completion(service, parent: dict, body: str, evidence: dict) -> None:
    """Confirm only the requested, freshly saved order email, never a new edit."""
    order = verify_shopify_email_request(service, parent, evidence)
    number = str(evidence['order_number']).lstrip('#').upper()
    email = str(evidence['expected_email']).strip().lower()
    source = thread_messages(service, evidence['request_thread_id'])
    request = next(m for m in source if m['id'] == evidence['request_message_id'])
    if str(order.get('email') or '').lower() != email:
        raise RuntimeError('Saved Shopify email and acknowledgement recipient must match request')
    if datetime.fromisoformat(order['updatedAt'].replace('Z', '+00:00')).timestamp() <= message_timestamp(request) / 1000:
        raise RuntimeError('No saved update after the request')
    expected = shopify_email_confirmation_body(parent, number, email)
    # Keep this completion route limited to an email-only acknowledgement.
    if body != expected:
        raise ValueError('Email completion must use the verified email-only acknowledgement')


def verify_shopify_size_completion(parent: dict, body: str, evidence: dict) -> None:
    """Allow a completion claim only after a fresh, charge-neutral Shopify read-back."""
    import support_shopify

    number = str(evidence.get('order_number', '')).lstrip('#').upper()
    requested = evidence.get('expected_sampleproduct_variants')
    size = re.fullmatch(r"(?i)(men's|women's)\s+(AU|US)\s*(\d+)", str(evidence.get('requested_size', '')).strip())
    if not re.fullmatch(r'ORD\d+', number) or not isinstance(requested, list) or not requested:
        raise ValueError('Exact Shopify size-change order and final variants are required')
    if not size or re.search(r'(?i)\b(?:refund(?:ed)?|processed)\b', body):
        raise ValueError('One resolved customer size and a size-only completion claim are required')
    axis, system, number_size = ('M' if size[1].lower().startswith('men') else 'W'), size[2].upper(), size[3]
    if not re.search(rf"(?i)\b{size[1]}\s+{system}\s*{number_size}\b", body):
        raise ValueError('Completion copy does not state the resolved customer size')
    expected = {}
    for item in requested:
        variant_id, quantity = item.get('variant_id'), item.get('quantity')
        if not re.fullmatch(r'gid://shopify/ProductVariant/\d+', str(variant_id)) or type(quantity) is not int or quantity < 1:
            raise ValueError('Invalid final SampleProduct variant allocation')
        expected[variant_id] = expected.get(variant_id, 0) + quantity
    if number not in body.upper() or not re.search(r"(?i)\b(?:I(?:'ve| have)|we(?:'ve| have))\s+(?:changed|updated)\b", body):
        raise ValueError('Shopify size completion copy must name the order and completed change')
    order = support_shopify.order_by_number(number)
    if not order_request_matches(parent, order):
        raise RuntimeError('Customer request is not bound to the Shopify order')
    query = '''query($id:ID!){order(id:$id){name updatedAt cancelledAt displayFinancialStatus
      currentTotalPriceSet{presentmentMoney{amount currencyCode}}
      totalReceivedSet{presentmentMoney{amount currencyCode}}
      totalOutstandingSet{presentmentMoney{amount currencyCode}}
      lineItems(first:250){nodes{title currentQuantity unfulfilledQuantity requiresShipping
        variant{id title}}pageInfo{hasNextPage}}}}'''
    live = support_shopify.graphql(query, {'id': order['id']})['order']
    if (not live or live['name'].lstrip('#').upper() != number or live['cancelledAt']
            or live['displayFinancialStatus'] != 'PAID'
            or live['lineItems']['pageInfo']['hasNextPage']):
        raise RuntimeError('Final Shopify order state is incomplete or not paid and active')
    if datetime.fromisoformat(live['updatedAt'].replace('Z', '+00:00')).timestamp() <= message_timestamp(parent) / 1000:
        raise RuntimeError('No Shopify order edit after the customer request was verified')
    money = lambda key: live[key]['presentmentMoney']
    if (money('currentTotalPriceSet') != money('totalReceivedSet') or
            float(money('totalOutstandingSet')['amount']) != 0):
        raise RuntimeError('Shopify size edit changed the customer charge or has an outstanding balance')
    actual = {}
    requested_variant_seen = False
    for item in live['lineItems']['nodes']:
        if 'sampleproduct' not in item['title'].lower() or 'insole' not in item['title'].lower():
            continue
        quantity = item['currentQuantity']
        if type(quantity) is not int or type(item['unfulfilledQuantity']) is not int:
            raise RuntimeError('SampleProduct quantity or fulfilment evidence is incomplete')
        if quantity <= 0:
            continue
        if item['requiresShipping'] is not True or item['unfulfilledQuantity'] != quantity or not item['variant']:
            raise RuntimeError('A current SampleProduct pair is already fulfilled or lacks its variant')
        variant_id = item['variant']['id']
        actual[variant_id] = actual.get(variant_id, 0) + quantity
        if variant_id in expected and re.search(rf'(?i)\b{axis}\s*{system}\s*{number_size}\b', item['variant']['title']):
            requested_variant_seen = True
    if actual != expected or not requested_variant_seen:
        raise RuntimeError('Final Shopify SampleProduct variants do not match the claimed size allocation')
    ledger = WORKSPACE / 'STORE/SYSTEMS/email/size-change-whatsapp-sent.json'
    if ledger.exists() and any(r.get('order_number') == number and r.get('status') not in
            {'superseded', 'customer_notified', 'sent'} for r in json.loads(ledger.read_text()).get('requests', [])):
        raise RuntimeError('An unresolved WhatsApp size-change handoff also exists')


def _send_reply(service, payload: dict) -> dict:
    """Send one verified scheduled reply against the exact latest inbound message."""
    thread_id = str(payload.get("thread_id", "")).strip()
    parent_message_id = str(payload.get("message_id", "")).strip()
    body = str(payload.get("body", "")).strip()
    labels = payload.get("labels", [])
    attachments = payload.get("attachments", [])
    inline_images = payload.get("inline_images", [])
    if payload.get("send_authorized") is not True:
        raise ValueError("send_authorized must be true")
    if payload.get("resolution_status") != "verified":
        raise ValueError("resolution_status must be verified")
    if payload.get("escalation_required") is not False:
        raise ValueError("escalation_required must be false")
    if 'delay_followup' in payload and not isinstance(payload['delay_followup'], bool):
        raise ValueError('delay_followup must be a boolean')
    delay_followup = payload.get('delay_followup') is True
    if delay_followup and not str(payload.get('customer_context_fingerprint') or '').strip():
        raise ValueError('Tracking follow-through requires the reviewed customer-context fingerprint')
    if not thread_id or not parent_message_id or not body:
        raise ValueError("thread_id, message_id, and body are required")
    if not isinstance(labels, list) or any(label not in LABEL_NAMES for label in labels):
        raise ValueError(f"labels must be selected from: {', '.join(LABEL_NAMES)}")
    if not isinstance(attachments, list):
        raise ValueError("attachments must be a list")
    if not isinstance(inline_images, list):
        raise ValueError("inline_images must be a list")

    messages = thread_messages(service, thread_id)
    parent = next((message for message in messages if message.get("id") == parent_message_id), None)
    if parent is None or is_draft(parent) or from_support(parent):
        raise ValueError("Parent message is not a valid inbound message in the requested thread")
    if is_unsubscribe_only(parent, messages):
        raise RuntimeError('Unsubscribe request must be trashed without a reply or draft')
    _, contact_form = authored_body(extract_body(parent.get("payload",{})), header_map(parent))
    if is_automated(header_map(parent)) and not contact_form:
        raise RuntimeError("Refusing to reply to an automated message")
    if is_pure_thank_you(parent):
        raise RuntimeError("Pure thank-you must be filed without a reply")
    inline_images = enforce_required_inline_media(
        parent, body, attachments, inline_images, messages
    )

    parent_timestamp = message_timestamp(parent)
    later_non_drafts = [
        message for message in messages
        if not is_draft(message) and message_timestamp(message) > parent_timestamp
        and not (from_support(message) and is_automated(header_map(message)))
    ]
    if later_non_drafts:
        if any(from_support(message) for message in later_non_drafts):
            return {
                "status": "duplicate_skipped",
                "thread_id": thread_id,
                "message_id": parent_message_id,
                "emails_sent": 0,
            }
        raise RuntimeError("Thread changed after candidate scan; rescan before sending")
    owned_draft = support_drafts.owned(service, messages, parent_message_id)

    context = check_customer_context(service, parent, thread_id, messages, payload.get("customer_context_fingerprint"))
    photo_order = payload.get('delivery_photo_order')
    if photo_order is not None and (not context.get('complete')
            or context['fingerprint'] != payload.get('customer_context_fingerprint')
            or delay_followup or payload.get('warehouse_acknowledgement') or payload.get('_address_clarification')):
        raise ValueError('Delivery photos require the current reviewed context and a dedicated customer question')
    validate_courier_delivery_reply(parent, messages, body, payload.get('courier_delivery_evidence'))
    warehouse_ack = payload.get('warehouse_acknowledgement') is True
    if warehouse_ack and not support_warehouse_inquiries.has_verified_question(thread_id, parent_message_id):
        raise RuntimeError('Warehouse acknowledgement requires a verified outgoing question')
    support_warehouse_inquiries.guard_customer_send(thread_id, parent_message_id,
        acknowledgement_body=body if warehouse_ack else None)
    guard_agreed_exchange(parent, messages, body)
    attachments = support_confirmation_evidence.enforce(
        payload, attachments, safe_attachment=safe_attachment,
        order_matches=lambda order: order_request_matches(parent, order),
    )

    completion_claim = re.search(r"(?i)(?:\b(?:I(?:'ve| have)|we(?:'ve| have))\s+(?:changed|updated|processed|refunded)\b|\b(?:has|have) been (?:changed|updated|refunded|processed)\b)", body)
    if payload.get('shopify_email_change') is not None:
        verify_shopify_email_completion(service, parent, body, payload['shopify_email_change'])
    elif payload.get('shopify_size_change') is not None:
        verify_shopify_size_completion(parent, body, payload['shopify_size_change'])
    elif payload.get('gift_card_resend') is not None:
        verify_gift_card_completion(parent, thread_id, body, payload['gift_card_resend'])
    elif completion_claim or (re.search(r'(?i)gift[ -]?card', body)
            and re.search(r'(?i)\b(?:resent|re-sent|sent again)\b', body)):
        raise RuntimeError("Operational completion replies must use their evidence-bound workflow, not ordinary send-env")
    sent = send_verified(service, build_reply_message(parent, body, attachments, inline_images, delivery_photo_order=photo_order),
                         ["support-reply", thread_id, parent_message_id], thread_id,
                         draft_id=owned_draft['draft_id'] if owned_draft else None,
                         before_send=(lambda: support_drafts.assert_unchanged(service, owned_draft,
                             validate_raw=lambda raw: validate_saved_reply(parent, raw))) if owned_draft else None)
    if delay_followup:
        # Keep a durable obligation before any further reads or filing. The
        # pre-send fingerprint deliberately requires fresh post-send review.
        support_cases.record({
            'thread_id': thread_id, 'message_id': parent_message_id,
            'customer_context_fingerprint': payload['customer_context_fingerprint'],
            'disposition': 'waiting_tracking', 'blocking_reason': 'delivery_update_promised',
            'next_action': 'Monitor tracking under the delivery follow-up rules. Close verified, undisputed delivery silently; keep unresolved issues open.',
            'tracking_reply_message_id': sent['id'],
        })
    requested_labels = ["actioned", *[label for label in labels if label != "actioned"]]
    label_error = ""
    try:
        if photo_order:
            history = thread_messages(service, thread_id)
            post_send = customer_context(service, customer_identity(parent), {thread_id: history})
            due = datetime.now(AWST)
            for _ in range(2):
                due += timedelta(days=1)
                while due.weekday() >= 5:
                    due += timedelta(days=1)
            record_case(service, {'thread_id': thread_id, 'message_id': parent_message_id,
                'customer_context_fingerprint': post_send['fingerprint'], 'disposition': 'waiting_customer',
                'clarification_message_id': sent['id'], 'blocking_reason': 'delivery_photo_location',
                'due_at': due.isoformat(), 'next_action': 'Check the customer’s reply about the location in the delivery photos. If unfamiliar or the parcel is still missing, continue the courier investigation; do not close as delivered.'})
        elif delay_followup:
            file_tracking_reply(service, thread_id, parent_message_id, sent['id'])
        elif not warehouse_ack and not payload.get('_address_clarification'):
            file_completed_reply(service, thread_id, parent_message_id, sent['id'], labels)
    except Exception as exc:
        label_error = str(exc)

    return {
        "status": "sent" if not label_error else "sent_label_failed",
        "sent_message_id": sent.get("id"),
        "thread_id": thread_id,
        "message_id": parent_message_id,
        "warehouse_waiting_retained": warehouse_ack,
        "address_confirmation_pending": payload.get('_address_clarification') is True,
        "tracking_followup_retained": delay_followup,
        **({'delivery_photo_question_retained': not label_error} if photo_order else {}),
        "labels_applied": [] if label_error or warehouse_ack or payload.get('_address_clarification') else (
            [LABEL_NAMES['actioned'], FOLLOWUP_LABEL_NAME] if delay_followup or photo_order else
            [LABEL_NAMES[label] for label in dict.fromkeys(requested_labels)]),
        "label_error": label_error,
        "attachments": [Path(value).name for value in attachments],
        "inline_images": [Path(value).name for value in inline_images],
        "signature_name": SUPPORT_SIGNATURE_NAME,
        "signature_embedded": True,
        "emails_sent": sent["emails_sent"],
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe = subparsers.add_parser("probe")
    probe.add_argument("--json", action="store_true")

    scan = subparsers.add_parser("scan")
    scan.add_argument("--max-threads", type=int, default=50)
    scan.add_argument("--newer-than-days", type=int, default=0)
    scan.add_argument("--page-token")
    scan.add_argument("--summary-only", action="store_true")
    scan.add_argument("--priority-size-only", action="store_true")

    spam = subparsers.add_parser("spam-rescue")
    spam.add_argument("--max-messages", type=int, default=100)
    spam.add_argument("--newer-than-days", type=int, default=0)
    spam.add_argument("--only-hour", type=int, choices=range(24))
    spam.add_argument("--dry-run", action="store_true")
    spam.add_argument("--page-token")

    subparsers.add_parser(
        "spam-restore-env",
        help=(
            "Restore one verified Spam message from the "
            "STORE_SPAM_RESTORE_PAYLOAD JSON environment value"
        ),
    )
    subparsers.add_parser(
        "spam-clear-env",
        help="Move reviewed remaining Spam IDs from STORE_SPAM_CLEAR_PAYLOAD to Trash",
    )
    subparsers.add_parser(
        "spam-mark-env",
        help="Move one reviewed Inbox cold-outreach message from STORE_SPAM_MARK_PAYLOAD to Spam",
    )
    subparsers.add_parser(
        "unsubscribe-trash-env",
        help="Trash a reviewed unsubscribe-only request from STORE_UNSUBSCRIBE_TRASH_PAYLOAD without replying",
    )

    create = subparsers.add_parser("create")
    create.add_argument("--input", required=True, help="Path to a UTF-8 JSON draft payload")

    subparsers.add_parser(
        "create-env",
        help="Create a draft from the STORE_SUPPORT_DRAFT_PAYLOAD JSON environment value",
    )

    subparsers.add_parser(
        "send-env",
        help="Send a verified scheduled reply from STORE_SUPPORT_SEND_PAYLOAD",
    )
    subparsers.add_parser(
        "file-thank-you-env",
        help="File a verified pure thank-you from STORE_THANK_YOU_PAYLOAD without replying",
    )
    subparsers.add_parser("file-resolved-env", help="Archive reviewed resolved case copies using STORE_RESOLVED_CASE_PAYLOAD")
    subparsers.add_parser('case-env', help='Record verified waiting or exceptional case state from STORE_CASE_PAYLOAD')
    subparsers.add_parser('return-release-env', help='Reclassify an exact reviewed standard return from STORE_RETURN_RELEASE_PAYLOAD')
    subparsers.add_parser('address-clarification-env', help='Send only a verified address question from STORE_ADDRESS_CLARIFICATION_PAYLOAD; retain owner/payment holds')

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    service = gmail_service()

    if args.command == 'address-clarification-env':
        result = send_address_clarification(service, json.loads(os.environ['STORE_ADDRESS_CLARIFICATION_PAYLOAD']))
    elif args.command == 'return-release-env':
        result = release_standard_return_case(service, json.loads(os.environ['STORE_RETURN_RELEASE_PAYLOAD']))
    elif args.command == "probe":
        profile = service.users().getProfile(userId="me").execute()
        result = {
            "mailbox": profile.get("emailAddress"),
            "labels": label_ids(service),
            "send_capability_used": False,
        }
    elif args.command == "scan":
        result = scan_candidates(service, args.max_threads, args.newer_than_days, args.page_token)
        if args.priority_size_only:
            result = priority_size_worklist(result)
        elif args.summary_only:
            result.pop("candidates", None)
            result.pop("review_queue", None)
    elif args.command == "spam-rescue":
        result = spam_rescue(
            service,
            max_messages=args.max_messages,
            newer_than_days=args.newer_than_days,
            dry_run=args.dry_run,
            only_hour=args.only_hour,
            page_token=args.page_token,
        )
    elif args.command == "spam-restore-env":
        payload_value = os.environ.get("STORE_SPAM_RESTORE_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_SPAM_RESTORE_PAYLOAD is required")
        result = restore_verified_spam(service, json.loads(payload_value))
    elif args.command == "spam-clear-env":
        payload_value = os.environ.get("STORE_SPAM_CLEAR_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_SPAM_CLEAR_PAYLOAD is required")
        result = clear_reviewed_spam(service, json.loads(payload_value))
    elif args.command == "unsubscribe-trash-env":
        result = trash_reviewed_unsubscribe(service, json.loads(os.environ['STORE_UNSUBSCRIBE_TRASH_PAYLOAD']))
    elif args.command == "spam-mark-env":
        payload_value = os.environ.get("STORE_SPAM_MARK_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_SPAM_MARK_PAYLOAD is required")
        result = mark_reviewed_cold_outreach(service, json.loads(payload_value))
    elif args.command == "create":
        input_path = Path(args.input).resolve(strict=True)
        payload = json.loads(input_path.read_text(encoding="utf-8"))
        result = create_draft(service, payload)
    elif args.command == "create-env":
        payload_value = os.environ.get("STORE_SUPPORT_DRAFT_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_SUPPORT_DRAFT_PAYLOAD is required")
        result = create_draft(service, json.loads(payload_value))
    elif args.command == "send-env":
        payload_value = os.environ.get("STORE_SUPPORT_SEND_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_SUPPORT_SEND_PAYLOAD is required")
        result = send_reply(service, json.loads(payload_value))
    elif args.command == "file-resolved-env":
        result = file_resolved_case(service, json.loads(os.environ["STORE_RESOLVED_CASE_PAYLOAD"]))
    elif args.command == 'case-env':
        result = record_case(service, json.loads(os.environ['STORE_CASE_PAYLOAD']))
    else:
        payload_value = os.environ.get("STORE_THANK_YOU_PAYLOAD", "")
        if not payload_value:
            raise ValueError("STORE_THANK_YOU_PAYLOAD is required")
        result = file_thank_you(service, json.loads(payload_value))

    json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 1 if result.get("status") in {"partial", "sent_label_failed"} else 0


if __name__ == "__main__":
    raise SystemExit(main())
