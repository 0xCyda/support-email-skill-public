"""No-network checks for weekend boundaries and operator-forward binding."""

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
import base64
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from test_support_hardening import workflow


class WeekendTests(unittest.TestCase):
    def test_awst_boundaries(self):
        for value, expected in [
            ('2026-09-11T16:59:59+08:00', False),
            ('2026-09-11T09:00:00Z', True),
            ('2026-09-12T00:00:00+08:00', True),
            ('2026-09-13T23:59:59+08:00', True),
            ('2026-09-14T11:59:59+08:00', True),
            ('2026-09-14T12:00:00+08:00', False),
        ]:
            with self.subTest(value=value):
                self.assertEqual(workflow.weekend_direct_window(value), expected)

    def test_exact_forward_projection_and_tamper_rejection(self):
        body = 'Forwarded request'
        parent = {'id': 'abc', 'payload': {'headers': [{'name': 'From', 'value': 'operator@example.com'}],
                  'mimeType': 'text/plain', 'body': {'data': base64.urlsafe_b64encode(body.encode()).decode()}}}
        record = {'gmail_thread_id': 'abc', 'order_number': 'ORD123'}
        approval = dict(gmail_message_id='abc', **record, operator_message_id='123',
                        forwarded_by='operator@example.com', body_sha256=hashlib.sha256(body.encode()).hexdigest(),
                        customer_from='Customer <customer@example.com>', request_text='Please change to AU10')
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'approvals.json'
            path.write_text(json.dumps([approval]))
            with patch.object(workflow, 'FORWARD_APPROVALS', path):
                projected = workflow.approved_forward(parent, record)
                self.assertEqual(workflow.support.customer_identity(projected), 'customer@example.com')
                self.assertEqual(workflow.support.customer_identity(parent), 'operator@example.com')
                parent['payload']['body']['data'] = base64.urlsafe_b64encode(b'changed').decode()
                with self.assertRaises(RuntimeError):
                    workflow.approved_forward(parent, record)


if __name__ == '__main__':
    unittest.main()
