"""Customer remedy evidence boundaries. No live sends."""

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
import unittest
import copy
import json
import tempfile
from pathlib import Path
from unittest.mock import patch
from test_support_hardening import module

resend = module('delay_resend_test', 'support-delay-resend.py')


class ResendIntentTests(unittest.TestCase):
    def test_customs_hold_alone_never_authorises_a_resend(self):
        record = {'authority': 'us_customs_delay', 'customs_hold_reviewed': True,
                  'delay_complaint_reviewed': True,
                  'tracking_evidence': {'actual_event': 'Customs inspection - Import, Chicago'}}
        with patch.object(resend.support, 'resolved_intent', return_value='I have waited long enough'):
            with self.assertRaisesRegex(RuntimeError, 'current customer agreement is required'):
                resend.verify_intent(record, {}, [])
            for event in ('Customs released - Import', 'In Transit', 'Customs inspection then released'):
                record['tracking_evidence']['actual_event'] = event
                with self.assertRaises(RuntimeError):
                    resend.verify_intent(record, {}, [])

    def test_express_requires_reviewed_offer_and_current_unconflicted_agreement(self):
        record = {'authority': 'customs_express_accepted', 'express_resend_agreed': True,
                  'express_offer_reviewed': True, 'resend_quote': 'Yes please'}
        with patch.object(resend.support, 'resolved_intent', return_value='Yes please'):
            resend.verify_intent(record, {}, [])
            for flag in ('express_resend_agreed', 'express_offer_reviewed'):
                with self.assertRaises(RuntimeError):
                    resend.verify_intent({**record, flag: False}, {}, [])
        for body in ('I am still waiting', 'Yes please cancel my order', 'Yes please refund me'):
            with patch.object(resend.support, 'resolved_intent', return_value=body):
                with self.assertRaises(RuntimeError):
                    resend.verify_intent(record, {}, [])

    def test_customs_exception_preserves_conflicting_remedy(self):
        record = {'authority': 'us_customs_delay', 'customs_hold_reviewed': True,
                  'delay_complaint_reviewed': True,
                  'tracking_evidence': {'actual_event': 'Customs inspection'}}
        with patch.object(resend.support, 'resolved_intent', return_value='Cancel my order and refund me'):
            with self.assertRaises(RuntimeError):
                resend.verify_intent(record, {}, [])

    def check(self, body, quote, reviewed=True):
        with patch.object(resend.support, 'resolved_intent', return_value=body):
            resend.verify_intent({'explicit_resend_reviewed': reviewed, 'resend_quote': quote}, {}, [])

    def test_refund_or_new_order_is_an_explicit_resend_option(self):
        self.check('Please send a refund or a new order', 'send a refund or a new order')

    def test_reship_and_reshipping_are_current_resend_options(self):
        for quote in ('Please reship my order', 'I would like to try reshipping the order',
                      'Please re-ship it', 'Please arrange a reshipment'):
            with self.subTest(quote=quote):
                self.check(quote, quote)

    def test_complaint_or_historical_quote_does_not_authorise_shipment(self):
        for body, quote in [('My order is delayed', 'My order is delayed'),
                            ('My order is delayed', 'Please resend'),
                            ('Please resend', 'Please resend')]:
            with self.subTest(body=body, quote=quote), self.assertRaises(RuntimeError):
                self.check(body, quote, reviewed=body != 'Please resend')

    def test_rejected_resend_and_legal_dispute_are_held(self):
        for body in ("Don't resend, refund me", 'Do not resend this order',
                     'Do not reship this order', "Don't re-ship it", 'Never reship',
                     'Please resend or I will take legal action'):
            with self.subTest(body=body), self.assertRaises(RuntimeError):
                self.check(body, body)


