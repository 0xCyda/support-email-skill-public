"""Carrier-choice and courier-date regressions. No external requests or sends."""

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
from datetime import datetime, timedelta
import unittest
from zoneinfo import ZoneInfo
from test_support_hardening import support, customer_message


class CourierDeliveryReplyTests(unittest.TestCase):
    def setUp(self):
        now = datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__')))
        self.start = (now + timedelta(days=1)).date()
        end = self.start + timedelta(days=1)
        self.parent = customer_message('p', 1000, 'Perry <customer@example.invalid>',
            'Is it possible to get order ORD12345 posted via AusPost?')
        self.url = 'https://auspost.com.au/mypost/track/details/36YPE325884201000931502'
        self.evidence = {'carrier_name': 'Australia Post', 'destination_country_code': 'AU',
            'order_number': 'ORD12345', 'tracking_number': '36YPE325884201000931502',
            'checked_at': now.isoformat(), 'rendered_match': True, 'order_tracking_match': True,
            'url': self.url, 'actual_event': 'Processing at facility, Example City',
            'estimated_delivery_start': self.start.isoformat(), 'estimated_delivery_end': end.isoformat(),
            'estimate_text': f'Expected {self.start.day} – {end.day} {self.start:%b}'}
        self.body = (f'Order ORD12345 is already with Australia Post. Australia Post estimates delivery '
            f'as early as {self.start.day} {self.start:%B}.\n{self.url}')

    def test_carrier_choice_requires_lookup_not_a_warehouse_wait(self):
        self.assertEqual(support.requested_delivery_carrier(self.parent), 'Australia Post')
        with self.assertRaises(ValueError):
            support.validate_courier_delivery_reply(self.parent, [self.parent], "We'll check with our warehouse.", None)

    def test_current_courier_date_and_link_are_accepted(self):
        support.validate_courier_delivery_reply(self.parent, [self.parent], self.body, self.evidence)

    def test_location_only_later_endpoint_or_missing_link_cannot_omit_eta(self):
        for body in ('Order ORD12345 is being processed in Example City by Australia Post.\n' + self.url,
                     self.body.replace(f'{self.start.day} {self.start:%B}', 'later next week'),
                     self.body.replace(self.url, ''), self.body + " We'll get back to you with an update."):
            with self.subTest(body=body), self.assertRaises(ValueError):
                support.validate_courier_delivery_reply(self.parent, [self.parent], body, self.evidence)

    def test_stale_mismatched_or_unverified_courier_source_is_rejected(self):
        for fields in ({'checked_at': (datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))) - timedelta(hours=1)).isoformat()},
                       {'rendered_match': False}, {'order_tracking_match': False},
                       {'tracking_number': 'OTHER99999'}, {'url': 'https://evil.invalid/track'},
                       {'destination_country_code': 'US'}):
            evidence = {**self.evidence, **fields}
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                support.validate_courier_delivery_reply(self.parent, [self.parent], self.body, evidence)

    def test_verified_no_published_date_is_not_an_inaccessible_lookup(self):
        evidence = {k:v for k,v in self.evidence.items() if not k.startswith('estimated_delivery')}
        with self.assertRaises(ValueError):
            support.validate_courier_delivery_reply(self.parent, [self.parent], self.body, evidence)
        evidence['estimate_status'] = 'not_published'
        support.validate_courier_delivery_reply(self.parent, [self.parent], self.body, evidence)

    def test_quoted_carrier_question_is_not_the_latest_request(self):
        parent = customer_message('p', 1000, 'Customer <customer@example.invalid>',
            'Thanks!\n\nOn Wednesday someone wrote:\nCan you send it via AusPost?')
        self.assertIsNone(support.requested_delivery_carrier(parent))

    def test_pre_purchase_carrier_question_does_not_require_a_parcel(self):
        parent = customer_message('p', 1000, 'Customer <customer@example.invalid>',
            'Can you ship via AusPost if I place an order?')
        support.validate_courier_delivery_reply(parent, [parent], 'Our shipping options depend on your destination.', None)

    def test_delivery_complaint_is_not_a_carrier_choice(self):
        parent = customer_message('p', 1000, 'Customer <customer@example.invalid>', 'Australia Post says delivered but I cannot find it.')
        self.assertIsNone(support.requested_delivery_carrier(parent))
