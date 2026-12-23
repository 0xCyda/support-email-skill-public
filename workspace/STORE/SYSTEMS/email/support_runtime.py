"""Shared crash-safe state and Gmail send primitives. No network activity on import."""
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

import base64
import fcntl
import hashlib
import json
import os
import tempfile
from contextlib import contextmanager
from datetime import datetime, timezone
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MAIL_LEDGER = ROOT / "support-send-ledger.json"
BROWSER_COMMAND = ['/usr/bin/python3', str(ROOT.parents[2] / 'scripts/windows_chrome_harness.py')]


def browser_environment(**extra):
    """Keep CDP local without changing proxied external API traffic."""
    # Every browser consumer owns an explicit task target. Connecting must not
    # create a separate daemon-startup blank outside that cleanup scope.
    env = {**os.environ, 'WINDOWS_CHROME_DAEMON': 'windows-support',
           'BH_ATTACH_ON_START': '0',
           'PYTHONPATH': str(_public_support.REPO) + os.pathsep + os.environ.get('PYTHONPATH', ''), **extra}
    hosts = []
    for value in (env.get('NO_PROXY', ''), env.get('no_proxy', ''), '127.0.0.1,localhost,::1'):
        for host in value.split(','):
            if host.strip() and host.strip() not in hosts:
                hosts.append(host.strip())
    env.update(NO_PROXY=','.join(hosts), no_proxy=','.join(hosts))
    return env


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def atomic_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(name, 0o600)
        os.replace(name, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


@contextmanager
def file_lock(path):
    """Fail visibly on overlapping workers; never silently overwrite their state."""
    path = Path(str(path) + ".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another worker owns this operation; defer and retry next run") from exc
        yield
    finally:
        os.close(fd)


def action_id(*parts):
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()


def same_message_lines(actual, expected):
    """Multiline WhatsApp rendering may add empty lines, never change content.

    Keep legacy single-line evidence exact. Do not collapse spaces, punctuation,
    address fields, extra nonempty lines or the stored raw outgoing proof.
    """
    if not isinstance(actual, str) or not isinstance(expected, str):
        return False
    if actual == expected:
        return True
    return '\n' in expected and [line for line in actual.replace('\r\n', '\n').split('\n') if line] == expected.split('\n')


def thread_lock(thread_id):
    return file_lock(ROOT / ".locks" / action_id("thread", thread_id))


def _headers(message):
    return {h["name"].lower(): h["value"] for h in message.get("payload", {}).get("headers", [])}


def customer_reminders_enabled(state_path=None):
    """Read the mailbox's durable reminder policy, including in older workers.

    Stores predating the policy retain their former behaviour. The live mailbox
    explicitly disables it; preserve that flag whenever updating its journal.
    """
    path = Path(state_path or MAIL_LEDGER.with_name('support-customer-reminders.json'))
    state = json.loads(path.read_text()) if path.exists() else {}
    return state.get('enabled', True) is True


def assert_customer_reminders_enabled(state_path=None):
    if not customer_reminders_enabled(state_path):
        raise RuntimeError('Automatic customer follow-up reminders have been removed by Owner')


def send_verified(service, raw_bytes, action_key, thread_id=None, ledger_path=None, *, reconcile_only=False, draft_id=None, before_send=None):
    """Persist intent BEFORE send. A lost response is reconciled, never resent blindly.

    Ledger identity is the business action, not template text. MIME boundary changes
    do not create a new action. Records contain hashes and message IDs, not bodies.
    """
    ledger_path = Path(ledger_path or MAIL_LEDGER)
    reminder = (isinstance(action_key, (list, tuple)) and bool(action_key)
                and action_key[0] == 'support-customer-reminder')
    if reminder and not reconcile_only:
        assert_customer_reminders_enabled(ledger_path.with_name('support-customer-reminders.json'))
    msg = BytesParser(policy=policy.SMTP).parsebytes(raw_bytes)
    key = action_id(action_key)
    rfc_id = _public_support.expand(f"<sb-{key}@__STORE_DOMAIN__>")
    if "Message-ID" in msg:
        del msg["Message-ID"]
    msg["Message-ID"] = rfc_id
    expected = {
        "to": sorted(a.lower() for _, a in getaddresses(msg.get_all("To", []))),
        "subject": str(msg.get("Subject", "")),
        "in-reply-to": str(msg.get("In-Reply-To", "")),
    }
    content = [(p.get_content_type(), p.get_filename(), p.get_payload(decode=True).hex())
               for p in msg.walk() if not p.is_multipart()]
    digest = action_id(expected, content)
    with file_lock(ledger_path):
        ledger = json.loads(ledger_path.read_text()) if ledger_path.exists() else {"version": 1, "actions": {}}
        entry = ledger["actions"].get(key)

        def verify(message_id):
            item = service.users().messages().get(userId="me", id=message_id, format="raw").execute()
            received = BytesParser(policy=policy.SMTP).parsebytes(base64.urlsafe_b64decode(item["raw"]))
            headers = {k.lower(): str(v).strip() for k, v in received.items()}
            actual = {
                "to": sorted(a.lower() for _, a in getaddresses([headers.get("to", "")])),
                "subject": headers.get("subject", ""),
                "in-reply-to": headers.get("in-reply-to", ""),
            }
            normalized_expected = {**expected, "subject": expected["subject"].strip(),
                                   "in-reply-to": expected["in-reply-to"].strip()}
            received_content = [(p.get_content_type(), p.get_filename(), p.get_payload(decode=True).hex())
                                for p in received.walk() if not p.is_multipart()]
            # Gmail may rewrite RFC Message-ID. The ID returned by send is authoritative,
            # but only together with exact recipients, thread, parent and all MIME parts.
            identity_matches = entry.get("message_id") == message_id or headers.get("message-id") == rfc_id
            if ("SENT" not in item.get("labelIds", []) or "TRASH" in item.get("labelIds", []) or not identity_matches
                    or actual != normalized_expected or received_content != content
                    or (thread_id and item.get("threadId") != thread_id)):
                raise RuntimeError("Sent-copy identity verification failed; do not resend")
            entry.update(status="verified", message_id=message_id, verified_at=now_iso(),
                         actual_rfc_message_id=headers.get("message-id"))
            atomic_json(ledger_path, ledger)
            return message_id

        if entry:
            if entry.get("digest") != digest:
                raise RuntimeError("This action already has a different send intent; human reconciliation required")
            if entry.get("message_id"):
                return {"id": verify(entry["message_id"]), "emails_sent": 0, "status": "duplicate_verified"}
            found = service.users().messages().list(
                userId="me", q=f"rfc822msgid:{rfc_id[1:-1]}", includeSpamTrash=True, maxResults=10,
            ).execute().get("messages", [])
            if len(found) == 1:
                return {"id": verify(found[0]["id"]), "emails_sent": 0, "status": "reconciled"}
            # These typed local guard failures occur before the HTTP request.
            # Only a fresh, exact owner-decision authorizer may recover them.
            from support_protection import ProtectedGmail, assert_thread_actionable
            if (not found and entry.get('last_error_type') == 'OwnerReviewRequired'
                    and isinstance(service, ProtectedGmail) and service.owner_authorizer
                    and service.owner_authorizer(service, thread_id, 'send')):
                assert_thread_actionable(service, thread_id, 'send')
                entry.setdefault('rejected_attempts', []).append({
                    'attempted_at': entry.get('attempted_at'),
                    'last_error_type': entry['last_error_type'],
                    'reconciled_at': now_iso(),
                })
                atomic_json(ledger_path, ledger)
            else:
                raise RuntimeError("Prior send outcome is unknown; retained for reconciliation, not automatically resent")

        if reconcile_only:
            raise RuntimeError("No recorded send exists; reconciliation cannot create a new email")
        if before_send:
            before_send()
        if reminder:
            assert_customer_reminders_enabled(ledger_path.with_name('support-customer-reminders.json'))
        # Avoid creating an ambiguous send intent for owner-managed mail.
        from support_protection import ProtectedGmail, assert_thread_actionable
        if isinstance(service, ProtectedGmail) and thread_id:
            assert_thread_actionable(service, thread_id)
        entry = {**(entry or {}), "status": "attempting", "digest": digest, "rfc_message_id": rfc_id, "attempted_at": now_iso()}
        ledger["actions"][key] = entry
        atomic_json(ledger_path, ledger)
        request = {"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode("ascii")}
        if thread_id:
            request["threadId"] = thread_id
        try:
            sent = (service.users().drafts().send(userId="me", body={"id": draft_id, "message": request})
                    if draft_id else service.users().messages().send(userId="me", body=request)).execute()
            entry.update(status="accepted_unverified", message_id=sent["id"])
            atomic_json(ledger_path, ledger)
            return {"id": verify(sent["id"]), "emails_sent": 1, "status": "sent"}
        except Exception as exc:
            entry["last_error_type"] = type(exc).__name__
            atomic_json(ledger_path, ledger)
            raise
