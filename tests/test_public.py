import copy
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import public_support
from support_public import gmail, scan, shopify


class Request:
    def __init__(self, callback): self.callback = callback
    def execute(self, **kwargs): return self.callback()


class GmailFake:
    def __init__(self):
        self.pages = {'in:inbox': [{'threads': [{'id': 'a'}], 'nextPageToken': 'two'},
                                   {'threads': [{'id': 'b'}]}],
                      'in:spam': [{'threads': [{'id': 'b'}, {'id': 'c'}]}]}
        self.fetched, self.calls = [], []
        self.history = ['1', '1']
        self.failure = None
    def users(self): return self
    def threads(self): return self
    def getProfile(self, **kwargs):
        return Request(lambda: {'historyId': self.history.pop(0) if len(self.history) > 1 else self.history[0]})
    def list(self, **kwargs):
        self.calls.append(kwargs)
        def result():
            if self.failure == 'page' and kwargs.get('pageToken'): raise TimeoutError()
            return copy.deepcopy(self.pages[kwargs['q']][1 if kwargs.get('pageToken') else 0])
        return Request(result)
    def get(self, **kwargs):
        self.fetched.append(kwargs['id'])
        def result():
            if self.failure == kwargs['id']: raise TimeoutError()
            return {'id': kwargs['id'], 'messages': [{'id': 'message', 'payload': {'headers': []}}]}
        return Request(result)


class PublicTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = json.loads((public_support.REPO / 'config/support.example.json').read_text())
        self.gmail = GmailFake()

    def acquire(self): return scan.acquire(self.gmail, self.config, self.root)

    def decisions(self):
        snapshot = json.loads((self.root / 'scan.json').read_text())
        return {'run_id': snapshot['run_id'], 'snapshot_sha256': snapshot['snapshot_sha256'],
                'threads': {tid: {'disposition': 'owner_review', 'evidence': 'Synthetic review reason'} for tid in snapshot['threads']}}

    def test_schedule_exact_hours_and_disabled_by_default(self):
        self.assertEqual(scan.HOURS, [0, 3, 6, 9, 12, 15, 18, 21])
        self.assertEqual(self.config['schedule']['cron'], scan.CRON)
        self.assertFalse(self.config['schedule']['enabled'])
        self.assertTrue(self.config['schedule']['full_scan_required'])

    def test_all_pages_all_threads_deduplicated_and_read_mail_included(self):
        result = self.acquire()
        self.assertEqual(result['candidate_threads'], 3)
        self.assertEqual(self.gmail.fetched, ['a', 'b', 'c'])
        self.assertEqual(len(self.gmail.calls), 3)
        self.assertTrue(all(c['includeSpamTrash'] for c in self.gmail.calls))
        self.assertTrue(all('is:unread' not in c['q'] for c in self.gmail.calls))
        self.assertEqual(result['status'], 'acquisition_complete_review_required')

    def test_page_error_fails_without_publishing_partial_snapshot(self):
        self.gmail.failure = 'page'
        with self.assertRaises(TimeoutError): self.acquire()
        self.assertFalse((self.root / 'scan.json').exists())
        self.assertEqual(json.loads((self.root / 'status.json').read_text())['status'], 'failed')

    def test_thread_error_fails_without_publishing_partial_snapshot(self):
        self.gmail.failure = 'b'
        with self.assertRaises(TimeoutError): self.acquire()
        self.assertFalse((self.root / 'scan.json').exists())

    def test_nonadvancing_pagination_fails(self):
        self.gmail.pages['in:inbox'][1]['nextPageToken'] = 'two'
        with self.assertRaisesRegex(RuntimeError, 'pagination'): self.acquire()

    def test_unreadable_thread_fails(self):
        with patch('support_public.gmail.fetch_thread', side_effect=RuntimeError('Unreadable thread')):
            with self.assertRaises(RuntimeError): self.acquire()

    def test_unidentifiable_page_fails(self):
        self.gmail.pages['in:spam'] = [{'threads': [{}]}]
        with self.assertRaises(RuntimeError): self.acquire()

    def test_mailbox_change_restarts_whole_scan(self):
        self.gmail.history = ['1', '2', '2', '2']
        self.acquire()
        self.assertEqual(self.gmail.fetched, ['a', 'b', 'c', 'a', 'b', 'c'])

    def test_continuously_changing_mailbox_fails(self):
        self.gmail.history = ['1', '2', '3', '4', '5', '6']
        with self.assertRaisesRegex(RuntimeError, 'changed'): self.acquire()
        self.assertFalse((self.root / 'scan.json').exists())

    def test_scope_cannot_replace_full_inbox_with_unread_filter(self):
        self.config['gmail']['scan_queries'] = ['in:inbox is:unread', 'in:spam']
        with self.assertRaises(ValueError): self.acquire()

    def test_scope_cannot_replace_spam_with_recent_filter(self):
        self.config['gmail']['scan_queries'] = ['in:inbox', 'in:spam newer_than:7d']
        with self.assertRaises(ValueError): self.acquire()

    def test_partial_flag_cannot_be_disabled(self):
        self.config['schedule']['full_scan_required'] = False
        with self.assertRaises(ValueError): self.acquire()

    def test_finalization_requires_every_candidate(self):
        self.acquire()
        decisions = self.decisions()
        del decisions['threads']['b']
        with self.assertRaisesRegex(RuntimeError, 'Every candidate'): scan.finalize(self.root, decisions)

    def test_extra_candidate_rejected(self):
        self.acquire()
        decisions = self.decisions()
        decisions['threads']['unknown'] = {'disposition': 'not_support', 'evidence': 'x'}
        with self.assertRaises(RuntimeError): scan.finalize(self.root, decisions)

    def test_stale_decisions_rejected(self):
        self.acquire()
        decisions = self.decisions()
        decisions['run_id'] = 'stale'
        with self.assertRaisesRegex(RuntimeError, 'exact scan'): scan.finalize(self.root, decisions)

    def test_skip_is_not_a_disposition(self):
        self.acquire()
        decisions = self.decisions()
        decisions['threads']['a']['disposition'] = 'skipped'
        with self.assertRaises(ValueError): scan.finalize(self.root, decisions)

    def test_empty_evidence_rejected(self):
        self.acquire()
        decisions = self.decisions()
        decisions['threads']['a']['evidence'] = ' '
        with self.assertRaises(ValueError): scan.finalize(self.root, decisions)

    def test_all_reviewed_can_finalize_without_claiming_issues_resolved(self):
        self.acquire()
        result = scan.finalize(self.root, self.decisions())
        self.assertEqual(result['status'], 'review_complete')
        self.assertEqual(result['reviewed_threads'], 3)

    def test_failed_run_cannot_finalize_old_snapshot(self):
        self.acquire()
        decisions = self.decisions()
        self.gmail.failure = 'page'
        with self.assertRaises(TimeoutError): self.acquire()
        with self.assertRaisesRegex(RuntimeError, 'current'): scan.finalize(self.root, decisions)

    def test_failed_preflight_invalidates_previous_snapshot(self):
        self.acquire()
        decisions = self.decisions()
        def fail(): raise RuntimeError('Shopify read unavailable')
        with self.assertRaises(RuntimeError): scan.acquire(self.gmail, self.config, self.root, preflight=fail)
        self.assertEqual(json.loads((self.root / 'status.json').read_text())['status'], 'failed')
        with self.assertRaises(RuntimeError): scan.finalize(self.root, decisions)

    def test_invalid_scope_invalidates_previous_snapshot(self):
        self.acquire()
        decisions = self.decisions()
        self.config['gmail']['scan_queries'] = ['is:unread']
        with self.assertRaises(ValueError): self.acquire()
        with self.assertRaises(RuntimeError): scan.finalize(self.root, decisions)

    def test_overlapping_scan_does_not_overwrite_active_run(self):
        from support_public.state import lock
        (self.root / 'status.json').write_text(json.dumps({'run_id': 'active', 'status': 'running'}))
        with lock(self.root / 'scan.lock'):
            with self.assertRaisesRegex(RuntimeError, 'Another full scan'): self.acquire()
        self.assertEqual(json.loads((self.root / 'status.json').read_text())['run_id'], 'active')

    def test_modified_snapshot_rejected(self):
        self.acquire()
        decisions = self.decisions()
        snapshot = json.loads((self.root / 'scan.json').read_text())
        snapshot['threads']['a']['messages'][0]['payload']['body'] = 'modified'
        (self.root / 'scan.json').write_text(json.dumps(snapshot))
        with self.assertRaisesRegex(RuntimeError, 'changed'): scan.finalize(self.root, decisions)

    def test_enabled_warehouse_cannot_be_skipped(self):
        self.config['warehouse']['enabled'] = True
        self.acquire()
        with self.assertRaisesRegex(RuntimeError, 'warehouse'): scan.finalize(self.root, self.decisions())

    def test_connector_mode_needs_in_conversation_verification(self):
        self.config['shopify']['mode'] = 'claude_connector'
        self.acquire()
        with self.assertRaisesRegex(RuntimeError, 'shopify_claude'): scan.finalize(self.root, self.decisions())

    def test_verified_required_integrations_can_complete(self):
        self.config['warehouse']['enabled'] = True
        self.config['shopify']['mode'] = 'claude_connector'
        self.acquire()
        decisions = self.decisions()
        decisions['integrations'] = {key: {'status': 'verified', 'evidence': 'Synthetic full-scope verification'} for key in ['warehouse', 'shopify_claude']}
        self.assertEqual(scan.finalize(self.root, decisions)['status'], 'review_complete')

    def test_state_files_have_private_permissions(self):
        self.acquire()
        self.assertEqual((self.root / 'scan.json').stat().st_mode & 0o777, 0o600)

    def test_default_legacy_actions_disabled(self):
        with patch.dict(os.environ, {'SUPPORT_CONFIG': str(self.root / 'missing.json')}):
            with self.assertRaises(RuntimeError): public_support.require_legacy_profile()

    def test_gmail_service_rejects_wrong_mailbox(self):
        client = unittest.mock.Mock()
        client.users.return_value.getProfile.return_value.execute.return_value = {'emailAddress': 'wrong@example.invalid'}
        with patch('public_support.settings', return_value=self.config), patch('support_public.gmail.settings', return_value=self.config), patch('support_public.gmail.gmail_credentials'), patch('googleapiclient.discovery.build', return_value=client):
            with self.assertRaisesRegex(RuntimeError, 'Wrong Gmail'): gmail.service()

    def test_shopify_mutation_refused_before_auth(self):
        with self.assertRaises(ValueError): shopify.graphql('mutation X { shop { id } }', config=self.config)

    def test_shopify_connector_not_a_python_credential(self):
        self.config['shopify']['mode'] = 'claude_connector'
        with self.assertRaisesRegex(RuntimeError, 'Claude'): shopify.graphql('query X { shop { id } }', config=self.config)

    def test_shopify_host_validation(self):
        self.config['shopify']['shop'] = 'evil.invalid/path'
        with self.assertRaises(ValueError): shopify.shop_host(self.config)

    def test_shopify_exact_store_and_scopes_required(self):
        self.config['shopify']['shop'] = 'fixture-shop.myshopify.com'
        data = {'shop': {'myshopifyDomain': 'different.myshopify.com'}, 'currentAppInstallation': {'accessScopes': []}}
        with patch('support_public.shopify.settings', return_value=self.config), patch('support_public.shopify.graphql', return_value=data):
            with self.assertRaisesRegex(RuntimeError, 'different store'): shopify.doctor()

    def test_shopify_missing_scopes_rejected(self):
        self.config['shopify']['shop'] = 'fixture-shop.myshopify.com'
        data = {'shop': {'myshopifyDomain': self.config['shopify']['shop']}, 'currentAppInstallation': {'accessScopes': []}}
        with patch('support_public.shopify.settings', return_value=self.config), patch('support_public.shopify.graphql', return_value=data):
            with self.assertRaisesRegex(RuntimeError, 'missing configured'): shopify.doctor()


if __name__ == '__main__': unittest.main()
