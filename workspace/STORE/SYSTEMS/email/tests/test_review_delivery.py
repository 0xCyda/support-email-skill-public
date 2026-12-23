"""No-send migration regression checks."""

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
import sys
import unittest
from pathlib import Path
from datetime import timedelta
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_delivery as r


def order(oid='1', age=10, created=20):
    return {'id': 'gid://shopify/Order/' + oid, 'name': '#ORD1', 'email': 'test@example.invalid',
            'createdAt': (r.CUTOVER-timedelta(days=created)).isoformat(),
            'displayFinancialStatus': 'PAID', 'displayFulfillmentStatus': 'FULFILLED',
            'fulfillments': [{'status': 'SUCCESS', 'displayStatus': 'DELIVERED',
                              'requiresShipping': True,
                              'deliveredAt': (r.CUTOVER-timedelta(days=age)).isoformat()}]}


class DeliveryTests(unittest.TestCase):
    def test_split_shipment_uses_last_delivery(self):
        o = order()
        o['fulfillments'] += order(age=2)['fulfillments']
        self.assertEqual(r.due_at(o), r.CUTOVER+timedelta(days=5))
        self.assertEqual(r.classify([o], {}, r.CUTOVER)[1]['scheduled'], 1)

    def test_missing_delivery_and_partial_order_wait(self):
        for field, value in [('deliveredAt', None), ('displayStatus', 'IN_TRANSIT')]:
            o = order(); o['fulfillments'][0][field] = value
            self.assertIsNone(r.due_at(o))
        o = order(); o['displayFulfillmentStatus'] = 'PARTIALLY_FULFILLED'
        self.assertIsNone(r.due_at(o))

    def test_cancelled_shipment_does_not_block(self):
        o = order(); o['fulfillments'].append({'status': 'CANCELLED'})
        self.assertIsNotNone(r.due_at(o))

    def test_sent_history_and_old_pending_preserved(self):
        o = order(age=100, created=130)
        self.assertFalse(r.classify([o], {}, r.CUTOVER)[0])
        self.assertEqual(len(r.classify([o], {'pending_order_ids':['1']}, r.CUTOVER)[0]), 1)
        self.assertFalse(r.classify([o], {'sent':{'1':{}}}, r.CUTOVER)[0])
        self.assertEqual(len(r.classify([o], {'historical_catchup':'all'}, r.CUTOVER)[0]), 1)

    def test_old_order_recent_delivery_and_no_expiry(self):
        o = order(age=10, created=130)
        self.assertEqual(len(r.classify([o], {}, r.CUTOVER)[0]), 1)
        self.assertEqual(len(r.classify([o], {}, r.CUTOVER+timedelta(days=500))[0]), 1)

    def test_exact_seven_day_boundary(self):
        o = order(age=7)
        self.assertFalse(r.classify([o], {}, r.CUTOVER-timedelta(seconds=1))[0])
        self.assertEqual(len(r.classify([o], {}, r.CUTOVER)[0]), 1)

    def test_daily_count_uses_awst_date(self):
        state = {'sent': {'1': {'sent_at':'2026-09-16T15:59:59+00:00'},
                          '2': {'sent_at':'2026-09-16T16:00:00+00:00'},
                          '3': {'sent_at':'2026-09-17T15:59:59+00:00'}}}
        self.assertEqual(r.daily_sent(state, r.CUTOVER), 2)

    def test_missing_pending_fails_closed(self):
        with patch.object(r, 'all_orders', return_value=[]):
            with self.assertRaises(RuntimeError): r.discover({'pending_order_ids':['1']})

    def test_discovery_reads_all_pages(self):
        pages = [{'orders': {'nodes':[order(str(n))], 'pageInfo':{
            'hasNextPage':n==1, 'endCursor':str(n)}}} for n in (1,2)]
        with patch.object(r, 'graphql', side_effect=pages) as api:
            self.assertEqual(len(r.all_orders()), 2)
        self.assertEqual(api.call_args_list[1].args[1], {'cursor':'1'})


if __name__ == '__main__':
    unittest.main()
