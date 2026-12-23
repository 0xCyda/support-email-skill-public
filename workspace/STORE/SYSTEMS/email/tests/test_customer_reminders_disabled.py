"""Removed live reminders stay off; all mail/API operations here are synthetic."""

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
import copy
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import FakeGmail, health, mail, module, runtime, support

reminders = module('disabled_reminders_test', 'support_customer_reminders.py')
cases = support.support_cases


class RemovedCustomerRemindersTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.policy = self.root / 'support-customer-reminders.json'
        for obj, field, value in (
                (runtime, 'MAIL_LEDGER', self.root / 'sends.json'),
                (reminders, 'STATE', self.policy),
                (cases, 'STATE', self.root / 'cases.json'),
                (health, 'STATE', self.root / 'health.json'),
                (health, 'DIAGNOSTICS', self.root / 'diagnostics')):
            patched = patch.object(obj, field, value)
            patched.start()
            self.addCleanup(patched.stop)
        self.journal = {'enabled': False, 'disabled_reason': 'Owner removed reminders',
                        'actions': {'old-plan': {'status': 'planned', 'sent_message_id': 'old-send'}}}
        runtime.atomic_json(self.policy, self.journal)
        self.gmail = MagicMock()

    def waiting(self, **changes):
        return dict(thread_id='thread', message_id='parent', disposition='waiting_customer',
                    customer_context_fingerprint='current', blocking_reason='missing_size',
                    clarification_message_id='question',
                    next_action='Complete exchange after size confirmation; send final reminder when due.',
                    due_at=(datetime.now(timezone.utc)-timedelta(days=7)).isoformat(),
                    **changes)

    def healthy_run(self, **changes):
        return {'id': 'run', 'status': 'completed', 'started_at': runtime.now_iso(),
                'coverage_complete': True, 'spam_coverage_complete': True,
                'open_cases': {}, 'reviews': {},
                'phases': {p: {'exit_code': 0, 'status': 'ok'} for p in health.LEGACY_REQUIRED},
                **changes}

    def test_planning_and_old_plan_execution_stop_before_api_or_journal_changes(self):
        before = self.policy.read_bytes()
        with self.assertRaisesRegex(RuntimeError, 'removed by Owner'):
            reminders.plan(self.gmail, {'thread_id': 'thread'})
        with self.assertRaisesRegex(RuntimeError, 'removed by Owner'):
            reminders.execute(self.gmail, 'old-plan')
        self.assertEqual(self.gmail.mock_calls, [])
        self.assertEqual(self.policy.read_bytes(), before)
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_all_legacy_commands_report_disabled_without_authentication_or_payload(self):
        before = self.policy.read_bytes()
        for command in ('pending', 'plan-env', 'execute-env'):
            with self.subTest(command=command), \
                 patch.object(sys, 'argv', ['support_customer_reminders.py', command]), \
                 patch.object(reminders.support, 'gmail_service') as factory, \
                 patch.dict(reminders.os.environ, {}, clear=True), redirect_stdout(io.StringIO()) as out:
                reminders.main()
                result = json.loads(out.getvalue())
                self.assertEqual(result['status'], 'disabled')
                self.assertEqual(result['emails_sent'], 0)
                self.assertEqual(result['actions'], [])
                factory.assert_not_called()
        self.assertEqual(self.policy.read_bytes(), before)

    def test_shared_sender_blocks_stale_callers_without_api_or_send_intent(self):
        for key in (['support-customer-reminder', 'thread', 'question', 1],
                    ('support-customer-reminder', 'thread', 'question', 2)):
            with self.subTest(key=key), self.assertRaisesRegex(RuntimeError, 'removed by Owner'):
                runtime.send_verified(self.gmail, mail(), key, 'thread')
        self.assertEqual(self.gmail.mock_calls, [])
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_disable_between_preflight_and_send_stops_request(self):
        runtime.atomic_json(self.policy, {**self.journal, 'enabled': True})
        with self.assertRaisesRegex(RuntimeError, 'removed by Owner'):
            runtime.send_verified(self.gmail, mail(), ['support-customer-reminder', 'thread'],
                'thread', before_send=lambda: runtime.atomic_json(self.policy, self.journal))
        self.assertEqual(self.gmail.mock_calls, [])
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_unknown_outcome_can_be_reconciled_but_not_sent_again(self):
        runtime.atomic_json(self.policy, {**self.journal, 'enabled': True})
        gmail = FakeGmail()
        gmail.lose_response = True
        key = ['support-customer-reminder', 'thread', 'question', 1]
        with self.assertRaises(TimeoutError):
            runtime.send_verified(gmail, mail(), key, 'thread')
        runtime.atomic_json(self.policy, self.journal)
        gmail.lose_response = False
        result = runtime.send_verified(gmail, mail(), key, 'thread', reconcile_only=True)
        self.assertEqual(result['emails_sent'], 0)
        self.assertEqual(gmail.sends, 1)

    def test_reconciliation_without_old_send_cannot_create_an_email(self):
        with self.assertRaisesRegex(RuntimeError, 'cannot create a new email'):
            runtime.send_verified(self.gmail, mail(), ['support-customer-reminder', 'thread'],
                                  'thread', reconcile_only=True)
        self.assertEqual(self.gmail.mock_calls, [])
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_normal_reply_sending_is_unchanged(self):
        gmail = FakeGmail()
        result = runtime.send_verified(gmail, mail(), ['support-reply', 'thread'], 'thread')
        self.assertEqual(result['emails_sent'], 1)
        self.assertEqual(gmail.sends, 1)

    def test_waiting_case_is_retained_without_reminder_attention(self):
        entry = self.waiting(reminders_exhausted=True, reminder_count=2,
                             reminder_message_ids=['reminder-1', 'reminder-2'])
        before = copy.deepcopy(entry)
        result = cases.view(entry, 'current')
        self.assertEqual(result['disposition'], 'waiting_customer')
        self.assertFalse(result['overdue'])
        self.assertFalse(result['needs_attention'])
        self.assertIn('Do not send automatic follow-up', result['next_action'])
        self.assertEqual(entry, before)

    def test_new_waiting_state_does_not_schedule_a_reminder(self):
        cases.record(self.waiting())
        saved = cases.read()['cases'][runtime.action_id('thread')]
        self.assertIsNone(saved['due_at'])
        self.assertEqual(saved['clarification_message_id'], 'question')
        self.assertEqual(saved['disposition'], 'waiting_customer')

    def test_new_correspondence_still_requires_recheck(self):
        result = cases.view(self.waiting(), 'new-customer-answer')
        self.assertEqual(result['disposition'], 'recheck')
        self.assertEqual(result['reason'], 'case_changed')

    def test_warehouse_deadlines_and_owner_holds_are_unchanged(self):
        entry = self.waiting()
        for disposition in ('waiting_warehouse', 'exception', 'blocked_dependency'):
            with self.subTest(disposition=disposition):
                result = cases.view({**entry, 'disposition': disposition}, 'current')
                self.assertTrue(result['overdue'])
                self.assertTrue(result['needs_attention'])

    def test_stale_overdue_report_is_suppressed_without_hiding_real_work(self):
        run = self.healthy_run(reviews={'old': 'customer_reply_overdue', 'real': 'needs_human_review'})
        health.save({'runs': [run]})
        result = health.report('run')
        self.assertNotIn('customer_reply_overdue', result['reportable_escalations'])
        self.assertNotIn('customer replies are overdue', result['notify'])
        self.assertIn('support cases require review', result['notify'])
        self.assertEqual(health.read()['runs'][0]['reviews'], run['reviews'])

    def test_stale_overdue_scan_stays_waiting_but_changed_case_stays_actionable(self):
        for disposition in ('waiting_customer', 'recheck'):
            with self.subTest(disposition=disposition):
                run = self.healthy_run(status='running')
                health.save({'runs': [run]})
                item = {'thread_id': 'thread', 'disposition': disposition, 'overdue': True,
                        'needs_attention': True, 'awaiting_verified_clarification': True}
                scan = {'status': 'ok', 'coverage_complete': True, 'inbox_thread_ids': ['thread'],
                        'pending_cases': [item]}
                response = subprocess.CompletedProcess(['fake'], 0, json.dumps(scan), '')
                with patch.object(health.subprocess, 'run', return_value=response), \
                     redirect_stdout(io.StringIO()):
                    health.phase('run', 'inbox', ['fake'])
                saved = health.read()['runs'][0]
                key = runtime.action_id('thread')
                if disposition == 'waiting_customer':
                    self.assertEqual(saved['reviews'][key], 'waiting_customer')
                    self.assertNotIn(key, saved['open_cases'])
                else:
                    self.assertEqual(saved['open_cases'][key], 'case_changed')

    def test_malformed_policy_fails_without_any_send(self):
        self.policy.write_text('{invalid')
        with self.assertRaises(json.JSONDecodeError):
            runtime.send_verified(self.gmail, mail(), ['support-customer-reminder', 'thread'], 'thread')
        self.assertEqual(self.gmail.mock_calls, [])


if __name__ == '__main__':
    unittest.main()
