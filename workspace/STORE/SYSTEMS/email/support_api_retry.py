"""Bounded support READ recovery. Never retries a mutation or changes egress/TLS."""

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
import errno
import json
import random
import socket
import ssl
import sys
import time
import httplib2
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.client import RemoteDisconnected, IncompleteRead
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit

TRANSIENT_HTTP = {408, 429, 500, 502, 503, 504}
READ_TIMEOUT = 10
READ_BUDGET = 45
MAX_ATTEMPTS = 4


class TransientReadError(RuntimeError):
    def __init__(self, code, retry_after=None):
        super().__init__(code)
        self.code, self.retry_after = code, retry_after


class ReadRecoveryError(RuntimeError):
    def __init__(self, provider, code, attempts, fallback_used=False, retry_after=None):
        self.code, self.attempts = code, attempts
        self.fallback_used, self.retry_after = fallback_used, retry_after
        super().__init__(f'{provider} read recovery exhausted ({code}; {attempts} attempts); retain pending work')


class GmailHttp(httplib2.Http):
    def request(self, uri, *args, **kwargs):
        response, body = super().request(uri, *args, **kwargs)
        # Let the outer READ budget own transient token retries, instead of
        # multiplying google-auth's internal token loop by API retries.
        if (urlsplit(uri).hostname in {'oauth2.googleapis.com', 'accounts.google.com'}
                and int(response.status) in TRANSIENT_HTTP):
            from google.auth.exceptions import RefreshError
            error = RefreshError('Transient delegated-auth response', retryable=True)
            error.retry_after = retry_after_seconds(response.get('retry-after'))
            raise error
        return response, body


def retry_after_seconds(value):
    """Seconds or HTTP-date. Never shorten a provider's minimum wait."""
    if value is None:
        return None
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        try:
            date = parsedate_to_datetime(str(value))
            if date.tzinfo is None:
                date = date.replace(tzinfo=timezone.utc)
            seconds = (date - datetime.now(timezone.utc)).total_seconds()
        except (ValueError, TypeError, OverflowError):
            return None
    return max(0, seconds) if seconds < float('inf') else None


def classify_error(exc):
    """Return only codes/timing, never token bodies, customer data or URLs."""
    if isinstance(exc, TransientReadError):
        return True, exc.code, exc.retry_after
    from google.auth.exceptions import RefreshError, TransportError
    from googleapiclient.errors import HttpError
    import httplib2
    if isinstance(exc, RefreshError):
        return bool(exc.retryable), 'oauth_transient' if exc.retryable else 'oauth_rejected', getattr(exc, 'retry_after', None)
    if isinstance(exc, (HttpError, HTTPError)):
        response = exc.resp if isinstance(exc, HttpError) else exc.headers
        status = int(exc.resp.status) if isinstance(exc, HttpError) else exc.code
        retryable = status in TRANSIENT_HTTP
        if status == 403 and isinstance(exc, HttpError):
            try:
                reasons = {e.get('reason') for e in json.loads(exc.content).get('error', {}).get('errors', [])}
                retryable = bool(reasons) and reasons <= {'rateLimitExceeded', 'userRateLimitExceeded', 'backendError'}
            except (ValueError, AttributeError, TypeError):
                pass
        wait = retry_after_seconds(response.get('retry-after') or response.get('Retry-After')) if response else None
        return retryable, f'http_{status}', wait
    if isinstance(exc, ssl.SSLError):
        return False, 'tls_error', None
    if isinstance(exc, URLError):
        if isinstance(exc.reason, ssl.SSLError):
            return False, 'tls_error', None
        # A denied protected proxy is not an API outage. No direct-network fallback.
        if any(marker in str(exc.reason).lower() for marker in ('403', '407', 'certificate verify', 'not allowed')):
            return False, 'egress_denied', None
        return True, 'connection_error', None
    if isinstance(exc, TransportError):
        # google-auth may wrap TLS/HTTP exceptions; inspect the actual cause.
        cause = exc.__cause__ or (exc.args[0] if exc.args and isinstance(exc.args[0], Exception) else None)
        if cause:
            retryable, code, wait = classify_error(cause)
            return retryable, code, wait
        return True, 'auth_transport', None
    if isinstance(exc, (TimeoutError, ConnectionError, socket.gaierror, RemoteDisconnected, IncompleteRead,
                        httplib2.ServerNotFoundError)):
        return True, 'connection_error', None
    if isinstance(exc, OSError) and exc.errno in {errno.ETIMEDOUT, errno.ECONNRESET, errno.ECONNREFUSED,
                                               errno.ECONNABORTED, errno.EPIPE, errno.ENETUNREACH}:
        return True, 'connection_error', None
    return False, type(exc).__name__, None


