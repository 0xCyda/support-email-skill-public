"""No-send continuation regressions: keep ordinary duplicate guards and changed-intent holds."""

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
import importlib.util
import unittest
from contextlib import nullcontext
from datetime import datetime, timezone, timedelta
from pathlib import Path
from unittest.mock import patch
from test_support_hardening import customer_message

ROOT=Path(__file__).resolve().parents[1]
spec=importlib.util.spec_from_file_location('tracking_followup_test',ROOT/'support-tracking-followup.py')
flow=importlib.util.module_from_spec(spec);spec.loader.exec_module(flow)


class TrackingFollowupTests(unittest.TestCase):
    def setUp(self):
        self.parent=customer_message('a',1000,'customer@example.com','Where is order ORD12345?')
        self.sent=customer_message('s',2000,flow.support.SUPPORT_EMAIL,'Order ORD12345 is delayed.',to='customer@example.com',sent=True)
        self.case={'thread_id':'test','message_id':'a','disposition':'waiting_tracking','blocking_reason':'delivery_update_promised','tracking_reply_message_id':'s'}
        self.payload={'thread_id':'test','message_id':'a','previous_reply_message_id':'s','customer_context_fingerprint':'fp',
            'tracking_evidence':{'order_number':'ORD12345','destination_country_code':'AU','url':_public_support.expand('https://__STORE_DOMAIN__/apps/parcelpanel?nums=TEST'),
                'checked_at':datetime.now(timezone.utc).isoformat(),'rendered_match':True,'actual_event':'Item processed in Example City',
                'status':'IN_TRANSIT','eta':'Tomorrow','eta_source_url':'https://auspost.com.au/mypost/track/details/TEST',
                'estimated_delivery_start':(datetime.now(timezone.utc)+timedelta(days=1)).date().isoformat()},
            'next_action':'Review actual delivery next run','send_update':True,'send_authorized':True,'resolution_status':'verified','escalation_required':False,
            'reviewed_no_prior_auspost_estimate':True,
            'body':_public_support.expand('Australia Post estimates delivery tomorrow for order #ORD12345. Track: https://__STORE_DOMAIN__/apps/parcelpanel?nums=TEST\n\nRegards,\n__SIGNATURE_NAME__')}

    def invoke(self,messages,payload=None,case=None,order=None):
        import support_shopify
        with patch.object(flow,'thread_lock',return_value=nullcontext()), patch.object(flow.support.support_cases,'read',return_value={'cases':{flow.action_id('test'):case or self.case}}), \
             patch.object(flow.support,'thread_messages',return_value=messages), patch.object(flow.support,'check_customer_context',return_value={'complete':True,'fingerprint':'fp'}), \
             patch.object(support_shopify,'order_by_number',return_value=order or {'name':'#ORD12345','email':'customer@example.com','shippingAddress':{'countryCode':'AU'}}), \
             patch.object(flow,'send_verified',return_value={'id':'new','emails_sent':1}) as send, \
             patch.object(flow.support,'customer_context',return_value={'complete':True,'fingerprint':'fp2'}), \
             patch.object(flow.support.support_protection,'assert_thread_actionable'), \
             patch.object(flow.support.support_cases,'record',side_effect=lambda p:{'disposition':p['disposition']}) as record, \
             patch.object(flow.support,'file_tracking_reply'), \
             patch.object(flow.support,'file_completed_reply',
                          return_value={'status':'completed_reply_archived','archived':True}) as file_completed, \
             patch.object(flow.support,'followup_label_id',return_value=None):
            result=flow.followup(object(),payload or self.payload)
            if result.get('delivery_resolved'):
                file_completed.assert_called_once()
                self.assertEqual(file_completed.call_args.args[1:], ('test', 'a', result['sent_message_id']))
                record.assert_not_called()
                return result,send.call_count,None
            return result,send.call_count,record.call_args.args[0]

    def test_one_evidence_bound_update_keeps_delivery_obligation(self):
        result,sends,record=self.invoke([self.parent,self.sent])
        self.assertEqual(result['emails_sent'],1);self.assertEqual(sends,1)
        self.assertEqual(record['tracking_reply_message_id'],'new');self.assertIn('tracking_event_key',record)

    def test_changed_customer_request_and_stale_observation_stop_send(self):
        newer=customer_message('b',3000,'customer@example.com','Please cancel and refund me.')
        with self.assertRaises(ValueError): self.invoke([self.parent,self.sent,newer])
        stale=copy.deepcopy(self.payload)
        stale['tracking_evidence']['checked_at']=(datetime.now(timezone.utc)-timedelta(minutes=20)).isoformat()
        with self.assertRaises(ValueError): self.invoke([self.parent,self.sent],stale)
        other=copy.deepcopy(self.payload);other['tracking_evidence']['destination_country_code']='US'
        with self.assertRaises(RuntimeError): self.invoke([self.parent,self.sent],other)

    def test_same_event_refreshes_context_without_duplicate_email(self):
        e=self.payload['tracking_evidence'];case={**self.case,'tracking_event_key':flow.action_id(e['order_number'],e['url'],e['actual_event'],e.get('eta'))}
        result,sends,record=self.invoke([self.parent,self.sent],case=case)
        self.assertEqual(sends,0);self.assertEqual(result['emails_sent'],0);self.assertEqual(record['tracking_reply_message_id'],'s')

    def test_newer_support_reply_requires_reconciliation(self):
        newer=customer_message('new',3000,flow.support.SUPPORT_EMAIL,'Another verified update.',to='customer@example.com',sent=True)
        with self.assertRaises(RuntimeError): self.invoke([self.parent,self.sent,newer])

    def test_interstate_scan_without_date_records_without_sending(self):
        payload=copy.deepcopy(self.payload)
        payload['tracking_evidence'].pop('eta')
        payload['tracking_evidence'].pop('estimated_delivery_start')
        payload['tracking_evidence'].update(event_state='ON',event_country_code='CA',latest_physical_event=True,normal_transit=True)
        result,sends,record=self.invoke([self.parent,self.sent],payload)
        self.assertEqual(sends,0)
        self.assertEqual(result['status'],'recorded')
        self.assertEqual(record['disposition'],'waiting_tracking')

    def test_non_au_routine_progress_never_sends_even_with_eta_and_same_state_scan(self):
        for country, state in (('US', 'AR'), ('CA', 'BC')):
            order = {'name': '#ORD12345', 'email': 'customer@example.com',
                     'shippingAddress': {'countryCode': country, 'provinceCode': state}}
            for status in ('IN_TRANSIT', 'OUT_FOR_DELIVERY', 'DELIVERED', None):
                with self.subTest(country=country, status=status):
                    payload = copy.deepcopy(self.payload)
                    evidence = payload['tracking_evidence']
                    evidence.update(destination_country_code=country, event_country_code=country,
                                    event_state=state, latest_physical_event=True, normal_transit=True,
                                    actual_event=status or 'Out for delivery')
                    if status is None:
                        del evidence['status']  # Old non-AU follow-ups didn't require a status.
                    else:
                        evidence['status'] = status
                    result, sends, record = self.invoke([self.parent, self.sent], payload, order=order)
                    self.assertEqual(sends, 0)
                    self.assertEqual(result['emails_sent'], 0)
                    self.assertEqual(record['disposition'], 'waiting_tracking')
                    self.assertEqual(record['tracking_reply_message_id'], 's')

    def test_stale_or_unstructured_eta_does_not_qualify(self):
        for evidence in ({'eta':'soon'},{'eta':'Yesterday','estimated_delivery_start':'2020-01-01'},
                         {'eta':'invalid','estimated_delivery_start':'not-a-date'}):
            with self.subTest(evidence=evidence):
                self.assertFalse(flow.has_current_auspost_estimate(
                    {**evidence, 'url': self.payload['tracking_evidence']['eta_source_url']}))

    def test_au_same_state_without_published_auspost_date_never_sends(self):
        payload=copy.deepcopy(self.payload)
        payload['tracking_evidence'].pop('estimated_delivery_start')
        payload['tracking_evidence'].update(event_state='WA',event_country_code='AU',latest_physical_event=True,normal_transit=True)
        order={'name':'#ORD12345','email':'customer@example.com','shippingAddress':{'countryCode':'AU','provinceCode':'WA'}}
        result,sends,record=self.invoke([self.parent,self.sent],payload,order=order)
        self.assertEqual(sends,0)
        self.assertEqual(result['status'],'recorded')
        self.assertEqual(record['disposition'],'waiting_tracking')

    def test_au_date_must_come_from_official_auspost(self):
        evidence=self.payload['tracking_evidence']
        self.assertTrue(flow.has_current_auspost_estimate(evidence))
        for source in (_public_support.expand('https://__STORE_DOMAIN__/apps/parcelpanel?nums=TEST'),'https://auspost.com.au.evil.test/track','http://auspost.com.au/track'):
            with self.subTest(source=source):
                self.assertFalse(flow.has_current_auspost_estimate({**evidence,'eta_source_url':source}))

    def test_au_estimate_already_shared_in_initial_reply_or_continuation(self):
        payload = {**self.payload, 'reviewed_no_prior_auspost_estimate': False}
        payload['tracking_evidence'] = {**self.payload['tracking_evidence'], 'eta': 'Monday'}
        for reviewed_payload, case in (
            (payload, self.case),
            ({**payload, 'reviewed_no_prior_auspost_estimate': True},
             {**self.case, 'tracking_event_key': 'previous-estimate'}),
        ):
            with self.subTest(payload=reviewed_payload, case=case):
                result, sends, record = self.invoke([self.parent, self.sent], reviewed_payload, case=case)
                self.assertEqual(sends, 0)
                self.assertEqual(result['status'], 'recorded')
                self.assertEqual(record['tracking_reply_message_id'], 's')

    def test_au_out_for_delivery_never_sends_even_with_first_estimate(self):
        payload = copy.deepcopy(self.payload)
        payload['tracking_evidence'].update(status='OUT_FOR_DELIVERY', actual_event='On board for delivery')
        result, sends, _ = self.invoke([self.parent, self.sent], payload)
        self.assertEqual(sends, 0)
        self.assertEqual(result['status'], 'recorded')

    def test_verified_delivery_closes_silently_even_for_legacy_send_request(self):
        for country in ('AU', 'US', 'CA'):
            order = {'name': '#ORD12345', 'email': 'customer@example.com', 'shippingAddress': {'countryCode': country}}
            payload = copy.deepcopy(self.payload)
            payload['tracking_evidence'].update(destination_country_code=country, status='DELIVERED',
                                                actual_event='Delivered to a secured location')
            payload['delivery_resolved'] = True
            for send_update in (False, True):
                with self.subTest(country=country, send_update=send_update):
                    result, sends, _ = self.invoke([self.parent, self.sent],
                                                   {**payload, 'send_update': send_update}, order=order)
                    self.assertEqual(sends, 0)
                    self.assertEqual(result['emails_sent'], 0)
                    self.assertTrue(result['delivery_resolved'])
                    self.assertEqual(result['status'], 'completed_reply_archived')
                    self.assertEqual(result['sent_message_id'], 's')

    def test_delivery_completion_rejects_non_delivered_evidence(self):
        invalid={**self.payload,'delivery_resolved':True}
        with self.assertRaises(ValueError): self.invoke([self.parent,self.sent],invalid)

    def test_delivery_scan_does_not_close_a_new_non_receipt_report(self):
        payload = copy.deepcopy(self.payload)
        payload['tracking_evidence'].update(destination_country_code='US', status='DELIVERED',
                                            actual_event='Delivered to a secured location')
        payload.update(delivery_resolved=True, send_update=False)
        order = {'name': '#ORD12345', 'shippingAddress': {'countryCode': 'US'}}
        missing = customer_message('b', 3000, 'customer@example.com', "It's marked delivered but I can't find it.")
        with self.assertRaisesRegex(ValueError, 'acknowledgement'):
            self.invoke([self.parent, self.sent, missing], payload, order=order)

    def test_prior_recipient_bound_promise_allows_different_checkout_email(self):
        self.parent=customer_message('a',1000,'customer@example.com','Any delivery update?')
        order={'name':'#ORD12345','email':'checkout@example.com','shippingAddress':{'countryCode':'AU'}}
        result,sends,_=self.invoke([self.parent,self.sent],order=order)
        self.assertEqual(sends,1)
        self.assertEqual(result['emails_sent'],1)

    def test_prior_promise_cannot_bind_other_recipient_or_conflicting_order(self):
        self.parent=customer_message('a',1000,'customer@example.com','Any delivery update?')
        order={'name':'#ORD12345','email':'checkout@example.com','shippingAddress':{'countryCode':'AU'}}
        invalid=[
            customer_message('s',2000,flow.support.SUPPORT_EMAIL,'Order ORD12345 is delayed.',to='other@example.com',sent=True),
            customer_message('s',2000,flow.support.SUPPORT_EMAIL,'Order ORD123456 is delayed.',to='customer@example.com',sent=True),
            customer_message('s',2000,flow.support.SUPPORT_EMAIL,'Orders ORD12345 and ORD54321.',to='customer@example.com',sent=True),
            customer_message('s',500,flow.support.SUPPORT_EMAIL,'Order ORD12345 is delayed.',to='customer@example.com',sent=True),
        ]
        for sent in invalid:
            with self.subTest(sent=sent), self.assertRaises((RuntimeError, ValueError)):
                self.invoke([self.parent,sent],order=order)
        self.parent['payload']['headers'].append({'name':'Reply-To','value':'other@example.com'})
        with self.assertRaises(RuntimeError): self.invoke([self.parent,self.sent],order=order)
        self.parent=customer_message('a',1000,'customer@example.com','Any update on ORD54321?')
        with self.assertRaises(RuntimeError): self.invoke([self.parent,self.sent],order=order)


if __name__=='__main__':unittest.main()
