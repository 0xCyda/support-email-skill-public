"""Reviewed mail attachment identity, without any live external actions."""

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
import copy
import hashlib
import unittest
from test_support_hardening import module

refund = module('shipping_attachment_refund_test', 'support-refund-workflow.py')

class AttachmentReferenceTests(unittest.TestCase):
    def setUp(self):
        self.content = b'reviewed screenshot bytes'
        self.parent = {'id':'message1','payload':{'parts':[{'partId':'1',
            'filename':'order.png','mimeType':'image/png','body':{
            'data':base64.urlsafe_b64encode(self.content).decode()}}]}}
        self.evidence = {'reviewed':True,'message_id':'message1','part_id':'1',
            'filename':'order.png','sha256':hashlib.sha256(self.content).hexdigest(),
            'order_number':'ORD1','observed_order_text':'Order #ORD1'}

    def test_old_reviewed_reference_is_disabled_by_attachment_policy(self):
        self.assertFalse(refund.shipping_attachment_reference_matches(None,self.parent,'#ORD1',self.evidence))

    def test_rejects_wrong_order_message_part_hash_and_unreviewed_copy(self):
        for field,value in [('order_number','ORD2'),('message_id','message2'),
                            ('part_id','2'),('sha256','0'*64),('reviewed',False),
                            ('observed_order_text','Order #ORD2')]:
            with self.subTest(field=field):
                evidence={**self.evidence,field:value}
                self.assertFalse(refund.shipping_attachment_reference_matches(None,self.parent,'ORD1',evidence))

    def test_changed_attachment_bytes_reject(self):
        parent=copy.deepcopy(self.parent)
        parent['payload']['parts'][0]['body']['data']=base64.urlsafe_b64encode(b'changed').decode()
        self.assertFalse(refund.shipping_attachment_reference_matches(None,parent,'ORD1',self.evidence))

    def test_non_image_non_pdf_and_duplicate_parts_reject(self):
        parent=copy.deepcopy(self.parent)
        parent['payload']['parts'][0]['mimeType']='text/plain'
        self.assertFalse(refund.shipping_attachment_reference_matches(None,parent,'ORD1',self.evidence))
        parent=copy.deepcopy(self.parent)
        parent['payload']['parts']*=2
        self.assertFalse(refund.shipping_attachment_reference_matches(None,parent,'ORD1',self.evidence))

    def test_remote_bytes_never_fetched_even_for_old_reviewed_evidence(self):
        calls=[]
        parent=copy.deepcopy(self.parent)
        parent['payload']['parts'][0]['body']={'attachmentId':'opaque-read-handle'}
        class Service:
            def users(self): return self
            def messages(self): return self
            def attachments(self): return self
            def get(self,**kwargs): calls.append(kwargs);return self
            def execute(self): return {'data':base64.urlsafe_b64encode(b'reviewed screenshot bytes').decode()}
        self.assertFalse(refund.shipping_attachment_reference_matches(Service(),parent,'ORD1',self.evidence))
        self.assertEqual(calls,[])
