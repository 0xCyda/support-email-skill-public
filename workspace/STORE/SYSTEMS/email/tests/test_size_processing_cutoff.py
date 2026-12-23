"""No-network amendment cutoff regressions, including live warehouse routing."""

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
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from test_support_hardening import workflow, customer_message


class ProcessingCutoffTests(unittest.TestCase):
    def test_exact_business_day_boundary_and_weekends(self):
        for start, before, cutoff in [
            ('2026-10-13T10:25:34+08:00', '2026-10-16T10:25:33+08:00', '2026-10-16T10:25:34+08:00'),
            ('2026-10-16T10:00:00+08:00', '2026-10-21T09:59:59+08:00', '2026-10-21T02:00:00Z'),
            ('2026-10-18T10:00:00+08:00', '2026-10-21T09:59:59+08:00', '2026-10-21T10:00:00+08:00'),
        ]:
            with self.subTest(start=start):
                self.assertFalse(workflow.amendment_cutoff_reached(start, datetime.fromisoformat(before)))
                self.assertTrue(workflow.amendment_cutoff_reached(start, datetime.fromisoformat(cutoff)))

    def payload(self):
        return dict(gmail_thread_id='abc', gmail_message_id='def', order_number='ORD12345',
                    quantity=2, warehouse_size='US11', customer_size="men's AU10",
                    full_order_requirements=[{'quantity': 2, 'warehouse_size': 'US11'}],
                    fulfillment_status='FULFILLED', fulfillment_at='2026-10-13T02:25:34Z',
                    requested_at='2026-10-13T03:00:00Z', mode='direct',
                    auto_send_customer_confirmation=True)

    def test_weekend_override_cannot_reopen_old_shipment(self):
        payload = {**self.payload(), 'requested_at': '2026-10-18T03:00:00Z'}
        self.assertTrue(workflow.weekend_direct_window(payload['requested_at']))
        for mode in ('direct', 'question'):
            with self.assertRaisesRegex(ValueError, r'3\+ business days'):
                workflow.validate_queue_payload({**payload, 'mode': mode})

    def test_stale_early_request_cannot_be_queued_today(self):
        payload = self.payload()
        self.assertEqual(workflow.validate_queue_payload(payload)['mode'], 'direct')
        future = datetime.fromisoformat('2026-10-20T03:00:00+00:00')
        real_guard = workflow.guard_amendment_age
        with patch.object(workflow, 'guard_amendment_age',
                          side_effect=lambda r, at=None: real_guard(r, at or future)), \
             patch.object(workflow, 'load_state', return_value={'requests': []}), \
             patch.object(workflow, 'save_state') as save:
            with self.assertRaisesRegex(ValueError, r'3\+ business days'):
                workflow.queue(payload)
            save.assert_not_called()

    def test_age_guard_preserves_unfulfilled_and_replacement_routes(self):
        for mode, status in [('direct', 'UNFULFILLED'), ('exchange', 'FULFILLED'), ('upsell', 'FULFILLED')]:
            workflow.guard_amendment_age(dict(mode=mode, fulfillment_status=status,
                                             fulfillment_at='2026-01-01T00:00:00Z'))
        with self.assertRaisesRegex(ValueError, 'timestamp'):
            workflow.guard_amendment_age(dict(mode='question', fulfillment_status='FULFILLED'))

    def test_exchange_correction_cannot_be_a_generic_amendment_confirmation(self):
        record = {**self.payload(), 'status': 'exchange_required',
                  'exchange_reason': 'processed_3_business_days_before_request',
                  'amendment_previous_status': 'awaiting_reply', 'ack_gmail_message_id': 'aaa',
                  'whatsapp_message_fingerprint': 'accepted-proof'}
        with self.assertRaisesRegex(RuntimeError, 'complete exchange copy'):
            workflow._send_existing_or_new(None, record, "I've changed both pairs to men's AU10.")

    def test_live_physical_timestamp_overrides_fresh_queued_value(self):
        now = datetime.now(timezone.utc)
        old = (now - timedelta(days=10)).isoformat()
        parent = customer_message('def', int(now.timestamp() * 1000),
                                  'Test <test@example.invalid>', 'Change ORD12345 to men AU10')
        record = {**self.payload(), 'fulfillment_at': now.isoformat(),
                  'requested_at': now.isoformat()}
        line = dict(id='physical', title='SampleProduct Insoles', variant_title='M AU5 / W AU7',
                    quantity=2, current_quantity=2, unfulfilled_quantity=0, requires_shipping=True)
        order = dict(line_items_complete=True, line_items=[line], financial_status='PAID',
                     fulfillments=[dict(status='SUCCESS', requires_shipping=True, created_at=old,
                                        line_allocations_complete=True,
                                        line_allocations=[dict(line_item_id='physical', quantity=2)]),
                                   dict(status='SUCCESS', requires_shipping=False, created_at=now.isoformat(),
                                        line_allocations_complete=True, line_allocations=[])])
        with patch.object(workflow, 'original_parent', return_value=(parent, [parent])), \
             patch.object(workflow.support, 'check_customer_context'), \
             patch.object(workflow.support, 'order_request_matches', return_value=True), \
             patch.object(workflow.support.support_protection, 'assert_thread_actionable'), \
             patch.object(workflow, 'live_order_for', return_value=order):
            with self.assertRaisesRegex(ValueError, r'3\+ business days'):
                workflow.revalidate_record(None, copy.deepcopy(record))

    def test_legacy_reroute_preserves_question_evidence_and_never_sends(self):
        record = {**self.payload(), 'status': 'awaiting_reply',
                  'requested_at': '2026-10-20T03:00:00Z',
                  'whatsapp_message_fingerprint': 'accepted-proof', 'ack_gmail_message_id': 'aaa'}
        parent = {'id': 'def', 'labelIds': ['INBOX']}
        state = {'requests': [record]}
        review = dict(thread_id='abc', message_id='def', customer_context_fingerprint='fresh',
                      same_case_still_unresolved=True, route='exchange')
        with patch.object(workflow, 'load_state', return_value=state), \
             patch.object(workflow, 'save_state'), \
             patch.object(workflow.support, 'gmail_service'), \
             patch.object(workflow, 'original_parent', return_value=(parent, [parent])), \
             patch.object(workflow.support, 'check_customer_context'), \
             patch.object(workflow.support, 'order_request_matches', return_value=True), \
             patch.object(workflow.support.support_protection, 'assert_thread_actionable'), \
             patch.object(workflow, 'live_order_for', return_value={}), \
             patch.object(workflow, 'physical_sampleproduct_lines', return_value=[]), \
             patch.object(workflow, 'physical_fulfillment_times', return_value=['2026-10-13T02:25:34Z']), \
             patch.object(workflow, 'send_existing_or_new') as send:
            result = workflow.review_pending(review)
            self.assertEqual(result['status'], 'exchange_required')
            self.assertEqual(record['whatsapp_message_fingerprint'], 'accepted-proof')
            self.assertEqual(record['ack_gmail_message_id'], 'aaa')
            self.assertFalse(record['auto_send_customer_confirmation'])
            send.assert_not_called()
            # Passing time alone must not undo a timely already-accepted handoff.
            record.update(status='awaiting_reply', requested_at='2026-10-13T03:00:00Z')
            with self.assertRaisesRegex(RuntimeError, 'previously timely'):
                workflow.review_pending(review)
            parent['labelIds'] = []
            with self.assertRaisesRegex(RuntimeError, 'Archived history'):
                workflow.review_pending(review)


if __name__ == '__main__':
    unittest.main()