def retry_read(operation, *, provider, fallback=None, max_attempts=MAX_ATTEMPTS, budget=READ_BUDGET):
    """One retry owner, jittered backoff, server waits and an optional same-authority fallback.

    operation receives its remaining per-attempt timeout. No new attempt starts
    after the budget. Callers must not add another retry loop around this helper.
    """
    deadline = time.monotonic() + budget
    fallback_used = False
    code, wait, attempts = 'budget_exhausted', None, 0
    for _ in range(max_attempts):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        try:
            result = operation(min(READ_TIMEOUT, remaining))
        except Exception as exc:
            retryable, code, wait = classify_error(exc)
            if not retryable:
                raise
            if code == 'auth_expired' and fallback_used:
                break
            if attempts == max_attempts:
                break
            if code == 'auth_expired':
                remaining = deadline - time.monotonic()
                if not fallback or remaining <= 0:
                    break
                fallback_used = bool(fallback(code, remaining))
                if not fallback_used:
                    break
                continue  # Refresh stale auth now, not after an outage backoff.
            delay = max((2 ** (attempts - 1)) * random.uniform(1, 1.25), wait or 0)
            if delay >= deadline - time.monotonic():
                break  # Defer, rather than hammering sooner than Retry-After.
            time.sleep(delay)
            if fallback and not fallback_used and attempts >= 2:
                fallback_used = bool(fallback(code, max(0, deadline - time.monotonic())))
        else:
            if attempts > 1:
                print(json.dumps({'api_recovery': provider, 'status': 'recovered', 'attempts': attempts,
                                  'fallback_used': fallback_used}), file=sys.stderr)
            return result
    print(json.dumps({'api_recovery': provider, 'status': 'exhausted', 'code': code,
                      'attempts': attempts, 'fallback_used': fallback_used}), file=sys.stderr)
    raise ReadRecoveryError(provider, code, attempts, fallback_used, wait) from None


class GmailReadRequest:
    def __init__(self, request, owner):
        self.request, self.owner = request, owner

    def __getattr__(self, name):
        return getattr(self.request, name)

    def execute(self, http=None, num_retries=0):
        # No nested googleapiclient retries, including on writes.
        if self.request.method != 'GET':
            if http is None:
                self.owner.http.http.timeout = 30
            return self.request.execute(http=http or self.owner.http, num_retries=0)
        def operation(timeout):
            transport = http or self.owner.http
            transport.http.timeout = timeout
            try:
                return self.request.execute(http=transport, num_retries=0)
            except Exception as exc:
                from googleapiclient.errors import HttpError
                if isinstance(exc, HttpError) and exc.resp.status == 401:
                    raise TransientReadError('auth_expired') from None
                raise
        def fallback(code, remaining):
            if http is not None or remaining <= 0:
                return False  # An explicit caller transport must not be silently replaced.
            self.owner.http = self.owner.http_factory()
            return True
        return retry_read(operation, provider='gmail', fallback=fallback)


class GmailReadResource:
    def __init__(self, resource, http_factory, owner=None):
        self.resource = resource
        self.owner = owner or self
        if owner is None:
            self.http_factory = http_factory
            self.http = resource._http

    def __getattr__(self, name):
        attr = getattr(self.resource, name)
        if not callable(attr):
            return attr
        def invoke(*args, **kwargs):
            result = attr(*args, **kwargs)
            from googleapiclient.http import HttpRequest
            from googleapiclient.discovery import Resource
            if isinstance(result, HttpRequest):
                return GmailReadRequest(result, self.owner)
            if isinstance(result, Resource):
                return GmailReadResource(result, None, self.owner)
            return result
        return invoke
