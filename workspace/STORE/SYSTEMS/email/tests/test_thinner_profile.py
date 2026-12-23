"""No-send coverage of profile replacements through the normal queue and batch."""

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
from datetime import datetime, timedelta, timezone
from unittest import TestCase
from unittest.mock import patch

from test_support_hardening import whatsapp, workflow


class ThinnerProfileTests(TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.pairs = [{"warehouse_size": "US10", "quantity": 2}]
        self.request = "Please send the thinner version for both pairs."
        self.payload = {
            "mode": "thinner", "order_number": "ORD12345", "gmail_thread_id": "abc", "gmail_message_id": "def",
            "fulfillment_at": (now - timedelta(days=12)).isoformat(), "requested_at": now.isoformat(),
            "warehouse_size": "US10", "customer_size": "men's AU9", "quantity": 2,
            "full_order_requirements": self.pairs, "customer_context_fingerprint": "reviewed",
            "auto_send_customer_confirmation": False, "thinner_request_reviewed": True,
            "thinner_request_quote": self.request,
        }
        self.ctx = {"fingerprint": "reviewed", "complete": True, "threads": []}

    def test_exact_copy_and_same_size_guard(self):
        record = workflow.validate_queue_payload(self.payload)
        self.assertEqual((record["status"], record["whatsapp_prompt"]),
                         ("queued_exchange", "Please send ORD12345 US10 Thinner version x2"))
        other = [{"warehouse_size": "US8", "quantity": 1}]
        self.assertEqual(workflow.thinner.instruction("ORD12345", other), "Please send ORD12345 US8 Thinner version")
        self.assertEqual(workflow.thinner.instruction("ORD12345", self.pairs + other),
                         "Please send ORD12345 US10 Thinner version x2 + US8 Thinner version")
        line = {"variant_title": "M AU9 / W AU11 / M US10 / W US11", "quantity": 2}
        workflow.thinner.verify_allocation([line], self.pairs)
        for bad in [{**line, "quantity": 1}, {**line, "variant_title": "M AU4 / M US10"}]:
            with self.assertRaises(RuntimeError):
                workflow.thinner.verify_allocation([bad], self.pairs)
        with self.assertRaises(ValueError):
            workflow.validate_queue_payload({**self.payload, "quantity": 1})

    def test_unavailable_sizes_block_new_and_previously_queued_mixed_requests(self):
        for size in ("US13", "US14", "US15"):
            with self.subTest(size=size):
                allocations = [{"warehouse_size": "US12", "quantity": 1}, {"warehouse_size": size, "quantity": 1}]
                with self.assertRaisesRegex(workflow.thinner.UnavailableSize, size):
                    workflow.validate_queue_payload({**self.payload, "warehouse_size": "US12", "full_order_requirements": allocations})
                with self.assertRaisesRegex(workflow.thinner.UnavailableSize, size):
                    workflow.revalidate_record(None, {**self.payload, "full_order_requirements": allocations})
        workflow.thinner.require_available([{"warehouse_size": "US12", "quantity": 1}])

    def test_current_request_or_acceptance_of_actual_offer(self):
        record = workflow.validate_queue_payload(self.payload)
        workflow.thinner.verify_request(record, self.request, self.ctx, 2000)
        for words in ["Do you sell a thinner version?", "I don't want the thinner version.", "Yes please"]:
            with self.assertRaises(RuntimeError):
                workflow.thinner.verify_request({**record, "thinner_request_quote": words}, words, self.ctx, 2000)
        record.update(thinner_request_quote="Yes please", thinner_offer_message_id="aaa")
        offer = {"message_id": "aaa", "direction": "outbound", "is_draft": False,
                 "internal_date_ms": 1000, "body": "We can arrange a thinner version for you."}
        ctx = {**self.ctx, "threads": [{"messages": [offer]}]}
        workflow.thinner.verify_request(record, "Yes please", ctx, 2000)
        with self.assertRaises(RuntimeError):
            workflow.thinner.verify_request({**record, "thinner_request_quote": "No thanks"}, "No thanks", ctx, 2000)
        with self.assertRaises(RuntimeError):
            workflow.thinner.verify_request(record, "Yes please", {**ctx, "fingerprint": "changed"}, 2000)

    def test_warehouse_send_and_repeated_request(self):
        record = workflow.validate_queue_payload(self.payload)
        state = {"requests": [record]}
        def send(prompt, checkpoint):
            checkpoint()
            self.assertEqual(record["status"], "whatsapp_send_unknown")
            return {"id": "wa-1", "pre": "verified", "full": prompt}
        with patch.object(whatsapp, "revalidate_queued", side_effect=lambda r: dict(r)), \
             patch.object(whatsapp, "visible_messages", return_value=[]), \
             patch.object(whatsapp, "search_order", return_value=False), patch.object(whatsapp, "save_state"), \
             patch.object(whatsapp, "send_line", side_effect=send) as sender:
            self.assertEqual(whatsapp.send_queued(state)["exchanges_sent"], 1)
            self.assertEqual(record["status"], "exchange_sent")
            self.assertEqual(whatsapp.send_queued(state)["exchanges_sent"], 0)
            sender.assert_called_once()
        with patch.object(workflow, "load_state", return_value=state):
            self.assertEqual(workflow.queue(self.payload)["status"], "duplicate_skipped")
            with self.assertRaisesRegex(RuntimeError, "Prior replacement"):
                workflow.queue({**self.payload, "gmail_message_id": "eee"})

    def test_prior_warehouse_message_and_unknown_send_never_repeat(self):
        record = workflow.validate_queue_payload(self.payload)
        with patch.object(whatsapp, "revalidate_queued", side_effect=lambda r: dict(r)), \
             patch.object(whatsapp, "visible_messages", return_value=[]), patch.object(whatsapp, "save_state"), \
             patch.object(whatsapp, "search_order", return_value=True), patch.object(whatsapp, "send_line") as sender:
            state = {"requests": [record]}
            self.assertEqual(whatsapp.send_queued(state)["error_code"], "prior_replacement_needs_reconciliation")
            record["status"] = "whatsapp_send_unknown"
            self.assertEqual(whatsapp.send_queued(state)["exchanges_sent"], 0)
            sender.assert_not_called()
