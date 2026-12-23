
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
from datetime import datetime, timezone, timedelta
from unittest.mock import patch

import test_support_protection
from test_support_hardening import support, customer_message


class AddressClarificationTests(unittest.TestCase):
    def setUp(self):
        test_support_protection.AngryRefundProtectionTests.setUp(self)
        self.messages[:] = [customer_message('request', 1000, 'person@example.invalid',
            'I am having trouble with the shipping place. I want this resolved. If not refund my money. This is unacceptable.')]
        self.messages[0]['labelIds'] = ['INBOX']
        self.evidence = {'checked_at': datetime.now(timezone.utc).isoformat(),
            'order_number': 'ORD123', 'tracking_number': 'YT123456789',
            'url': _public_support.expand('https://__STORE_DOMAIN__/apps/parcelpanel?nums=YT123456789'),
            'actual_event': 'Incorrect/Insufficient Address, Additional Details Required for Delivery',
            'rendered_match': True, 'current_exception': True, 'reviewed_address_resolution': True,
            'suggested_address': '10 Example Rd\nExampletown MD 12345\nUnited States',
            'address_check_url': 'https://www.google.com/maps/search/10+Example+Rd',
            'address_check_reviewed': True}
        self.order = {'id': 'gid://shopify/Order/123', 'name': '#ORD123',
            'email': 'person@example.invalid', 'customer': {'firstName': 'Test'},
            'shippingAddress': {'firstName': 'Test', 'address1': '10 Example Rd',
                'city': 'Other Town', 'provinceCode': 'DE', 'zip': '19973', 'countryCode': 'US'}}
        self.tracking = {'order': {'fulfillments': [{'trackingInfo': [{'number': 'YT123456789'}]}]}}

    def body(self, evidence=None):
        with patch.object(support.support_shopify, 'graphql', return_value=self.tracking):
            return support.address_clarification_body(self.messages[0], self.messages,
                self.evidence if evidence is None else evidence, self.order)

    def test_compares_addresses_without_claiming_correction_or_payment(self):
        body = self.body()
        self.assertIn('Other Town DE 19973', body)
        self.assertIn('Exampletown MD 12345', body)
        self.assertIn('Which address is correct?', body)
        self.assertNotIn('refund', body.lower())
        self.assertTrue(support.owner_refund_review(self.messages))

    def test_unsupported_tracking_and_stale_or_unreviewed_evidence_block(self):
        for changes in ({'actual_event': 'Out for delivery'},
                        {'tracking_number': 'OTHER123'}, {'rendered_match': False},
                        {'address_check_reviewed': False},
                        {'checked_at': (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.body({**self.evidence, **changes})

    def test_missing_address_fields_are_a_question_not_a_blocker(self):
        self.order['shippingAddress'].pop('zip')
        body = self.body({k: v for k, v in self.evidence.items() if k != 'suggested_address'})
        self.assertIn('Other Town DE', body)
        self.assertIn('Please confirm the full delivery address', body)
        self.assertNotIn('None', body)

    def test_unconditional_refund_cancellation_and_disputes_stay_held(self):
        for text in ('This is unacceptable. Refund my money.',
                     'Cancel my order. If not refund my money.',
                     'I raised a chargeback. If not refund my money.',
                     'Fix this or refund me immediately.'):
            with self.subTest(text=text):
                self.messages[:] = [customer_message('request', 1000, 'person@example.invalid', text)]
                with self.assertRaises(RuntimeError):
                    self.body()

    def test_send_authority_is_only_send_and_never_releases_hold(self):
        payload = {'thread_id': 'thread', 'message_id': 'request',
            'customer_context_fingerprint': 'current', 'address_clarification_evidence': self.evidence}
        held = {'message_id': 'request', 'customer_context_fingerprint': 'current',
                'blocking_reason': 'angry_refund'}
        def send(service, generated):
            self.assertTrue(service.owner_authorizer(service, 'thread', 'send'))
            self.assertFalse(service.owner_authorizer(service, 'thread', 'modify'))
            self.assertFalse(service.owner_authorizer(service, 'other-thread', 'send'))
            self.assertTrue(generated['_address_clarification'])
            self.assertIn('Which address is correct?', generated['body'])
            return {'status': 'sent'}
        with patch.object(support, 'check_customer_context', return_value={'complete': True, 'fingerprint': 'current'}), \
             patch.object(support.support_cases, 'read', return_value={'cases': {support.action_id('thread'): held}}), \
             patch.object(support.support_cases, 'atomic_json') as write_state, \
             patch.object(support.support_shopify, 'order_by_number', return_value=self.order), \
             patch.object(support.support_shopify, 'graphql', return_value=self.tracking), \
             patch.object(support, '_send_reply', side_effect=send):
            self.assertEqual(support.send_address_clarification(self.service, payload)['status'], 'sent')
            self.assertIsNone(self.service.owner_authorizer)
            write_state.assert_not_called()
            held['message_id'] = 'older'
            with self.assertRaisesRegex(RuntimeError, 'older or unrelated'):
                support.send_address_clarification(self.service, payload)

    def test_sender_retains_inbox_instead_of_filing_address_question_as_resolved(self):
        payload = {'thread_id': 'thread', 'message_id': 'request', 'send_authorized': True,
            'resolution_status': 'verified', 'escalation_required': False,
            'body': self.body(), 'labels': [], '_address_clarification': True}
        with patch.object(support.support_drafts, 'owned', return_value=None), \
             patch.object(support, 'check_customer_context'), \
             patch.object(support.support_warehouse_inquiries, 'guard_customer_send'), \
             patch.object(support.support_confirmation_evidence, 'enforce', return_value=[]), \
             patch.object(support, 'build_reply_message', return_value={}), \
             patch.object(support, 'send_verified', return_value={'id': 'sent-question', 'emails_sent': 1}), \
             patch.object(support, 'file_completed_reply') as filing:
            result = support._send_reply(self.service, payload)
        self.assertEqual(result['status'], 'sent')
        self.assertTrue(result['address_confirmation_pending'])
        self.assertEqual(result['labels_applied'], [])
        filing.assert_not_called()


if __name__ == '__main__':
    unittest.main()
