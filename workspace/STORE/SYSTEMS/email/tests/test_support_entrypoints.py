"""Exercise scheduled entrypoints, not only the helpers they should call. No network."""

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
import io
import json
import hashlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from test_support_hardening import support, customer_message


class ScheduledReplyContractTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.service = MagicMock()
        self.parent = customer_message("current", 2000, "person@example.invalid", "Please see my receipt.")
        self.prior = customer_message("prior", 1000, support.SUPPORT_EMAIL,
                                     "We will exchange the pairs once you send the receipt.", sent=True)
        self.messages = [self.prior, self.parent]
        self.sent = MagicMock(return_value={"id": "verified-send", "emails_sent": 1})
        def sent_message(*args, **kwargs):
            self.messages.append(customer_message('verified-send', 3000, support.SUPPORT_EMAIL,
                                                  'Reply verified.', sent=True))
            return {"id": "verified-send", "emails_sent": 1}
        self.sent.side_effect = sent_message
        self.service.users().messages().get().execute.return_value = {'labelIds': ['actioned']}
        # Data adapters are synthetic; actual dispatch, category guards and MIME run.
        from contextlib import nullcontext
        for target, name, value in [
            (support, "gmail_service", lambda: self.service),
            (support, "parse_args", lambda: SimpleNamespace(command="send-env")),
            (support, "thread_lock", lambda _: nullcontext()),
            (support, "thread_messages", lambda *a: self.messages),
            (support, "check_customer_context", lambda *a: None),
            (support, "label_ids", lambda _: {"actioned": "actioned"}),
            (support, "send_verified", self.sent),
            (support.support_cases, "STATE", self.root / "cases.json"),
            (support.support_drafts, "STATE", self.root / "drafts.json"),
        ]:
            patched = patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)

    def execute(self, body, **extra):
        payload = {"thread_id": "thread", "message_id": "current", "body": body,
                   "labels": [], "attachments": [], "inline_images": [],
                   "send_authorized": True, "resolution_status": "verified",
                   "escalation_required": False, "customer_context_fingerprint": "reviewed"}
        payload.update(extra)
        stream = io.StringIO()
        with patch.dict("os.environ", {"STORE_SUPPORT_SEND_PAYLOAD": json.dumps(payload)}), \
             patch("sys.stdout", stream):
            status = support.main()
        return status, json.loads(stream.getvalue())

    def confirmation_fixture(self):
        self.parent = customer_message('current', 2000, 'person@example.invalid',
                                       'I ordered size 9, but you sent size 7.')
        self.messages = [self.parent]
        pdf = self.root / 'order-confirmations' / 'ORD12345' / 'order-confirmation.pdf'
        pdf.parent.mkdir(parents=True, exist_ok=True)
        # Synthetic already-inspected evidence. These tests exercise the sender,
        # not the browser/PDF renderer; all APIs and customer delivery are fake.
        data = b'%PDF-1.4\nsynthetic verified original confirmation\n'
        pdf.write_bytes(data)
        order = {'id':'gid://shopify/Order/1', 'name':'#ORD12345',
                 'updatedAt':'2026-09-17T03:16:00Z', 'email':'person@example.invalid'}
        manifest = {'version':1, 'kind':'order', 'order':order['name'],
                    'shopify_order_id':order['id'], 'pdf':str(pdf),
                    'source':'Shopify order timeline stored sent-email preview (unmodified iframe srcdoc)',
                    'source_html_sha256':'a' * 64, 'pdf_sha256':hashlib.sha256(data).hexdigest(),
                    'pdf_bytes':len(data), 'source_text_coverage_verified':True,
                    'visual_review_required':False, 'visual_review':'All pages inspected.'}
        pdf.with_suffix('.json').write_text(json.dumps(manifest))
        review = {'pdf':str(pdf), 'order_id':order['id'], 'order_updated_at':order['updatedAt'],
                  'customer_claim_differs':True, 'amendments_checked':True,
                  'no_superseding_amendment':True, 'confirmation_matches_order':True}
        for target, name, value in [
            (support, 'ALLOWED_ATTACHMENT_ROOT', self.root),
            (support.support_confirmation_evidence, 'order_by_id', lambda _: order),
        ]:
            patched = patch.object(target, name, value)
            patched.start()
            self.addCleanup(patched.stop)
        return pdf, manifest, order, review

    def test_tax_invoice_sender_requires_the_current_generator_pdf(self):
        from email import policy
        from email.parser import BytesParser

        self.parent = customer_message("current", 2000, "person@example.invalid",
                                       "Please send the tax invoice for ORD12345.")
        self.messages = [self.parent]
        body = "Please find attached the tax invoice for your order ORD12345."
        pdf = self.root / "tax-invoices" / "case" / "tax-invoice-ORD12345.pdf"
        pdf.parent.mkdir(parents=True)
        data = b"%PDF-1.4 synthetic invoice"
        pdf.write_bytes(data)
        manifest = {"orderName": "#ORD12345", "format": "your-store-tax-invoice-v2",
                    "pdfSha256": hashlib.sha256(data).hexdigest()}
        with patch.object(support, "ALLOWED_ATTACHMENT_ROOT", self.root):
            with self.assertRaisesRegex(ValueError, "Regenerate"):
                self.execute(body, attachments=[str(pdf)])
            pdf.with_suffix(".json").write_text(json.dumps(manifest))
            pdf.write_bytes(data + b"stale replacement")
            with self.assertRaisesRegex(ValueError, "does not match"):
                self.execute(body, attachments=[str(pdf)])
            self.sent.assert_not_called()
            pdf.write_bytes(data)
            self.execute(body, attachments=[str(pdf)])
        mime = BytesParser(policy=policy.default).parsebytes(self.sent.call_args.args[1])
        self.assertEqual([(part.get_content_type(), part.get_filename(), part.get_payload(decode=True))
                          for part in mime.iter_attachments()], [("application/pdf", pdf.name, data)])

    def test_approved_delay_copy_sends_unchanged_without_whatsapp_evidence(self):
        from email import policy
        from email.parser import BytesParser
        self.parent = customer_message('current', 2000, 'person@example.invalid',
                                       'Where is order ORD12345?')
        self.messages = [self.parent]
        body = ("Hello,\n\nI'm sorry you're still waiting for order #ORD12345. "
                "Our tracking shows a delay. I've asked our warehouse to investigate "
                "what's holding up your parcel. I'll get back to you with their update. "
                "A delivery date hasn't been confirmed yet.\n\nRegards,")
        with patch.object(support.support_warehouse_inquiries, 'read', return_value={'requests': []}), \
             patch.object(support, 'file_completed_reply') as archive:
            status, result = self.execute(body)
        self.assertEqual(status, 0)
        self.assertFalse(result['warehouse_waiting_retained'])
        archive.assert_called_once()
        mime = BytesParser(policy=policy.default).parsebytes(self.sent.call_args.args[1])
        text = mime.get_body(preferencelist=('plain',)).get_content()
        self.assertIn(body, text)
        self.sent.assert_called_once()

    def test_initial_delay_reply_files_answer_but_retains_promised_tracking_update(self):
        self.parent = customer_message('current', 2000, 'person@example.invalid',
                                       'My order ORD12345 is taking too long. Please update me.')
        self.messages = [self.parent]
        body = (_public_support.expand("Hello,\n\nI'm sorry about the delay with order ORD12345. "
                "I'll review the latest delivery information and get back to you with an update. "
                "If we're unable to resolve the delivery, our shipping insurance will cover you "
                "and we'll refund your payment in full.\n\n"
                "https://__STORE_DOMAIN__/apps/parcelpanel?nums=verified-number\n\nRegards,"))
        with patch.object(support.support_warehouse_inquiries, 'read', return_value={'requests': []}), \
             patch.object(support, 'file_completed_reply') as archive, \
             patch.object(support, 'file_tracking_reply') as tracking_file:
            status, result = self.execute(body, delay_followup=True)
        self.assertEqual(status, 0)
        self.assertTrue(result['tracking_followup_retained'])
        self.assertFalse(result['warehouse_waiting_retained'])
        self.assertEqual(result['labels_applied'], ['INBOX/Actioned', support.FOLLOWUP_LABEL_NAME])
        archive.assert_not_called()
        tracking_file.assert_called_once_with(self.service, 'thread', 'current', 'verified-send')
        case = next(iter(support.support_cases.read()['cases'].values()))
        self.assertEqual(case['disposition'], 'waiting_tracking')
        self.assertEqual(case['tracking_reply_message_id'], 'verified-send')
        self.assertEqual(case['message_id'], 'current')
        self.assertEqual(support.support_cases.view(case, 'post-send-context')['disposition'], 'recheck')
        self.assertEqual(support.support_cases.view(case, 'post-send-context')['tracking_reply_message_id'],
                         'verified-send')
        self.assertEqual(support.support_cases.view(case, 'reviewed')['disposition'], 'waiting_tracking')
        self.parent['labelIds'] = ['INBOX']
        refreshed = dict(case, customer_context_fingerprint='post-send-context')
        with patch.object(support, 'followup_label_id', return_value='followup'), \
             patch.object(support, 'file_tracking_reply'):
            result = support.record_case(self.service, refreshed)
        self.assertEqual(result['disposition'], 'waiting_tracking')
        self.parent['labelIds'] = []
        with patch.object(support, 'followup_label_id', return_value='followup'), \
             self.assertRaisesRegex(RuntimeError, 'dedicated Follow-up label'):
            support.record_case(self.service, refreshed)
        self.sent.assert_called_once()

    def test_delay_followup_rejects_untyped_flag_before_customer_send(self):
        with self.assertRaisesRegex(ValueError, 'boolean'):
            self.execute('I will follow up.', delay_followup='true')
        self.sent.assert_not_called()

    def test_verified_warehouse_ack_does_not_close_or_archive_case(self):
        self.parent = customer_message('current', 2000, 'person@example.invalid', 'Where is my parcel?')
        self.messages = [self.parent]
        body = 'We have asked our dispatch team to trace your parcel.'
        inquiry = support.support_warehouse_inquiries
        proof = {'pre': 'timestamp', 'full': 'Please trace ORD12345', 'authored': 'Please trace ORD12345',
                 'outgoing': True, 'incoming': False, 'accepted': True, 'pending': False}
        record = {'gmail_thread_id': 'thread', 'gmail_message_id': 'current', 'group': inquiry.GROUP,
                  'order_number': 'ORD12345', 'status': 'awaiting_reply', 'whatsapp_prompt': proof['authored'],
                  'outgoing_message': proof, 'whatsapp_message_fingerprint': inquiry.fingerprint(proof),
                  'response_action': 'send_verified_followup', 'acknowledgement_body': body}
        with patch.object(inquiry, 'read', return_value={'requests': [record]}), \
             patch.object(support, 'file_completed_reply') as archive:
            status, result = self.execute(body, warehouse_acknowledgement=True)
        self.assertEqual(status, 0)
        self.assertTrue(result['warehouse_waiting_retained'])
        archive.assert_not_called()
        self.sent.assert_called_once()

    def test_wrong_size_original_proof_is_added_to_actual_send_mime(self):
        from email import policy
        from email.parser import BytesParser
        pdf, _, _, review = self.confirmation_fixture()
        status, result = self.execute(
            "Your original order confirmation lists size 7. I've attached a copy.",
            size_selection_evidence=review,
        )
        self.assertEqual(status, 0)
        self.assertEqual(result['attachments'], [pdf.name])
        mime = BytesParser(policy=policy.default).parsebytes(self.sent.call_args.args[1])
        attachments = list(mime.iter_attachments())
        self.assertEqual(len(attachments), 1)
        self.assertEqual(attachments[0].get_content_type(), 'application/pdf')
        self.assertEqual(attachments[0].get_payload(decode=True), pdf.read_bytes())

    def test_wrong_size_missing_proof_or_uncleared_amendment_never_sends(self):
        _, _, _, review = self.confirmation_fixture()
        for change in [{'pdf':None}, {'amendments_checked':False},
                       {'no_superseding_amendment':False}, {'customer_claim_differs':False},
                       {'confirmation_matches_order':False}]:
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                self.execute('Your order lists size 7.', size_selection_evidence={**review, **change})
        self.sent.assert_not_called()

    def test_wrong_size_invalid_artifact_or_changed_order_never_sends(self):
        for issue in ['wrong_order', 'changed_order', 'other_customer', 'shipping_email',
                      'unreviewed', 'incomplete_text', 'changed_pdf']:
            with self.subTest(issue=issue):
                pdf, manifest, order, review = self.confirmation_fixture()
                if issue == 'wrong_order': manifest['order'] = '#ORD88333'
                if issue == 'changed_order': order['updatedAt'] = '2026-09-17T03:17:00Z'
                if issue == 'other_customer': order['email'] = 'someone-else@example.invalid'
                if issue == 'shipping_email': manifest['kind'] = 'shipping'
                if issue == 'unreviewed': manifest['visual_review_required'] = True
                if issue == 'incomplete_text': manifest['source_text_coverage_verified'] = False
                if issue == 'changed_pdf': pdf.write_bytes(pdf.read_bytes() + b'changed')
                pdf.with_suffix('.json').write_text(json.dumps(manifest))
                with self.assertRaises(RuntimeError):
                    self.execute('Your order lists size 7.', size_selection_evidence=review)
        self.sent.assert_not_called()

    def test_wrong_size_unreviewed_proof_cannot_create_a_draft_either(self):
        pdf, manifest, _, review = self.confirmation_fixture()
        manifest['visual_review_required'] = True
        pdf.with_suffix('.json').write_text(json.dumps(manifest))
        with self.assertRaisesRegex(RuntimeError, 'visual review'):
            support.create_draft(self.service, {
                'thread_id':'thread', 'message_id':'current', 'body':'Your order lists size 7.',
                'size_selection_evidence':review,
            })
        self.service.users().drafts().create.assert_not_called()

    def test_agreed_exchange_guard_is_wired_into_actual_send_command(self):
        with self.assertRaisesRegex(RuntimeError, "agreed exchange"):
            self.execute("We will process a refund so you can place another order.")
        self.sent.assert_not_called()
        status, result = self.execute("Thanks for the receipt for your exchange.")
        self.assertEqual(status, 0)
        self.assertEqual(result["emails_sent"], 1)
        self.sent.assert_called_once()

    def test_first_subject_with_device_signature_reaches_send_qa(self):
        self.parent["payload"]["headers"][1]["value"] = _public_support.expand("Is __STORE_NAME__ genuine or a scam?")
        import base64
        self.parent["payload"]["body"]["data"] = base64.urlsafe_b64encode(b"Sent from my Galaxy").decode()
        self.messages = [self.parent]
        with self.assertRaisesRegex(ValueError, "ScamAdviser URL"):
            self.execute("We are genuine.")
        self.sent.assert_not_called()

    def test_completed_filing_preserves_new_reply_or_draft(self):
        sent = customer_message('verified-send', 3000, support.SUPPORT_EMAIL, 'Completed.', sent=True)
        self.messages.append(sent)
        for extra in [customer_message('new', 4000, 'person@example.invalid', 'Another question'),
                      {'id': 'draft', 'labelIds': ['DRAFT']}]:
            self.messages.append(extra)
            result = support.file_completed_reply(self.service, 'thread', 'current', 'verified-send')
            self.assertFalse(result['archived'])
            self.messages.pop()
        self.service.users().messages().batchModify.assert_not_called()
        result = support.file_completed_reply(self.service, 'thread', 'current', 'verified-send')
        self.assertTrue(result['archived'])
        modification = self.service.users().messages().batchModify.call_args.kwargs['body']
        self.assertEqual(modification['removeLabelIds'], ['INBOX'])
        self.assertNotIn('new', modification['ids'])

    def test_address_completion_cannot_bypass_evidence_bound_workflow(self):
        self.parent = customer_message("current", 2000, "person@example.invalid", "Change my postcode please.")
        self.messages = [self.parent]
        with self.assertRaisesRegex(RuntimeError, "evidence-bound workflow"):
            self.execute("I've updated your shipping address.")
        self.sent.assert_not_called()

    def test_sent_but_label_failed_is_nonzero_without_discarding_send_receipt(self):
        self.service.users().messages().batchModify().execute.side_effect = RuntimeError("labels unavailable")
        status, result = self.execute("Thanks for the receipt for your exchange.")
        self.assertEqual(status, 1)
        self.assertEqual(result["status"], "sent_label_failed")
        self.assertEqual(result["emails_sent"], 1)
        self.assertEqual(result["sent_message_id"], "verified-send")
        self.sent.assert_called_once()
