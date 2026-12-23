"""Synthetic coverage ledgers only. No live API, browser or customer actions."""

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
from contextlib import redirect_stderr, redirect_stdout
import copy
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import support_cases
import support_retry as retry


def module(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    value = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(value)
    return value


runner = module('retry_runner', ROOT / 'support-run.py')
gate = module('retry_gate', ROOT.parents[2] / 'scripts/email-retry-gate.py')


class SupportRetryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'health.json'
        self.enterContext(patch.object(runner, 'STATE', self.state))
        self.enterContext(patch.object(runner, 'DIAGNOSTICS', Path(temp.name) / 'diagnostics'))
        self.enterContext(patch.object(retry, 'HEALTH', self.state))
        self.enterContext(patch.object(retry, 'RECEIPTS', Path(temp.name) / 'receipts'))
        self.enterContext(patch.object(runner, 'certificate_health', return_value={'status': 'ok'}))
        self.run_id = runner.begin()['run_id']
        self.record = runner.read()['runs'][0]
        self.record.update(status='partial', started_at='2026-10-22T01:40:10+00:00',
                           finished_at='2026-10-22T01:41:00+00:00', coverage_complete=True,
                           spam_coverage_complete=True, reviews={'held':'customer_reply_overdue'},
                           missing_phases=[], phases={k:{'status':'ok','exit_code':0} for k in runner.REQUIRED})
        for key in retry.PENDING_READS:
            self.record['phases'][key] = {'status':'ok','exit_code':0,'pending_count':0}
        self.source = {'id':'source','enabled':True,'state':{'lastRunAtMs':1792633200000,
                       'lastDurationMs':60000, 'lastRunStatus':'ok'}}

    def decide(self, record):
        return gate.decide(self.source, {'state':{}}, now_ms=1792635060000, support_runs=[record])

    def test_one_command_checks_three_queues_without_replaying_any_actions(self):
        row = {'thread_id':'private','status':'unconfirmed','plan_id':'not-for-ledger'}
        outputs = [{'pending':[]}, {'pending':[row]}, {'status':'ok','pending_refunds':[row]}]
        with patch.object(runner.subprocess, 'run', side_effect=[
                subprocess.CompletedProcess(['test'],0,json.dumps(data)+'\n','') for data in outputs]) as run, \
                redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.pending(self.run_id), 0)
        self.assertEqual([c.args[0][1:] for c in run.call_args_list], [
            [str(ROOT / 'support-gift-card-workflow.py'), 'pending'],
            [str(ROOT / 'support-email-workflow.py'), 'pending'],
            [str(ROOT / 'support-refund-workflow.py'), 'pending']])
        result = runner.read()['runs'][0]
        self.assertEqual([result['phases'][k]['pending_count'] for k in retry.PENDING_READS], [0,1,1])
        self.assertIn('refund_reconciliation', result['open_cases'].values())
        self.assertIn('not-for-ledger', output.getvalue())
        self.assertNotIn('not-for-ledger', self.state.read_text())
        self.assertNotIn('private', self.state.read_text())

    def test_unread_queue_does_not_block_independent_reads_or_count_as_empty(self):
        with patch.object(runner.subprocess, 'run', side_effect=[
                subprocess.TimeoutExpired('read', 300),
                subprocess.CompletedProcess(['test'],0,'{}',''),
                subprocess.CompletedProcess(['test'],0,'{"pending_refunds":[],"status":"ok"}','')]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            self.assertEqual(runner.pending(self.run_id), 1)
        phases = runner.read()['runs'][0]['phases']
        self.assertNotIn('pending_count', phases['gift-card-recovery'])
        self.assertEqual(phases['email-change-recovery']['status'], 'error')
        self.assertEqual(phases['refund-recovery']['pending_count'], 0)

    def test_queue_budget_and_closed_run_guards_precede_all_reads(self):
        with patch.object(runner.subprocess, 'run') as run, redirect_stderr(io.StringIO()):
            runner.save({'runs':[dict(self.record,status='running')]})
            self.assertEqual(runner.pending(self.run_id), 1)
            runner.save({'runs':[self.record]})
            with self.assertRaises(RuntimeError):
                runner.pending(self.run_id)
        run.assert_not_called()

    def test_only_unchanged_verified_waiting_gets_narrower_disposition(self):
        entry = dict(customer_context_fingerprint='old', disposition='waiting_customer',
                     blocking_reason='address', next_action='confirm', clarification_message_id='sent',
                     due_at='2026-01-01T00:00:00+00:00')
        self.assertEqual(support_cases.view(entry, 'new')['disposition'], 'recheck')
        missing = support_cases.view({**entry,'clarification_message_id':None}, 'old')
        self.assertNotIn('awaiting_verified_clarification', missing)
        item = dict(support_cases.view(entry, 'old'), thread_id='private', awaiting_verified_clarification=True)
        scan = {'status':'ok','coverage_complete':True,'inbox_thread_ids':['private'],'pending_cases':[item]}
        with patch.object(runner.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['test'],0,json.dumps(scan),'')), redirect_stdout(io.StringIO()):
            runner.phase(self.run_id, 'inbox', ['test'])
        result = runner.read()['runs'][0]
        self.assertEqual(list(result['reviews'].values()), ['customer_reply_overdue'])
        self.assertIn('customer_reply_overdue', runner.attention_reasons(result))
        scan['review_queue'] = [{'thread_id':'private','review_reason':'suspected_phishing'}]
        with patch.object(runner.subprocess, 'run', return_value=subprocess.CompletedProcess(
                ['test'],0,json.dumps(scan),'')), redirect_stdout(io.StringIO()):
            runner.phase(self.run_id, 'inbox', ['test'])
        self.assertEqual(list(runner.read()['runs'][0]['reviews'].values()), ['needs_fact_check'])

    def test_waiting_is_reported_and_not_auto_completed_or_retried(self):
        runner.save({'runs':[self.record]})
        before = self.state.read_bytes()
        self.assertEqual(self.decide(self.record)['state']['reason'], 'awaiting_customer')
        self.assertFalse(self.decide(self.record)['fire'])
        self.assertIn('overdue',runner.report(self.run_id)['notify'])
        self.assertEqual(runner.report(self.run_id)['status'],'partial')
        self.assertEqual(self.state.read_bytes(), before)
        self.source['state']['lastRunStatus'] = 'error'
        self.assertTrue(self.decide(self.record)['fire'])

    def test_open_work_legacy_records_and_missing_proofs_stay_full(self):
        for changes in [
            {'coverage_complete':False}, {'spam_coverage_complete':False},
            {'retry_contract':None}, {'missing_phases':['recovery']},
            {'open_cases':{'x':'suspected_phishing'}}, {'phases':{}},
            *[{'phases':{**self.record['phases'],'gift-card-recovery':
                {'exit_code':0,'status':'ok','pending_count':value}}} for value in (None,1)],
            *[{'phases':{**self.record['phases'],'other':{'exit_code':0,'status':status}}}
              for status in ('unknown','planned','queued','unverified')],
            *[{'reviews':{'held':kind}} for kind in ('filing_failed', 'warehouse_followup_overdue',
                   'needs_fact_check','needs_human_review','size_workflow_pending','unknown')],
            *[{'phases':{**self.record['phases'],name:{'exit_code':1,'status':'blocked'}}}
              for name in ('size-batch','recovery','refund-recovery','unknown-write')]]:
            with self.subTest(keys=list(changes)):
                action = self.decide({**self.record,**changes})
                self.assertTrue(action['fire'])
                self.assertNotIn('warehouse_run',action['state'])

    def test_narrow_retry_runs_only_failed_reader_once_and_preserves_record(self):
        self.record['phases']['warehouse-inquiries'] = {'status':'partial','exit_code':1}
        runner.save({'runs':[self.record]})
        before = self.state.read_bytes()
        result = self.decide(self.record)
        self.assertTrue(result['fire'])
        self.assertEqual(result['state']['warehouse_run'],self.run_id)
        reply = {'status':'ok','pending':0,'sends':0}
        with patch.object(retry.subprocess,'run',return_value=subprocess.CompletedProcess(
                ['test'],0,json.dumps(reply),'')) as execute:
            with self.assertRaises(RuntimeError):
                retry.retry_warehouse('a-different-source')
            self.assertEqual(retry.retry_warehouse(self.run_id)['status'], 'verified')
            with self.assertRaises(RuntimeError):
                retry.retry_warehouse(self.run_id)
            execute.assert_called_once()
            self.assertEqual(execute.call_args.args[0][1:], [str(retry.ROOT/'warehouse-inquiry-check.py')])
        self.assertEqual(before,self.state.read_bytes())

    def test_incomplete_warehouse_scan_is_never_success(self):
        self.record['phases']['warehouse-addresses'] = {'status':'partial','exit_code':0}
        runner.save({'runs':[self.record]})
        with patch.object(retry.subprocess,'run',side_effect=subprocess.TimeoutExpired('read',300)):
            result = retry.retry_warehouse(self.run_id)
        self.assertEqual(result['status'],'partial')
        self.assertEqual(result['phases'],{'warehouse-addresses':'partial'})

    def test_new_or_uncertain_evidence_cannot_authorise_actions(self):
        address = dict(status='ok',coverage_complete=True,cleanup_verified=True,candidates=[],customer_replies=[])
        for key in ('customer_replies','candidates'):
            self.assertEqual(retry.classify_read('warehouse-addresses',{**address,key:[{}]}),'review')
            self.assertEqual(retry.classify_read('warehouse-addresses',{**address,key:[{}],'status':'partial'}),'review')
        self.assertEqual(retry.classify_read('warehouse-addresses',{**address,'cleanup_verified':False}),'partial')
        sample = {'anchor_visible':True,'status':'waiting_no_reply','incoming_after_question':[]}
        query = dict(status='ok',pending=1,sends=0,cleanup_verified=True,requests=[sample])
        self.assertEqual(retry.classify_read('warehouse-inquiries',query),'verified')
        sample['incoming_after_question'].append({'direction_verified':False})
        self.assertEqual(retry.classify_read('warehouse-inquiries',query),'review')
        sample['anchor_visible'] = False
        self.assertEqual(retry.classify_read('warehouse-inquiries',query),'partial')

    def test_newer_or_running_work_blocks_read_retry(self):
        self.record['phases']['warehouse-inquiries'] = {'status':'partial','exit_code':1}
        new = copy.deepcopy(self.record)
        new.update(id='a'*32,status='running')
        runner.save({'runs':[self.record,new]})
        with patch.object(retry.subprocess,'run') as execute, self.assertRaises(RuntimeError):
            retry.retry_warehouse(self.run_id)
        execute.assert_not_called()
