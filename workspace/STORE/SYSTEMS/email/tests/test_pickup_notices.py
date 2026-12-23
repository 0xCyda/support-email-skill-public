"""Pickup regressions use synthetic orders and fake Gmail. No live sends."""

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
from datetime import datetime, timezone, timedelta
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from test_support_hardening import FakeGmail, module, support
import support_runtime as runtime

pickup = module("pickup_tests", "pickup-notices.py")


class PickupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        for obj, attr, value in [(pickup, "RUNS", root / "runs"),
                                  (pickup, "NOTICE_LEDGER", root / "notices.json"),
                                  (runtime, "MAIL_LEDGER", root / "send-ledger.json")]:
            hook = patch.object(obj, attr, value)
            hook.start()
            self.addCleanup(hook.stop)
        self.order = {"id": "gid://shopify/Order/123", "name": "#ORD123", "updatedAt": "v1",
                      "email": "customer@example.invalid", "shippingAddress": {"countryCode": "AU"}}
        self.item = {"outcome": "read", "checked_at": "now", "raw": {"order": {
            "order_id": 123, "customer": {"email": "customer@example.invalid"}}}, "tracking": {
            "requested_order_match": True, "expected_country_match": True, "supported_destination": True,
            "shipments": [{"status": "READY_FOR_PICKUP", "last_mile": {"url_verified": True,
                "carrier_url": "https://auspost.com.au/mypost/track/details/ABC123456",
                "carrier_name": "Australia Post", "tracking_number": "ABC123456"}}]}}
        self.ship = pickup.eligible_shipments(self.order, self.item)[0]

    def test_identity_and_verified_local_carrier_are_mandatory(self):
        for change in (lambda x: x["raw"]["order"].update(order_id=999),
                       lambda x: x["raw"]["order"]["customer"].update(email="other@example.invalid"),
                       lambda x: x["tracking"].update(expected_country_match=False),
                       lambda x: x["tracking"]["shipments"][0]["last_mile"].update(url_verified=False)):
            item = copy.deepcopy(self.item)
            change(item)
            with self.assertRaises(ValueError):
                pickup.eligible_shipments(self.order, item)

    def test_delivered_cancelled_refunded_and_missing_destination_do_not_qualify(self):
        delivered = copy.deepcopy(self.item)
        delivered["tracking"]["shipments"][0]["status"] = "DELIVERED"
        self.assertEqual(pickup.eligible_shipments(self.order, delivered), [])
        for changed in ({"cancelledAt": "now"}, {"displayFinancialStatus": "REFUNDED"}, {"shippingAddress": {}}):
            with self.assertRaises(ValueError):
                pickup.eligible_shipments({**self.order, **changed}, self.item)

    def failed_delivery(self):
        order = {**self.order, 'shippingAddress': {'countryCode': 'US'}}
        item = copy.deepcopy(self.item)
        item['tracking']['shipments'][0] = {'status': 'FAILED_ATTEMPT', 'last_mile': {
            'url_verified': True, 'carrier_name': 'GOFO', 'tracking_number': 'GFUS01077492240129',
            'carrier_url': 'https://www.gofo.com/us/track?searchID=GFUS01077492240129'}}
        return order, item

    def test_failed_attempt_has_gofo_contacts_and_full_last_mile_link(self):
        order, item = self.failed_delivery()
        ship = pickup.eligible_shipments(order, item)[0]
        self.assertEqual(ship['notice_type'], 'failed_attempt')
        body = pickup.body_for(order, [ship])
        for fact in ('#ORD123', '+1 949 688-6032', 'cs@mail.gofo.com', ship['carrier_url']):
            self.assertIn(fact, body)
        self.assertNotIn('ready for collection', body)
        self.assertNotIn('October 22', body)
        self.assertIn('arrange another delivery attempt', body)
        self.assertIn('Please contact the courier', body)
        self.assertNotIn('GOFO', body)
        self.assertNotIn('ask about collection', body)

    def test_collection_names_only_recognisable_carriers(self):
        for name, label in (('Australia Post', 'Australia Post tracking number'),
                            ('USPS', 'USPS tracking number'), ('Yanwen', 'Tracking number'),
                            ('A New Shipping Partner', 'Tracking number')):
            body = pickup.body_for(self.order, [dict(self.ship, carrier_name=name)])
            self.assertIn(f"{label}: {self.ship['tracking_number']}", body)
            if label == 'Tracking number':
                self.assertNotIn(name, body)

    def test_failed_attempt_refuses_unverified_or_other_carrier_details(self):
        order, item = self.failed_delivery()
        for fields in ({'url_verified': False}, {'carrier_name': 'Other'},
                       {'tracking_number': 'OTHER999'}, {'carrier_url': 'https://www.gofo.com/us/track'}):
            changed = copy.deepcopy(item)
            changed['tracking']['shipments'][0]['last_mile'].update(fields)
            with self.assertRaises(ValueError):
                pickup.eligible_shipments(order, changed)

    def test_pickup_notice_does_not_suppress_later_failed_attempt_notice(self):
        order, item = self.failed_delivery()
        failure = pickup.eligible_shipments(order, item)[0]
        item['tracking']['shipments'][0]['status'] = 'READY_FOR_PICKUP'
        collection = pickup.eligible_shipments(order, item)[0]
        self.assertNotEqual(failure['key'], collection['key'])
        sent = {'id': 'old', 'labels': ['SENT'], 'from': _public_support.expand('__SUPPORT_EMAIL__'), 'to': order['email'],
                'subject': _public_support.expand('Your __STORE_NAME__ order is ready for collection'),
                'body': 'Your parcel is ready for collection. ' + failure['tracking_number']}
        self.assertEqual(pickup.previous_notice([sent], order, failure), {'verified': [], 'review': []})
        sent['body'] = pickup.body_for(order, [failure])
        self.assertEqual(pickup.previous_notice([sent], order, failure)['verified'], ['old'])
        sent['body'] = sent['body'].replace('contact the courier', 'contact GOFO')
        self.assertEqual(pickup.previous_notice([sent], order, failure)['verified'], ['old'])

    def test_delivery_resolution_between_review_and_send_stops_notice(self):
        self.order, self.item = self.failed_delivery()
        self.ship = pickup.eligible_shipments(self.order, self.item)[0]
        run, path = self.seed_case()
        self.item['tracking']['shipments'][0]['status'] = 'DELIVERED'
        gmail = FakeGmail()
        self.send_patches(gmail)
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 0)
        self.assertEqual(json.loads(path.read_text())['status'], 'preflight_changed')

    def test_domestic_primary_auspost_requires_live_matching_pickup_evidence(self):
        item = copy.deepcopy(self.item)
        item["tracking"]["shipments"][0]["last_mile"] = {}
        physical = {"status": "READY_FOR_PICKUP", "tracking_number": "ABC123456",
            "carrier": {"name": "Australia Post", "code": "australia-post",
                "url": "https://auspost.com.au/mypost/track/details/ABC123456"},
            "checkpoints": [{"status": "READY_FOR_PICKUP"}]}
        item["raw"]["order"]["shipments"] = [physical]
        self.assertEqual(pickup.eligible_shipments(self.order, item), [self.ship])
        # Incorrect secondary carrier data must not displace verified AusPost.
        item["tracking"]["shipments"][0]["last_mile"] = {
            "url_verified": True, "carrier_name": "USPS", "tracking_number": "ABC123456",
            "carrier_url": "https://tools.usps.com/go/TrackConfirmAction?labels=ABC123456"}
        self.assertEqual(pickup.eligible_shipments(self.order, item), [self.ship])
        for change in (lambda s: s.update(checkpoints=[{"status": "INFO_RECEIVED"}]),
                       lambda s: s.update(status="DELIVERED"),
                       lambda s: s["carrier"].update(url="https://evil.invalid/ABC123456"),
                       lambda s: s["carrier"].update(url="https://auspost.com.au/OTHER999")):
            changed = copy.deepcopy(item)
            change(changed["raw"]["order"]["shipments"][0])
            with self.assertRaises(ValueError):
                pickup.eligible_shipments(self.order, changed)

    def test_duplicate_evidence_is_customer_shipment_and_notice_specific(self):
        sent = {"id": "old", "labels": ["SENT"], "from": _public_support.expand("__SUPPORT_EMAIL__"),
            "to": self.order["email"], "subject": _public_support.expand("Your __STORE_NAME__ order is ready for collection"),
            "body": "Your order is ready for collection. ABC123456"}
        self.assertEqual(pickup.previous_notice([sent], self.order, self.ship)["verified"], ["old"])
        for changed in ({"body": "Please review your purchase ABC123456"},
                        {"to": "someone@example.invalid"}, {"labels": ["DRAFT"]},
                        {"body": "Your order is ready for collection. DIFFERENT999"},
                        {"body": "Your order is not ready for collection. ABC123456"}):
            self.assertFalse(pickup.previous_notice([{**sent, **changed}], self.order, self.ship)["verified"])

    def test_incomplete_coverage_blocks_preparation_and_sending(self):
        with patch.object(pickup, "summary", return_value={"cwill_complete": False}):
            with self.assertRaises(RuntimeError):
                pickup.prepare("20260917T040805Z")
            with self.assertRaises(RuntimeError):
                pickup.send_batch("20260917T040805Z")

    def test_wrong_order_response_cannot_count_as_complete_coverage(self):
        run = "20260917T040805Z"
        folder = pickup.run_path(run)
        runtime.atomic_json(folder / "state.json", {"shopify_complete": True, "orders": 1})
        runtime.atomic_json(folder / "orders.json", [self.order])
        item = copy.deepcopy(self.item)
        item["raw"]["order"].update(order_id=999, order_number="#ORD999")
        runtime.atomic_json(folder / "tracking/123.json", item)
        report = pickup.summary(run)
        self.assertEqual(report["unread"], 0)
        self.assertFalse(report["cwill_complete"])
        self.assertEqual(report["identity_errors"], 1)

    def seed_case(self, status="approved"):
        run = "20260917T040805Z"
        folder = pickup.run_path(run)
        runtime.atomic_json(folder / "state.json", {"cutoff": "2026-08-18T00:00:00+00:00"})
        case = {"order_id": self.order["id"], "order_number": self.order["name"],
            "created_at": datetime.now(timezone.utc).isoformat(),
            "order_updated_at": "v1", "recipient": self.order["email"], "status": status,
            "pending_shipments": [self.ship], "context_hash": pickup.context_hash([]),
            "review": {"context_hash": pickup.context_hash([])}}
        path = folder / "cases/123.json"
        runtime.atomic_json(path, case)
        return run, path

    def send_patches(self, gmail, order=None, context=None):
        from contextlib import ExitStack
        stack = ExitStack()
        self.addCleanup(stack.close)
        for obj, attr, value in [(pickup, "summary", lambda _: {"cwill_complete": True}),
                                 (pickup, "mail_api", lambda: support),
                                 (support, "gmail_service", lambda: gmail),
                                 (pickup, "order_by_id", lambda _: order or self.order),
                                 (pickup, "fetch_one", lambda _: self.item),
                                 (pickup, "gmail_context", lambda *args: context or [])]:
            stack.enter_context(patch.object(obj, attr, value))

    def test_blocked_failed_attempt_requires_fresh_no_action_evidence_and_cannot_send(self):
        run, path = self.seed_case("blocked")
        case = json.loads(path.read_text())
        case.update(reason=pickup.UNSUPPORTED_FAILED_ATTEMPT, blocked_at=runtime.now_iso())
        runtime.atomic_json(path, case)
        evidence = path.parent.parent / "blocked-review/123.json"
        _, latest = self.failed_delivery()
        latest["raw"]["order"]["shipments"] = [{"tracking_number": "CWILL123"}]
        runtime.atomic_json(path.parent.parent / "refresh/123.json", latest)
        proof = {
            "order_id": case["order_id"], "checked_at": runtime.now_iso(),
            "disposition": "exclude_no_action", "evidence": "Exact tracker and shipment matched",
            "reason": "No customer action",
            "shipments": [{
                "source_tracking": "CWILL123", "carrier_name": "Australia Post",
                "carrier_url": "https://auspost.com.au/mypost/track/details/ABC123456",
                "consignment": "ABC123456", "event": "Onward transit",
            }],
        }
        for fields in ({"disposition": "withhold"}, {"order_id": "gid://shopify/Order/321"},
                       {"checked_at": "2026-01-01T00:00:00+00:00"}, {"evidence": ""},
                       {"shipments": []},
                       {"shipments": [{**proof["shipments"][0], "source_tracking": "OTHER"}]}):
            runtime.atomic_json(evidence, {**proof, **fields})
            with self.assertRaises(ValueError):
                pickup.review(run, ["123"], "exclude", "Verified carrier movement")
            self.assertEqual(json.loads(path.read_text())["status"], "blocked")

        runtime.atomic_json(evidence, proof)
        with self.assertRaises(ValueError):
            pickup.review(run, ["123"], "approve", "Do not approve a carrier block")
        gmail = FakeGmail()
        self.send_patches(gmail)
        pickup.review(run, ["123"], "exclude", "Verified carrier movement")
        reviewed = json.loads(path.read_text())
        self.assertEqual(reviewed["status"], "excluded_after_review")
        self.assertEqual(reviewed["review"]["carrier_evidence"]["proof"], proof)
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 0)
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_unreviewed_case_cannot_send(self):
        run, path = self.seed_case("needs_review")
        gmail = FakeGmail()
        self.send_patches(gmail)
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 0)

    def test_order_change_blocks_before_send_intent(self):
        run, path = self.seed_case()
        gmail = FakeGmail()
        self.send_patches(gmail, order={**self.order, "updatedAt": "v2"})
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 0)
        self.assertFalse(runtime.MAIL_LEDGER.exists())
        self.assertEqual(json.loads(path.read_text())["status"], "preflight_changed")

    def test_verify_sent_notice_uses_its_receipt_not_the_current_template(self):
        run, _ = self.seed_case()
        gmail = FakeGmail()
        self.send_patches(gmail)
        pickup.send_batch(run)
        with patch.object(pickup, 'body_for', side_effect=AssertionError('must not rerender sent copy')), \
             patch.object(pickup, 'summary', return_value={'cwill_complete': True, 'courtesy_candidate_orders': 1}):
            self.assertEqual(pickup.verify_run(run)['sent_copies_reverified'], 1)
        self.assertEqual(gmail.sends, 1)

    def test_order_aging_out_during_scan_is_not_sent(self):
        run, path = self.seed_case()
        case = json.loads(path.read_text())
        case["created_at"] = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        runtime.atomic_json(path, case)
        gmail = FakeGmail()
        self.send_patches(gmail)
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 0)
        self.assertFalse(runtime.MAIL_LEDGER.exists())

    def test_lost_response_reconciles_once_without_duplicate(self):
        run, path = self.seed_case()
        gmail = FakeGmail()
        gmail.lose_response = True
        self.send_patches(gmail)
        with self.assertRaises(TimeoutError):
            pickup.send_batch(run)
        self.assertEqual(gmail.sends, 1)
        self.assertEqual(json.loads(path.read_text())["status"], "send_unverified")
        gmail.lose_response = False
        pickup.send_batch(run)
        self.assertEqual(gmail.sends, 1)
        self.assertEqual(json.loads(path.read_text())["status"], "sent_verified")
        self.assertEqual(len(json.loads(pickup.NOTICE_LEDGER.read_text())["shipments"]), 1)


if __name__ == "__main__":
    unittest.main()