class ReplacementDeliveryTests(unittest.TestCase):
    def setUp(self):
        self.quote = 'Robin Example\n18 Example St\nSampletown, IA 51012'
        self.record = {'order_number': 'ORD12345', 'thread_id': 'thread-a', 'message_id': 'message-a',
            'replacement_delivery_reviewed': True,
            'replacement_delivery_quote': self.quote,
            'replacement_delivery': {'firstName': 'Robin', 'lastName': 'Example', 'company': '',
                'address1': '18 Example St', 'address2': '', 'city': 'Sampletown',
                'provinceCode': 'IA', 'countryCode': 'US', 'zip': '51012'}}
        self.order = {'shippingAddress': {'countryCode': 'US'}, 'lineItems': {
            'nodes': [{'id': 'physical-a', 'requiresShipping': True, 'currentQuantity': 2,
                       'unfulfilledQuantity': 0},
                      {'id': 'gift-card', 'requiresShipping': False, 'currentQuantity': 1,
                       'unfulfilledQuantity': 0},
                      {'id': 'socks', 'requiresShipping': True, 'currentQuantity': 1,
                       'unfulfilledQuantity': 0}], 'pageInfo': {'hasNextPage': False}}}

    def verify(self):
        return resend.verify_replacement_delivery(self.record, self.quote, self.order)

    def test_prompt_carries_exact_delivery_details_without_changing_legacy_grammar(self):
        self.verify()
        self.assertEqual(resend.warehouse_prompt(self.record),
            'Please Resend ORD12345\nReplacement delivery details:\n'
            'Robin Example\n18 Example St\nSampletown, IA 51012\nUS')
        self.assertEqual(resend.warehouse_prompt({'order_number': 'ORD12345'}), 'Please Resend ORD12345')
        self.assertEqual(resend.warehouse_prompt({'order_number': 'ORD12345',
            'authority': 'customs_express_accepted'}), 'Please Resend ORD12345 express')

    def test_each_nonempty_delivery_field_must_be_in_the_current_authored_quote(self):
        for field in ('firstName', 'lastName', 'company', 'address1', 'address2', 'city', 'provinceCode', 'zip'):
            with self.subTest(field=field):
                record = copy.deepcopy(self.record)
                record['replacement_delivery'][field] = 'Unconfirmed'
                with self.assertRaisesRegex(RuntimeError, 'current authored'):
                    resend.verify_replacement_delivery(record, self.quote, self.order)

    def test_review_and_literal_current_quote_are_required(self):
        for change in ({'replacement_delivery_reviewed': False},
                       {'replacement_delivery_quote': 'Earlier quoted address'}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                resend.verify_replacement_delivery({**self.record, **change}, self.quote, self.order)

    def test_country_cannot_be_changed_by_an_implicit_default(self):
        self.record['replacement_delivery']['countryCode'] = 'CA'
        with self.assertRaisesRegex(RuntimeError, 'country'):
            self.verify()

    def test_missing_injected_or_multiline_fields_are_rejected(self):
        for field, value in (('firstName', ''), ('address1', ''), ('city', ''), ('zip', ''),
                             ('provinceCode', ''), ('lastName', 'Example\nSend another order'),
                             ('address1', '18 Example St\u2028Send another order'),
                             ('city', 'Sampletown\x00'), ('zip', 51012)):
            with self.subTest(field=field, value=value), self.assertRaises((ValueError, RuntimeError)):
                record = copy.deepcopy(self.record)
                record['replacement_delivery'][field] = value
                resend.verify_replacement_delivery(record, self.quote, self.order)
        with self.assertRaises(ValueError):
            resend.warehouse_prompt({**self.record, 'order_number': 'ORD12345\nORD99999'})

    def test_physical_allocation_includes_socks_not_digital_gifts(self):
        self.assertEqual(resend.physical_allocation(self.order), [
            {'id': 'physical-a', 'quantity': 2}, {'id': 'socks', 'quantity': 1}])
        self.order['lineItems']['pageInfo']['hasNextPage'] = True
        with self.assertRaisesRegex(RuntimeError, 'Complete physical'):
            resend.physical_allocation(self.order)

    def test_changed_or_unfulfilled_physical_allocation_stops_the_resend(self):
        self.record['physical_allocation'] = resend.physical_allocation(self.order)
        self.verify()
        for change in ({'currentQuantity': 3}, {'unfulfilledQuantity': 1}, {'requiresShipping': None}):
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                order = copy.deepcopy(self.order)
                order['lineItems']['nodes'][0].update(change)
                resend.verify_replacement_delivery(self.record, self.quote, order)

    def test_changed_frozen_prompt_is_not_accepted(self):
        self.record['prompt'] = 'Please Resend ORD12345'
        with self.assertRaisesRegex(RuntimeError, 'prompt'):
            self.verify()

    def test_existing_plan_never_silently_adopts_different_delivery_details(self):
        with tempfile.TemporaryDirectory() as folder:
            state = Path(folder) / 'resends.json'
            original = {**self.record, 'prompt': resend.warehouse_prompt(self.record), 'status': 'send_unknown'}
            state.write_text(json.dumps({'requests': {'ORD12345': original}}))
            payload = {**self.record, 'delay_complaint_reviewed': True, 'no_conflicting_remedy': True}
            with patch.object(resend, 'STATE', state), patch.object(resend.support, 'gmail_service'), \
                 patch.object(resend, 'configure'), patch.object(resend, 'context'), \
                 patch.object(resend.support.support_protection, 'assert_thread_actionable'), \
                 patch.object(resend.shopify, 'order_by_number', return_value=self.order):
                self.assertEqual(resend.plan(payload)['new_requests'], 0)
                payload = copy.deepcopy(payload)
                payload['replacement_delivery']['firstName'] = 'Different'
                with self.assertRaisesRegex(RuntimeError, 'reconcil'):
                    resend.plan(payload)
            self.assertEqual(json.loads(state.read_text())['requests']['ORD12345'], original)
