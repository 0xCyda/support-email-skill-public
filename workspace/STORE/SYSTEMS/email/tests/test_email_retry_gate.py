"""Synthetic scheduler histories: no live mailbox or registry mutations."""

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
import importlib.util
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch

spec = importlib.util.spec_from_file_location(
    "email_retry_gate", Path(__file__).resolve().parents[4] / "scripts/email-retry-gate.py")
gate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gate)


class EmailRetryGateTests(unittest.TestCase):
    def setUp(self):
        self.source = {"id": "source", "enabled": True, "state": {
            "lastRunAtMs": 1792633200000, "lastDurationMs": 60000, "lastRunStatus": "error"}}
        self.retry = {"state": {}}
        self.end = 1792633260000

    def check(self, **kwargs):
        return gate.decide(self.source, self.retry, now_ms=kwargs.pop("now_ms", self.end + 1800000), **kwargs)

    def test_waits_thirty_minutes_after_completion(self):
        self.assertFalse(self.check(now_ms=self.end + 1799999)["fire"])
        self.assertTrue(self.check()["fire"])

    def test_healthy_source_does_not_fire(self):
        self.source["state"]["lastRunStatus"] = "ok"
        self.assertFalse(self.check()["fire"])

    def test_observer_cannot_approve_a_retry(self):
        record = {'enabled':True, 'state':{}}
        pair = {'jobs':[record,record],'hasMore':False}
        sock = MagicMock()
        sock.__enter__.return_value.makefile.return_value.__enter__.return_value.read.return_value = json.dumps(pair)
        with patch.object(gate.socket, 'socket', return_value=sock), \
                patch.object(gate, 'inspect', side_effect=[{'fire':True},{'fire':False}]) as direct:
            self.assertFalse(gate.scheduled_check('support')['fire'])
            self.assertEqual(direct.call_count, 2)
            direct.assert_called_with('support')

    def test_reader_unavailable_uses_original_gate_and_fails_closed_on_error(self):
        with patch.object(gate.socket, 'socket', side_effect=ConnectionRefusedError), \
                patch.object(gate, 'inspect', side_effect=RuntimeError('unavailable')) as direct:
            with self.assertRaises(RuntimeError):
                gate.scheduled_check('report')
            direct.assert_called_once_with('report')

    def test_disabled_source_does_not_fire(self):
        self.source["enabled"] = False
        self.assertFalse(self.check()["fire"])

    def test_active_source_does_not_overlap(self):
        self.source["state"]["runningAtMs"] = self.end
        self.assertFalse(self.check()["fire"])

    def test_own_evaluation_marker_does_not_prevent_firing(self):
        self.retry["state"]["runningAtMs"] = self.end
        self.assertTrue(self.check()["fire"])

    def test_failed_retry_consumes_attempt_without_trigger_state(self):
        self.retry["state"].update(lastRunAtMs=self.end + 1800000,
                                   lastTriggerFireAtMs=self.end + 1800001, lastRunStatus="error")
        self.assertEqual(self.check()["state"]["reason"], "retry_already_attempted")

    def test_successful_retry_consumes_attempt(self):
        self.retry["state"].update(lastRunAtMs=self.end + 1800000,
                                   lastTriggerFireAtMs=self.end + 1800001, lastRunStatus="ok")
        self.assertFalse(self.check()["fire"])

    def test_gate_error_does_not_consume_recovery_attempt(self):
        self.retry["state"].update(lastRunAtMs=self.end + 1800000, lastRunStatus="error")
        self.assertTrue(self.check()["fire"])

    def test_queued_source_does_not_overlap(self):
        self.source["state"]["queuedAtMs"] = self.end
        self.assertFalse(self.check()["fire"])

    def test_next_source_occurrence_gets_new_attempt(self):
        self.retry["state"]["lastRunAtMs"] = self.end - 4000000
        self.assertTrue(self.check()["fire"])

    def test_no_source_history_does_not_fire(self):
        self.source["state"] = {}
        self.assertFalse(self.check()["fire"])

    def test_partial_health_triggers_even_when_agent_returned_ok(self):
        self.source["state"]["lastRunStatus"] = "ok"
        runs = [{"started_at": "2026-10-22T01:40:10+00:00", "status": "partial",
                 "finished_at": "2026-10-22T01:41:00+00:00"}]
        self.assertTrue(self.check(support_runs=runs)["fire"])

    def test_stale_earlier_health_is_not_success_proof(self):
        self.source["state"]["lastRunStatus"] = "ok"
        self.assertTrue(self.check(support_runs=[{
            "started_at": "2026-10-21T01:40:10+00:00", "status": "completed"}])["fire"])

    def test_later_manual_recovery_supersedes_failure(self):
        self.assertFalse(self.check(support_runs=[{
            "started_at": "2026-10-22T01:45:10+00:00", "status": "completed"}])["fire"])

    def test_recent_work_ledger_prevents_overlap(self):
        self.assertFalse(self.check(now_ms=self.end + 10000, support_runs=[{
            "started_at": "2026-10-22T01:40:10+00:00", "status": "running"}])["fire"])

    def test_interrupted_work_becomes_retryable_without_ledger_edits(self):
        runs = [{"started_at": "2026-10-22T01:40:10+00:00", "status": "running"}]
        original = copy.deepcopy(runs)
        self.assertTrue(self.check(support_runs=runs)["fire"])
        self.assertEqual(runs, original)

    def test_late_truthful_finish_delays_retry(self):
        self.assertFalse(self.check(support_runs=[{
            "started_at": "2026-10-22T01:40:10+00:00", "status": "partial",
            "finished_at": "2026-10-22T01:45:00+00:00"}])["fire"])

    def test_pickup_partial_is_not_scheduler_ok_success(self):
        self.source["state"]["lastRunStatus"] = "ok"
        result = self.check(pickup_complete=False)
        self.assertTrue(result["fire"])
        self.assertEqual(result["state"]["reason"], "pickup_work_incomplete")
        self.assertFalse(self.check(pickup_complete=False, now_ms=self.end + 1799999)["fire"])

    def test_pickup_preserves_active_disabled_and_single_attempt_guards(self):
        self.source["state"]["lastRunStatus"] = "ok"
        self.source["enabled"] = False
        self.assertFalse(self.check(pickup_complete=False)["fire"])
        self.source["enabled"] = True
        self.source["state"]["runningAtMs"] = self.end
        self.assertFalse(self.check(pickup_complete=False)["fire"])
        del self.source["state"]["runningAtMs"]
        self.retry["state"].update(lastRunAtMs=self.end + 1800000,
                                   lastTriggerFireAtMs=self.end + 1800001)
        self.assertFalse(self.check(pickup_complete=False)["fire"])

    def test_pickup_requires_matching_full_store_final_verification(self):
        self.source["state"]["lastRunStatus"] = "ok"
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            folder = root / "20261022T014010Z"
            folder.mkdir()
            state = {"run_id": folder.name, "started_at": "2026-10-22T01:40:10+00:00",
                     "scope": "manual_orders"}
            (folder / "state.json").write_text(json.dumps(state))
            self.assertFalse(gate.pickup_completion(self.source, root))
            state["scope"] = "rolling_30_days"
            (folder / "state.json").write_text(json.dumps(state))
            self.assertFalse(gate.pickup_completion(self.source, root))
            proof = {**state, "all_current_courtesy_orders_accounted": True,
                     "cwill_complete": True, "unread": 0, "identity_errors": 0,
                     "lookup_outcomes": {"read": 3}}
            (folder / "completion.json").write_text(json.dumps(proof))
            self.assertTrue(gate.pickup_completion(self.source, root))
            self.assertFalse(self.check(pickup_complete=True)["fire"])
            proof["identity_errors"] = 1
            (folder / "completion.json").write_text(json.dumps(proof))
            self.assertFalse(gate.pickup_completion(self.source, root))
            state["started_at"] = "2026-10-23T01:40:10+00:00"
            (folder / "state.json").write_text(json.dumps(state))
            self.assertFalse(gate.pickup_completion(self.source, root))


if __name__ == "__main__":
    unittest.main()
