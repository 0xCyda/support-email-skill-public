"""Gift-card resend safety and recovery. Shopify and Gmail are entirely fake."""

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
import json
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch

from test_support_hardening import customer_message, module

workflow = module('gift_card_workflow_test', 'support-gift-card-workflow.py')
support = workflow.support


class GiftCardResendTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name) / 'actions.json'
        self.service = MagicMock()
        self.parent = customer_message('current', 2000, 'person@example.invalid',
                                       'Please resend the gift card for #ORD12345.')
        self.parent['labelIds'] = ['INBOX']
        self.messages = [self.parent]
        self.order = {'id': 'gid://shopify/Order/1', 'name': '#ORD12345',
            'email': 'person@example.invalid', 'updatedAt': '2026-12-14T01:00:00Z',
            'cancelledAt': None, 'displayFinancialStatus': 'PAID',
            'customer': {'id': 'gid://shopify/Customer/2', 'email': 'person@example.invalid'},
            'lineItems': {'nodes': [{'id': 'gid://shopify/LineItem/3', 'currentQuantity': 1}],
                          'pageInfo': {'hasNextPage': False}}}
        self.card = {'id': 'gid://shopify/GiftCard/4', 'enabled': True, 'isRedeemable': True,
            'deactivatedAt': None, 'expiresOn': None, 'updatedAt': '2026-12-01T01:00:00Z',
            'balance': {'amount': '15.0', 'currencyCode': 'AUD'},
            'customer': copy.deepcopy(self.order['customer']),
            'order': {'id': self.order['id'], 'email': self.order['email']},
            'lineItem': {'id': 'gid://shopify/LineItem/3'}, 'recipientAttributes': None}
        self.context = {'complete': True, 'fingerprint': 'reviewed', 'threads': []}
        self.payload = {'thread_id': 'thread', 'message_id': 'current', 'order_number': 'ORD12345',
            'customer_context_fingerprint': 'reviewed', 'request_reviewed': True,
            'request_quote': 'Please resend the gift card for #ORD12345.'}
        self.mutations = 0
        for target, name, value in [
            (workflow, 'STATE', self.state),
            (workflow, 'thread_lock', lambda _: nullcontext()),
            (workflow.shopify, 'order_by_number', lambda _: copy.deepcopy(self.order)),
            (workflow.shopify, 'graphql', self.graphql),
            (support, 'thread_messages', lambda *a: self.messages),
            (support, 'customer_context', lambda *a: copy.deepcopy(self.context)),
            (support.support_protection, 'assert_thread_actionable', MagicMock()),
            (support.support_drafts, 'owned', MagicMock(return_value=None)),
            (support, 'send_verified', MagicMock(return_value={'id': 'confirmation', 'emails_sent': 0})),
            (support, 'file_completed_reply', MagicMock(side_effect=self.file)),
        ]:
            mocked = patch.object(target, name, value)
            mocked.start()
            self.addCleanup(mocked.stop)

    def graphql(self, query, variables, *, mutation=False):
        if mutation:
            self.mutations += 1
            return {'giftCardSendNotificationToCustomer': {'giftCard': {'id': self.card['id']}, 'userErrors': []}}
        if 'giftCards(' in query:
            return {'giftCards': {'nodes': [copy.deepcopy(self.card)], 'pageInfo': {'hasNextPage': False}}}
        if 'giftCard(' in query:
            return {'giftCard': copy.deepcopy(self.card)}
        return {'order': copy.deepcopy(self.order)}

    def file(self, *args):
        for message in self.messages:
            message['labelIds'] = [x for x in message.get('labelIds', []) if x != 'INBOX']

    def send(self, service, payload):
        record = workflow.read()['actions'][payload['gift_card_resend']['plan_id']]
        self.assertEqual(record['status'], 'accepted')
        self.messages.append(customer_message('confirmation', 3000, support.SUPPORT_EMAIL,
            payload['body'], to='person@example.invalid', sent=True))
        self.file()
        return {'status': 'sent', 'sent_message_id': 'confirmation', 'emails_sent': 1}

    def test_plan_never_sends(self):
        result = workflow.plan(self.service, self.payload)
        self.assertEqual(result['status'], 'planned')
        self.assertEqual(self.mutations, 0)

    def test_send_and_recovery_do_not_duplicate_notification_or_reply(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        with patch.object(support, 'send_reply', side_effect=self.send) as send:
            first = workflow.execute(self.service, key)
            again = workflow.execute(self.service, key)
        self.assertEqual((self.mutations, send.call_count), (1, 1))
        self.assertEqual(first['status'], 'confirmed')
        self.assertEqual((again['notifications_sent'], again['confirmation_emails_sent']), (0, 0))

    def test_unknown_shopify_response_is_never_retried(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        def lost(*args, **kwargs):
            self.assertEqual(workflow.read()['actions'][key]['status'], 'attempting')
            raise TimeoutError('Lost notification result')
        with patch.object(workflow.shopify, 'graphql', side_effect=lost), patch.object(support, 'send_reply') as send:
            # Replace only the notification call; pre-write reads still work.
            original = self.graphql
            workflow.shopify.graphql.side_effect = lambda q, v, **kw: lost(q, v, **kw) if kw.get('mutation') else original(q, v, **kw)
            with self.assertRaises(TimeoutError):
                workflow.execute(self.service, key)
            with self.assertRaisesRegex(RuntimeError, 'never automatically resend'):
                workflow.execute(self.service, key)
            send.assert_not_called()

    def test_confirmation_failure_never_repeats_shopify_send(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        with patch.object(support, 'send_reply', side_effect=RuntimeError('Temporary Gmail failure')):
            with self.assertRaises(RuntimeError):
                workflow.execute(self.service, key)
        with patch.object(support, 'send_reply', side_effect=self.send):
            self.assertEqual(workflow.execute(self.service, key)['status'], 'confirmed')
        self.assertEqual(self.mutations, 1)

    def test_card_recipient_and_order_mismatches_block(self):
        for field, value in [('enabled', False), ('isRedeemable', False),
                             ('balance', {'amount': '0', 'currencyCode': 'AUD'}),
                             ('order', {'id': 'gid://shopify/Order/999', 'email': self.order['email']}),
                             ('lineItem', {'id': 'gid://shopify/LineItem/999'})]:
            with self.subTest(field=field):
                card = {**self.card, field: value}
                with self.assertRaises(RuntimeError):
                    workflow.notification_route(self.order, card, 'person@example.invalid')
        self.card['order']['email'] = 'different@example.invalid'
        with self.assertRaisesRegex(RuntimeError, 'verified requester'):
            workflow.plan(self.service, self.payload)
        self.assertEqual(self.mutations, 0)

    def test_designated_recipient_and_purchaser_have_distinct_routes(self):
        self.card['recipientAttributes'] = {'recipient': {'id': 'gid://shopify/Customer/5',
                                                        'email': 'recipient@example.invalid'}}
        self.assertEqual(workflow.notification_route(self.order, self.card, 'recipient@example.invalid')[0],
                         'giftCardSendNotificationToRecipient')
        self.assertEqual(workflow.notification_route(self.order, self.card, 'person@example.invalid')[0],
                         'giftCardSendNotificationToCustomer')

    def test_multiple_cards_and_incomplete_pagination_block(self):
        original = self.graphql
        def duplicate(q, v, **kw):
            data = original(q, v, **kw)
            if 'giftCards' in data:
                data['giftCards']['nodes'] *= 2
            return data
        with patch.object(workflow.shopify, 'graphql', side_effect=duplicate):
            with self.assertRaisesRegex(RuntimeError, 'One exact order-linked'):
                workflow.plan(self.service, self.payload)
        def incomplete(q, v, **kw):
            data = original(q, v, **kw)
            if 'giftCards' in data:
                data['giftCards']['pageInfo'] = {'hasNextPage': True, 'endCursor': None}
            return data
        with patch.object(workflow.shopify, 'graphql', side_effect=incomplete):
            with self.assertRaisesRegex(RuntimeError, 'pagination incomplete'):
                workflow.plan(self.service, self.payload)

    def test_protection_drafts_new_message_and_order_races_block(self):
        with patch.object(support.support_protection, 'assert_thread_actionable', side_effect=RuntimeError('SOS')):
            with self.assertRaisesRegex(RuntimeError, 'SOS'):
                workflow.plan(self.service, self.payload)
        with patch.object(support.support_drafts, 'owned', side_effect=RuntimeError('Human draft')):
            with self.assertRaisesRegex(RuntimeError, 'Human draft'):
                workflow.plan(self.service, self.payload)
        key = workflow.plan(self.service, self.payload)['plan_id']
        self.order['updatedAt'] = '2026-12-14T02:00:00Z'
        with self.assertRaisesRegex(RuntimeError, 'changed after planning'):
            workflow.execute(self.service, key)
        self.messages.append(customer_message('new', 2500, 'person@example.invalid', 'Do not send it.'))
        with self.assertRaisesRegex(RuntimeError, 'Conversation changed'):
            workflow.execute(self.service, key)
        self.assertEqual(self.mutations, 0)

    def test_changed_context_archived_requests_and_missing_quote_block(self):
        self.context['fingerprint'] = 'changed'
        with self.assertRaisesRegex(RuntimeError, 'reviewed customer context'):
            workflow.plan(self.service, self.payload)
        self.context['fingerprint'] = 'reviewed'
        self.parent['labelIds'] = []
        with self.assertRaisesRegex(RuntimeError, 'live Inbox'):
            workflow.plan(self.service, self.payload)
        self.parent['labelIds'] = ['INBOX']
        self.payload['request_quote'] = 'A quote not present in the actual email.'
        with self.assertRaisesRegex(ValueError, 'authored request'):
            workflow.plan(self.service, self.payload)

    def test_rejected_or_incomplete_provider_response_never_confirms_or_retries(self):
        for response in [{'giftCard': {'id': self.card['id']}},
                         {'giftCard': None, 'userErrors': [{'code': 'INVALID', 'field': ['id'], 'message': 'Rejected'}]}]:
            with self.subTest(response=response):
                if self.state.exists():
                    self.state.unlink()
                key = workflow.plan(self.service, self.payload)['plan_id']
                def reject(q, v, **kw):
                    if kw.get('mutation'):
                        return {'giftCardSendNotificationToCustomer': response}
                    return self.graphql(q, v, **kw)
                with patch.object(workflow.shopify, 'graphql', side_effect=reject), patch.object(support, 'send_reply') as send:
                    with self.assertRaises(RuntimeError):
                        workflow.execute(self.service, key)
                    with self.assertRaisesRegex(RuntimeError, 'never automatically resend'):
                        workflow.execute(self.service, key)
                    send.assert_not_called()

    def test_future_scheduled_recipient_delivery_requires_review(self):
        self.card['recipientAttributes'] = {'recipient': {'email': 'recipient@example.invalid'},
                                           'sendNotificationAt': '2099-01-01T00:00:00Z'}
        with self.assertRaisesRegex(RuntimeError, 'scheduled in the future'):
            workflow.notification_route(self.order, self.card, 'recipient@example.invalid')

    def test_confirmation_requires_accepted_exact_journal(self):
        key = workflow.plan(self.service, self.payload)['plan_id']
        state = workflow.read()
        path = self.state.parent / 'STORE/SYSTEMS/email/support-gift-card-actions.json'
        path.parent.mkdir(parents=True)
        with patch.object(support, 'WORKSPACE', self.state.parent):
            path.write_text(json.dumps(state))
            body = state['actions'][key]['confirmation_body']
            with self.assertRaises(RuntimeError):
                support.verify_gift_card_completion(self.parent, 'thread', body, {'plan_id': key})
            state['actions'][key].update(status='accepted', accepted_at='now', provider_card_id=self.card['id'])
            path.write_text(json.dumps(state))
            support.verify_gift_card_completion(self.parent, 'thread', body, {'plan_id': key})
            with self.assertRaises(RuntimeError):
                support.verify_gift_card_completion(self.parent, 'other', body, {'plan_id': key})
            with self.assertRaises(RuntimeError):
                support.verify_gift_card_completion(self.parent, 'thread', body + 'Changed.', {'plan_id': key})


if __name__ == '__main__':
    unittest.main()
