"""Receipt-only follow-ups retain explicit, freshly verified order evidence."""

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
from unittest.mock import patch
from test_support_hardening import workflow, customer_message


class ExchangeContextTests(unittest.TestCase):
    def setUp(self):
        self.parent = customer_message('def', 2000, 'Test <test@example.invalid>', 'Return receipt attached')
        self.source = customer_message('abc', 1000, 'Test <test@example.invalid>', 'Found the order ORD12345')
        self.record = {'mode': 'exchange', 'order_number': 'ORD12345', 'customer_context_fingerprint': 'fresh',
                       'order_context_evidence': {'thread_id': 'aaa', 'message_id': 'abc', 'same_issue_verified': True}}
        self.context = {'complete': True, 'fingerprint': 'fresh', 'threads': [
            {'thread_id': 'aaa', 'messages': [], 'earlier_messages_omitted': 0}]}
        self.order = {'order_number': 'ORD12345'}

    def matches(self):
        with patch.object(workflow.support, 'thread_messages', return_value=[self.source]):
            return workflow.exchange_order_context_matches(None, self.parent, self.record, self.order, self.context)

    def test_explicit_earlier_same_customer_order_reference(self):
        self.assertTrue(self.matches())

    def test_missing_review_stale_context_wrong_order_and_wrong_mode_fail_closed(self):
        original = copy.deepcopy(self.record)
        for change in ({'order_context_evidence': None}, {'customer_context_fingerprint': 'stale'},
                       {'mode': 'direct'}, {'order_number': 'ORD99999'}):
            self.record = {**original, **change}
            self.assertFalse(self.matches())

    def test_other_sender_newer_message_and_multiple_references_fail_closed(self):
        for sender, stamp, body in [('Other <other@example.invalid>', 1000, 'ORD12345'),
                                    ('Test <test@example.invalid>', 3000, 'ORD12345'),
                                    ('Test <test@example.invalid>', 1000, 'ORD12345 or ORD99999')]:
            self.source = customer_message('abc', stamp, sender, body)
            self.assertFalse(self.matches())

    def test_incomplete_history_fails_closed(self):
        self.context['threads'][0]['earlier_messages_omitted'] = 1
        self.assertFalse(self.matches())

