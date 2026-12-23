"""No-network checks for US customer-link exclusions and existing link gates."""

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
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch


SOURCE = Path(__file__).resolve().parents[3] / "API/parcelpanel/parcelpanel-tracking.py"
SPEC = importlib.util.spec_from_file_location("parcelpanel_routing", SOURCE)
tracking = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tracking)


class USLastMilePolicyTests(unittest.TestCase):
    def result(self, code, name, url, country="US", expected="US"):
        payload = {"order": {"order_number": "ORD1",
                            "shipping_address": {"country_code": country},
                            "shipments": [{"last_mile": {"carrier_code": code,
                                                         "carrier_name": name,
                                                         "carrier_url": url}}]}}
        return tracking.privacy_safe_result(payload, expected, "ORD1", None)["shipments"][0]["last_mile"]

    def test_excluded_carriers_are_blocked_even_if_domain_is_verified(self):
        for code, name in [("uniuni", "Uni Uni"), ("speedx", "SpeedX"), ("swiftx", "SWIFT-X")]:
            with self.subTest(carrier=code), patch.dict(tracking.OFFICIAL_CARRIER_DOMAINS,
                                                      {code: {"carrier.example"}}):
                result = self.result(code, name, "https://carrier.example/track/123")
                self.assertFalse(result["url_verified"])
                self.assertIsNone(result["carrier_url"])
                self.assertIn("excluded by owner policy", result["verification_reason"])
        self.assertFalse(self.result("", "Uni Uni", "https://uniuni.com/track/123")["url_verified"])

    def test_eligible_usps_link_remains_available_without_first_scan(self):
        result = self.result("usps", "USPS", "https://tools.usps.com/go/TrackConfirmAction?tLabels=123")
        self.assertTrue(result["url_verified"])
        self.assertIsNotNone(result["carrier_url"])

    def test_non_us_carrier_policy_is_unchanged(self):
        result = self.result("uniuni", "UniUni", "https://uniuni.com/track/123", "CA", "CA")
        self.assertTrue(result["url_verified"])

    def test_domain_and_destination_verification_remain_required(self):
        self.assertFalse(self.result("usps", "USPS", "https://usps.com.example/123")["url_verified"])
        self.assertFalse(self.result("usps", "USPS", "https://usps.com/123", expected="AU")["url_verified"])


if __name__ == "__main__":
    unittest.main()
