"""Failure injection only: no real mail, payment, credentials or network calls."""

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
import io
import json
import ssl
import unittest
from contextlib import ExitStack, redirect_stderr
from types import SimpleNamespace
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from google.auth.exceptions import RefreshError
from googleapiclient.errors import HttpError
import httplib2

from test_support_hardening import support, shopify, parcelpanel
import support_api_retry as recovery


def http_error(status, headers=None, reasons=None):
    response = httplib2.Response({'status': str(status), **(headers or {})})
    content = json.dumps({'error': {'errors': [{'reason': r} for r in reasons or []]}}).encode()
    return HttpError(response, content)


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.clock = 0
        self.waits = []
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(patch.object(recovery.time, 'monotonic', side_effect=lambda: self.clock))
        self.stack.enter_context(patch.object(recovery.time, 'sleep', side_effect=self.sleep))
        self.stack.enter_context(patch.object(recovery.random, 'uniform', return_value=1))
        self.stack.enter_context(redirect_stderr(io.StringIO()))

    def sleep(self, seconds):
        self.waits.append(seconds)
        self.clock += seconds

    def test_transient_recovery_honours_rate_limit_and_records_fallback_once(self):
        operation = Mock(side_effect=[http_error(429, {'retry-after': '3'}), TimeoutError(), {'ok': True}])
        fallback = Mock(return_value=True)
        self.assertEqual(recovery.retry_read(operation, provider='test', fallback=fallback), {'ok': True})
        self.assertEqual(self.waits, [3, 2])
        fallback.assert_called_once()
        self.assertTrue(all(0 < call.args[0] <= 10 for call in operation.call_args_list))

    def test_long_server_wait_is_deferred_not_truncated(self):
        operation = Mock(side_effect=http_error(429, {'retry-after': '120'}))
        with self.assertRaises(recovery.ReadRecoveryError) as caught:
            recovery.retry_read(operation, provider='test')
        self.assertEqual(caught.exception.retry_after, 120)
        self.assertEqual(operation.call_count, 1)
        self.assertEqual(self.waits, [])

    def test_attempts_and_elapsed_budget_are_bounded(self):
        operation = Mock(side_effect=TimeoutError())
        with self.assertRaises(recovery.ReadRecoveryError):
            recovery.retry_read(operation, provider='test')
        self.assertEqual(operation.call_count, 4)
        self.assertEqual(self.waits, [1, 2, 4])
        self.waits.clear()
        operation.reset_mock()
        with self.assertRaises(recovery.ReadRecoveryError):
            recovery.retry_read(operation, provider='test', budget=2)
        self.assertEqual(operation.call_count, 2)
        self.assertEqual(self.waits, [1])

    def test_permission_invalid_credentials_tls_and_proxy_denials_do_not_retry(self):
        for error in [http_error(403), http_error(403, reasons=['dailyLimitExceeded']),
                      RefreshError('invalid_grant', retryable=False),
                      ssl.SSLCertVerificationError('bad certificate'),
                      URLError(ssl.SSLCertVerificationError('bad certificate')),
                      URLError('Tunnel connection failed: 403 Forbidden'),
                      URLError('Tunnel connection failed: 407 Proxy Authentication Required'),
                      ValueError('Invalid response')]:
            with self.subTest(error=type(error).__name__):
                operation = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    recovery.retry_read(operation, provider='test')
                self.assertEqual(operation.call_count, 1)
        self.assertEqual(self.waits, [])

    def test_gmail_quota_403_is_retryable_but_generic_403_is_not(self):
        operation = Mock(side_effect=[http_error(403, reasons=['userRateLimitExceeded']), 'ok'])
        self.assertEqual(recovery.retry_read(operation, provider='gmail'), 'ok')
        self.assertEqual(operation.call_count, 2)

    def test_auth_fallback_once_not_repeated_refresh_loop(self):
        operation = Mock(side_effect=recovery.TransientReadError('auth_expired'))
        fallback = Mock(return_value=True)
        with self.assertRaises(recovery.ReadRecoveryError):
            recovery.retry_read(operation, provider='test', fallback=fallback)
        fallback.assert_called_once()
        self.assertEqual(operation.call_count, 2)
        self.assertEqual(self.waits, [])

    def test_gmail_transient_auth_rebuilds_connection_and_never_enables_sdk_retries(self):
        old, fresh = SimpleNamespace(http=SimpleNamespace(timeout=30)), SimpleNamespace(http=SimpleNamespace(timeout=30))
        owner = SimpleNamespace(http=old, http_factory=Mock(return_value=fresh))
        request = Mock(method='GET')
        request.execute.side_effect = [RefreshError('transient', retryable=True), TimeoutError(), {'messages': []}]
        result = recovery.GmailReadRequest(request, owner).execute(num_retries=99)
        self.assertEqual(result, {'messages': []})
        owner.http_factory.assert_called_once()
        self.assertIs(request.execute.call_args.kwargs['http'], fresh)
        self.assertTrue(all(c.kwargs['num_retries'] == 0 for c in request.execute.call_args_list))

    def test_gmail_write_response_is_never_retried_even_when_caller_requests_it(self):
        owner = SimpleNamespace(http=SimpleNamespace(http=SimpleNamespace(timeout=10)), http_factory=Mock())
        for method in ['POST', 'PUT', 'PATCH', 'DELETE']:
            with self.subTest(method=method):
                request = Mock(method=method)
                request.execute.side_effect = http_error(503)
                with self.assertRaises(HttpError):
                    recovery.GmailReadRequest(request, owner).execute(num_retries=99)
                request.execute.assert_called_once()
                self.assertEqual(request.execute.call_args.kwargs['num_retries'], 0)
                self.assertEqual(owner.http.http.timeout, 30)
        owner.http_factory.assert_not_called()

    def test_oauth_transient_is_passed_to_outer_budget_without_inner_token_retries(self):
        response = httplib2.Response({'status': '502', 'retry-after': '5'})
        with patch.object(httplib2.Http, 'request', return_value=(response, b'not logged')) as request:
            with self.assertRaises(RefreshError) as caught:
                recovery.GmailHttp().request('https://oauth2.googleapis.com/token', 'POST')
        self.assertTrue(caught.exception.retryable)
        self.assertEqual(recovery.classify_error(caught.exception)[2], 5)
        request.assert_called_once()

    def test_actual_gmail_factory_wraps_raw_guard_reads_and_preserves_security(self):
        class Transport:
            def __init__(self):
                self.http = SimpleNamespace(timeout=10)
                self.calls = 0
            def request(self, uri, *args, **kwargs):
                self.calls += 1
                status = 503 if self.calls == 1 else 200
                return httplib2.Response({'status': str(status)}), json.dumps({'labels': []}).encode()
        transport = Transport()
        with patch.object(support.service_account.Credentials, 'from_service_account_file') as credentials, \
             patch.object(support, 'AuthorizedHttp', return_value=transport), \
             patch.dict(support.os.environ, {}, clear=False):
            service = support.gmail_service()
            self.assertIsInstance(service, support.support_protection.ProtectedGmail)
            self.assertEqual(support.support_protection.sos_label_ids(service), set())
            self.assertEqual(transport.calls, 2)
            with self.assertRaises(support.support_protection.AttachmentDownloadBlocked):
                service.users().messages().attachments()

    def test_shopify_read_throttle_waits_for_query_cost_then_recovers(self):
        responses = [
            {'errors': [{'extensions': {'code': 'THROTTLED'}}], 'extensions': {
                'cost': {'requestedQueryCost': 30, 'throttleStatus': {'currentlyAvailable': 0, 'restoreRate': 10}}}},
            {'data': {'order': {'id': 'verified'}}},
        ]
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        with patch.object(shopify.Path, 'read_text', return_value=json.dumps({'store': 'test.myshopify.com', 'token': 'fake'})), \
             patch.object(shopify, 'urlopen', return_value=response) as request, \
             patch.object(shopify.json, 'load', side_effect=responses):
            self.assertEqual(shopify.graphql('query{order{id}}', {}), {'order': {'id': 'verified'}})
        self.assertEqual(request.call_count, 2)
        self.assertEqual(self.waits, [3])

    def test_shopify_refreshes_expired_auth_once_and_mutations_never_retry(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        expired = HTTPError('https://test.invalid', 401, '', {}, io.BytesIO())
        with patch.object(shopify.Path, 'read_text', return_value=json.dumps({'store': 'test.myshopify.com', 'token': 'fake'})), \
             patch.object(shopify, 'urlopen', side_effect=[expired, response]) as request, \
             patch.object(shopify.json, 'load', return_value={'data': {'ok': True}}), \
             patch.object(shopify.subprocess, 'run', return_value=SimpleNamespace(returncode=0)) as refresh:
            self.assertEqual(shopify.graphql('query{shop{id}}', {}), {'ok': True})
            refresh.assert_called_once()
            self.assertEqual(request.call_count, 2)
        self.waits.clear()
        with patch.object(shopify.Path, 'read_text', return_value=json.dumps({'store': 'test.myshopify.com', 'token': 'fake'})), \
             patch.object(shopify, 'urlopen', side_effect=HTTPError('https://test.invalid', 502, '', {}, io.BytesIO())) as request, \
             patch.object(shopify.subprocess, 'run') as refresh:
            with self.assertRaises(RuntimeError):
                shopify.graphql('mutation{refundCreate{id}}', {}, mutation=True)
            request.assert_called_once()
            refresh.assert_not_called()
            self.assertEqual(self.waits, [])

    def test_tracking_exhaustion_supplies_read_only_fallback_not_fake_success(self):
        with patch.object(parcelpanel, 'load_api_key', return_value='fake'), \
             patch.object(parcelpanel, 'urlopen', side_effect=TimeoutError()) as request:
            with self.assertRaises(parcelpanel.ParcelPanelError) as caught:
                parcelpanel.fetch_tracking(order_number='ORD1', order_id=None)
        self.assertEqual(request.call_count, 4)
        self.assertEqual(caught.exception.recovery['action'], 'render_shopify_saved_tracking_url')
        self.assertFalse(caught.exception.recovery['api_coverage_complete'])


if __name__ == '__main__':
    unittest.main()
