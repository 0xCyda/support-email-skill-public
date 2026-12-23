"""No-send customer reminder regressions. Gmail and all external reads are fake."""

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
import copy
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import FakeGmail, Request, customer_message, module, runtime

workflow = module('customer_reminders_test', 'support_customer_reminders.py')
support = workflow.support


class ReminderGmail(FakeGmail):
    def __init__(self, history):
        super().__init__()
        self.history = history

    def send(self, userId, body):
        request = super().send(userId, body)
        def perform():
            try:
                request.execute()
            finally:
                if 'abc' in self.sent:
                    item = self.sent.pop('abc')
                    mid = f'reminder-{self.sends}'
                    item.update(id=mid, internalDate=str(int(datetime.now(timezone.utc).timestamp()*1000)))
                    mime = BytesParser(policy=policy.default).parsebytes(base64.urlsafe_b64decode(item['raw']))
                    item['payload'].update(mimeType='multipart/alternative', parts=[{
                        'mimeType': p.get_content_type(),
                        'body': {'data': base64.urlsafe_b64encode(p.get_payload(decode=True)).decode()}}
                        for p in mime.walk() if not p.is_multipart()])
                    self.sent[mid] = item
                    self.history.append(item)
            return {'id': mid}
        return Request(callback=perform)


class CustomerReminderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name)
        now = datetime.now(timezone.utc)
        before = int((now-timedelta(days=10)).timestamp()*1000)
        self.parent = customer_message('parent', before, 'buyer@example.invalid',
            'Please help me with ORD12345.')
        self.parent['labelIds'] = ['INBOX']
        self.parent['payload']['headers'].append({'name': 'Message-ID', 'value': '<parent@example.invalid>'})
        self.question = customer_message('question', before+1000, support.SUPPORT_EMAIL,
            'Can you confirm the replacement size for ORD12345?', to='buyer@example.invalid', sent=True)
        self.history = [self.parent, self.question]
        self.gmail = ReminderGmail(self.history)
        self.extra = []
        self.filing_error = False
        for target, name, value in [
            (workflow, 'STATE', path/'reminders.json'),
            (workflow.support_cases, 'STATE', path/'cases.json'),
            (runtime, 'MAIL_LEDGER', path/'sends.json'),
            (support, 'thread_messages', lambda *a: self.history),
            (support, 'customer_context', self.context),
            (support, 'followup_label_id', lambda *a, **k: 'followup'),
            (support.support_protection, 'assert_thread_actionable', MagicMock()),
            (support, 'file_followup_reply', self.file),
        ]:
            p = patch.object(target, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.case = dict(thread_id='thread', message_id='parent', disposition='waiting_customer',
            blocking_reason='missing_size', clarification_message_id='question',
            customer_context_fingerprint=self.context()['fingerprint'],
            next_action='Complete the exchange when the customer confirms size.',
            due_at=(now-timedelta(days=7)).isoformat())
        workflow.support_cases.record(self.case)
        self.payload = dict(thread_id='thread', message_id='parent', clarification_message_id='question',
            customer_context_fingerprint=self.context()['fingerprint'],
            same_question_still_unanswered_reviewed=True,
            body='Could you confirm the replacement size for order #ORD12345 so we can arrange your exchange?')

    def context(self, *args):
        return {'complete': True, 'fingerprint': runtime.action_id([m['id'] for m in self.history], self.extra),
                'threads': self.extra}

    def file(self, service, tid, parent, sent, disposition):
        if self.filing_error:
            raise RuntimeError('filing failed')
        for m in self.history:
            m['labelIds'] = list(set(m['labelIds'])-{'INBOX'} | {'followup'})
        return {'followup_retained': True}

    def current(self):
        return workflow.support_cases.read()['cases'][runtime.action_id('thread')]

    def plan(self):
        return workflow.plan(self.gmail, self.payload)

    def test_plan_is_no_send_and_frozen(self):
        p = self.plan()
        self.assertEqual(p['reminder_number'], 1)
        self.assertEqual(self.gmail.sends, 0)
        self.assertEqual(self.current()['clarification_message_id'], 'question')
        self.assertEqual(self.plan(), p)
        self.payload['body'] += ' Please reply when you can.'
        with self.assertRaisesRegex(RuntimeError, 'intent differs'):
            self.plan()

    def test_sends_once_verifies_and_retains_followup(self):
        p = self.plan()
        result = workflow.execute(self.gmail, p['plan_id'])
        self.assertEqual(result['status'], 'confirmed')
        self.assertEqual(result['emails_sent'], 1)
        current = self.current()
        self.assertEqual(current['reminder_count'], 1)
        self.assertEqual(current['original_clarification_message_id'], 'question')
        self.assertEqual(current['reminder_message_ids'], ['reminder-1'])
        self.assertGreater(datetime.fromisoformat(current['due_at']), datetime.now(timezone.utc))
        self.assertNotIn('INBOX', self.parent['labelIds'])
        self.assertIn('followup', self.parent['labelIds'])
        self.assertTrue(support.awaiting_clarification(current, self.parent, self.history, self.context()))
        again = workflow.execute(self.gmail, p['plan_id'])
        self.assertEqual(again['emails_sent'], 0)
        self.assertEqual(self.gmail.sends, 1)
        self.assertEqual(self.current()['due_at'], current['due_at'])

    def test_ordinary_reply_still_skips_second_send(self):
        p = {'thread_id':'thread','message_id':'parent','body':self.payload['body'],
             'send_authorized':True,'resolution_status':'verified','escalation_required':False}
        self.assertEqual(support.send_reply(self.gmail, p)['status'], 'duplicate_skipped')
        self.assertEqual(self.gmail.sends, 0)

    def test_answered_or_superseded_thread_is_not_reminded(self):
        for outbound in (False, True):
            extra = customer_message('new', int(datetime.now(timezone.utc).timestamp()*1000),
                support.SUPPORT_EMAIL if outbound else 'buyer@example.invalid', 'New answer',
                to='buyer@example.invalid' if outbound else None, sent=outbound)
            self.history.append(extra)
            with self.subTest(outbound=outbound), self.assertRaisesRegex(RuntimeError, 'thread changed'):
                self.plan()
            self.history.pop()
        self.assertEqual(self.gmail.sends, 0)

    def test_drafts_and_reply_to_redirect_are_protected(self):
        draft = customer_message('draft', 3000, support.SUPPORT_EMAIL, 'Human draft')
        draft['labelIds'] = ['DRAFT']
        self.history.append(draft)
        with self.assertRaisesRegex(RuntimeError, 'draft'):
            self.plan()
        self.history.pop()
        self.parent['payload']['headers'].append({'name':'Reply-To','value':'elsewhere@example.invalid'})
        with self.assertRaisesRegex(RuntimeError, 'Reply-To conflicts'):
            self.plan()

    def test_trashed_wrong_recipient_or_non_question_sent_is_rejected(self):
        original = copy.deepcopy(self.question)
        for mutate in (
            lambda: self.question.update(labelIds=['SENT','TRASH']),
            lambda: self.question['payload']['headers'].append({'name':'To','value':'other@example.invalid'}),
            lambda: self.question['payload']['body'].update(data=base64.urlsafe_b64encode(b'All done.').decode()),
        ):
            mutate()
            with self.assertRaisesRegex(RuntimeError, 'Sent question'):
                self.plan()
            self.question.clear()
            self.question.update(copy.deepcopy(original))

    def test_fresh_context_and_complete_history_are_required(self):
        self.payload['customer_context_fingerprint'] = 'stale'
        with self.assertRaisesRegex(RuntimeError, 'cross-thread'):
            self.plan()
        for field in ('is_draft', 'body_truncated', 'intent_truncated'):
            self.extra = [{'thread_id':'related','messages':[{
                'internal_date_ms':1, field:True}]}]
            self.payload['customer_context_fingerprint'] = self.context()['fingerprint']
            with self.subTest(field=field), self.assertRaisesRegex(RuntimeError, 'related history'):
                self.plan()

    def test_newer_related_answer_or_resolution_blocks_reminder(self):
        self.extra = [{'thread_id':'other','messages':[{
            'internal_date_ms':int(datetime.now(timezone.utc).timestamp()*1000)}]}]
        self.payload['customer_context_fingerprint'] = self.context()['fingerprint']
        with self.assertRaisesRegex(RuntimeError, 'Newer related'):
            self.plan()

    def test_not_due_and_exhausted_cases_are_not_sent(self):
        for change in ({'due_at':(datetime.now(timezone.utc)+timedelta(days=1)).isoformat()},
                       {'reminders_exhausted':True}, {'reminder_count':2},
                       {'blocking_reason':'superseded_clarification'}):
            with workflow.file_lock(workflow.support_cases.STATE):
                state = workflow.support_cases.read()
                state['cases'][runtime.action_id('thread')] = {**self.case, **change}
                workflow.atomic_json(workflow.support_cases.STATE, state)
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.plan()
        self.assertEqual(self.gmail.sends, 0)

    def test_unknown_send_is_reconciled_not_repeated(self):
        p = self.plan()
        self.gmail.lose_response = True
        with self.assertRaises(TimeoutError):
            workflow.execute(self.gmail, p['plan_id'])
        self.gmail.lose_response = False
        self.assertEqual(workflow.execute(self.gmail, p['plan_id'])['status'], 'confirmed')
        self.assertEqual(self.gmail.sends, 1)

    def test_unknown_unfindable_send_is_never_retried(self):
        p = self.plan()
        self.gmail.lose_response = True
        with self.assertRaises(TimeoutError):
            workflow.execute(self.gmail, p['plan_id'])
        self.gmail.sent.clear()
        with self.assertRaisesRegex(RuntimeError, 'unknown'):
            workflow.execute(self.gmail, p['plan_id'])
        self.assertEqual(self.gmail.sends, 1)

    def test_filing_failure_recovers_without_resend_or_due_reset(self):
        p = self.plan()
        self.filing_error = True
        with self.assertRaisesRegex(RuntimeError, 'filing failed'):
            workflow.execute(self.gmail, p['plan_id'])
        case = self.current()
        self.filing_error = False
        self.assertEqual(workflow.execute(self.gmail, p['plan_id'])['status'], 'confirmed')
        self.assertEqual(self.current(), case)
        self.assertEqual(self.gmail.sends, 1)

    def test_changed_context_after_planning_blocks_before_send(self):
        p = self.plan()
        self.history.append(customer_message('answer', int(datetime.now(timezone.utc).timestamp()*1000),
            'buyer@example.invalid', 'Size 10 please.'))
        with self.assertRaises(RuntimeError):
            workflow.execute(self.gmail, p['plan_id'])
        self.assertEqual(self.gmail.sends, 0)

    def test_refresh_preserves_reminders_and_rejects_old_question_reset(self):
        p = self.plan()
        workflow.execute(self.gmail, p['plan_id'])
        case = self.current()
        workflow.support_cases.record({**case, 'next_action':'Still awaiting answer'})
        self.assertEqual(self.current()['reminder_message_ids'], ['reminder-1'])
        with self.assertRaisesRegex(RuntimeError, 'Cannot reset'):
            workflow.support_cases.record({**case, 'clarification_message_id':'question'})

    def test_only_one_final_reminder_then_unresolved_review(self):
        p = self.plan()
        workflow.execute(self.gmail, p['plan_id'])
        case = self.current()
        case['due_at'] = (datetime.now(timezone.utc)-timedelta(seconds=1)).isoformat()
        workflow.support_cases.record(case)
        self.payload.update(clarification_message_id='reminder-1',
                            customer_context_fingerprint=self.context()['fingerprint'])
        second = self.plan()
        self.assertEqual(second['reminder_number'], 2)
        self.assertEqual(workflow.execute(self.gmail, second['plan_id'])['status'], 'confirmed')
        case = self.current()
        self.assertEqual(case['reminder_count'], 2)
        self.assertEqual(case['reminder_message_ids'], ['reminder-1','reminder-2'])
        self.assertIsNone(case['due_at'])
        self.assertTrue(case['reminders_exhausted'])
        self.assertTrue(workflow.support_cases.view(case, case['customer_context_fingerprint'])['needs_attention'])
        self.payload.update(clarification_message_id='reminder-2',
                            customer_context_fingerprint=self.context()['fingerprint'])
        with self.assertRaises(RuntimeError):
            self.plan()
        self.assertEqual(self.gmail.sends, 2)

    def test_failed_local_preflight_can_recover_without_resetting_a_send(self):
        p = self.plan()
        original = workflow.validate
        calls = []
        def validate(*args):
            calls.append(True)
            if len(calls) == 2:
                raise RuntimeError('local preflight interrupted')
            return original(*args)
        with patch.object(workflow, 'validate', side_effect=validate), self.assertRaisesRegex(RuntimeError, 'preflight'):
            workflow.execute(self.gmail, p['plan_id'])
        self.assertEqual(self.gmail.sends, 0)
        self.assertEqual(workflow.execute(self.gmail, p['plan_id'])['status'], 'confirmed')
        self.assertEqual(self.gmail.sends, 1)

    def test_owner_security_guard_blocks_plan(self):
        with patch.object(support.support_protection, 'assert_thread_actionable',
                          side_effect=RuntimeError('owner protected')):
            with self.assertRaisesRegex(RuntimeError, 'owner protected'):
                self.plan()
        self.assertEqual(self.gmail.sends, 0)

    def test_awst_weekend_due_date(self):
        friday = datetime.fromisoformat('2026-12-18T10:00:00+08:00')
        self.assertEqual(workflow.business_due(friday, 5), '2026-12-25T10:00:00+08:00')


if __name__ == '__main__':
    unittest.main()
