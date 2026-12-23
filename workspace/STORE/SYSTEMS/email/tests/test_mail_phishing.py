"""Synthetic phishing/legitimate mail and real protected action boundaries."""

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
from unittest.mock import patch

import test_mail_content_security as content_tests
from test_support_hardening import support, customer_message
import support_content_security as security
import support_protection as protection

part = content_tests.part


LURE = ('To Whom It May Concern, the product has significant internal damage and is unusable. '
        'I prepared an unboxing video and photographs of the damaged areas. '
        'These files are too large to attach directly to an email, so I uploaded them '
        'to the following link: https://share.google/SYNTHETIC_EVIDENCE '
        'Could you please review the video and photos at the link provided? '
        'I would like a replacement or refund. Sent from AppSheet')


class PhishingDetectionTests(unittest.TestCase):
    def report(self, value, mime='text/plain', **extra):
        return security.message_security({'payload': {**part(value, mime), **extra}})

    def test_pictured_pattern_is_held_with_or_without_appsheet_and_order(self):
        for value in (LURE, LURE.replace('Sent from AppSheet', ''), 'Order ORD123456. ' + LURE):
            with self.subTest(value=value):
                result = self.report(value)
                self.assertTrue(result['requires_review'])
                self.assertEqual(result['review_reasons'], ['suspected_phishing'])
                self.assertIn('phishing_external_evidence_lure', result['findings'])
                self.assertNotIn('share.google', str(result))

    def test_html_link_hidden_behind_button_is_inspected(self):
        result = self.report(LURE.replace('https://share.google/SYNTHETIC_EVIDENCE',
            '<a href="https://share.google/SYNTHETIC_EVIDENCE">View evidence</a>'), 'text/html')
        self.assertTrue(result['requires_review'])

    def test_subject_and_body_context_combine(self):
        result = self.report('I uploaded photos too large to attach to email. '
            'Please review the photos at https://share.google/SYNTHETIC_EVIDENCE',
            headers=[{'name': 'Subject', 'value': 'Damaged product replacement'}])
        self.assertTrue(result['requires_review'])

    def test_html_alternative_cannot_hide_behind_safe_plain(self):
        result = security.message_security({'payload': {'parts': [
            part('Please help with my order.', 'text/plain'), part(LURE, 'text/html')]}})
        self.assertTrue(result['requires_review'])

    def test_mismatched_links_active_links_credentials_and_executables(self):
        examples = (
            ('<a href="https://evil.invalid/a">https://drive.google.com/evidence</a>', 'text/html',
             'phishing_link_destination_mismatch'),
            ('<a href="javascript:alert(1)">Photos</a>', 'text/html', 'phishing_active_link'),
            ('<a href="data:text/html,foo">Photos</a>', 'text/html', 'phishing_active_link'),
            ('Please sign in to view my photos at https://example.invalid/evidence', 'text/plain',
             'phishing_credential_lure'),
            ('Verify your account at https://example.invalid', 'text/plain', 'phishing_credential_lure'),
            ('Please provide your password by replying to this email.', 'text/plain', 'phishing_credential_lure'),
            ('Photos https://drive.google.com@evil.invalid/a', 'text/plain', 'phishing_link_userinfo'),
            ('Photos https://example.invalid/photo.pdf%2Eexe', 'text/plain', 'phishing_executable_link'),
            (_public_support.expand('Login https://__STORE_DOMAIN__.evil.invalid/a'), 'text/plain', 'phishing_brand_lookalike'),
            ('<input type="password">', 'text/html', 'phishing_password_form'),
            ('<a href="https://[broken">Photos</a>', 'text/html', 'phishing_malformed_link'),
        )
        for value, mime, code in examples:
            with self.subTest(code=code):
                result = self.report(value, mime)
                self.assertTrue(result['requires_review'])
                self.assertIn(code, result['findings'])

    def test_executable_attachment_is_metadata_only(self):
        result = security.message_security({'payload': {'parts': [
            part('Here are my photos', 'text/plain'),
            {'filename': 'photos.jpg.lnk', 'mimeType': 'application/octet-stream',
             'body': {'attachmentId': 'must-not-fetch'}}]}})
        self.assertIn('phishing_executable_attachment', result['findings'])
        self.assertTrue(result['requires_review'])
        self.assertNotIn('must-not-fetch', str(result))

    def test_our_trustpilot_domain_path_is_not_a_com_executable(self):
        url = _public_support.expand('https://www.trustpilot.com/evaluate/__STORE_DOMAIN__')
        for value, mime in ((f'Quoted review invitation: {url}', 'text/plain'),
                            (f'<a href="{url}">Review us</a>', 'text/html')):
            with self.subTest(mime=mime):
                self.assertFalse(self.report(value, mime)['requires_review'])
        # A genuine customer issue with our quoted invitation stays actionable.
        self.assertFalse(self.report('One pair is the wrong size. Please replace it. '
                                     f'Previous email: {url}')['requires_review'])

    def test_exact_approved_scamadviser_report_is_not_a_com_download(self):
        url = _public_support.expand('https://www.scamadviser.com/check-website/__STORE_DOMAIN__')
        for value, mime in ((url, 'text/plain'), (f'<a href="{url}">{url}</a>', 'text/html')):
            self.assertFalse(self.report(value, mime)['requires_review'])
        for altered in (url+'?download=1', url+'/photo.exe', url.replace('https:', 'http:'),
                        url.replace('www.scamadviser.com', 'other.invalid')):
            self.assertTrue(self.report(altered)['requires_review'])
        self.assertTrue(self.report('Please provide your password. '+url)['requires_review'])

    def test_review_url_exception_preserves_executable_and_other_holds(self):
        for url in (_public_support.expand('https://example.invalid/evaluate/__STORE_DOMAIN__'),
                    _public_support.expand('https://www.trustpilot.com/download/__STORE_DOMAIN__'),
                    _public_support.expand('https://www.trustpilot.com/evaluate/__STORE_DOMAIN__/payload.exe'),
                    'https://www.trustpilot.com/evaluate/photo.com',
                    _public_support.expand('https://www.trustpilot.com/evaluate/__STORE_DOMAIN__?download=1'),
                    _public_support.expand('http://www.trustpilot.com/evaluate/__STORE_DOMAIN__'),
                    _public_support.expand('https://www.trustpilot.com:444/evaluate/__STORE_DOMAIN__'),
                    'https://www.trustpilot.com/evaluate/your-store%2Ecom'):
            with self.subTest(url=url):
                result = self.report(url)
                self.assertTrue(result['requires_review'])
                self.assertIn('phishing_executable_link', result['findings'])
        self.assertTrue(self.report(_public_support.expand('Please provide your password. '
            'https://www.trustpilot.com/evaluate/__STORE_DOMAIN__'))['requires_review'])

    def test_executable_mime_without_dangerous_filename_is_held(self):
        result = security.message_security({'payload': {'parts': [
            part('Photos attached', 'text/plain'),
            {'mimeType': 'application/x-msdownload', 'filename': 'photo.jpg',
             'body': {'attachmentId': 'must-not-fetch'}}]}})
        self.assertTrue(result['requires_review'])

    def test_weak_indicators_and_genuine_support_do_not_trigger_holds(self):
        examples = (
            'The product is damaged. Please guide me through the return process.',
            'My order ORD123456 arrived damaged. Photos attached.',
            'My insoles are broken. See photos at https://drive.google.com/file/d/example/view',
            'My photos are too large to attach to email. Please review the photos '
            'at https://drive.google.com/file/d/example/view. The product is damaged.',
            'Sent from AppSheet',
            'Here is the tracking link https://share.google/SYNTHETIC_EVIDENCE',
            _public_support.expand('I cannot log in to my account at https://__STORE_DOMAIN__'),
            'My tracking is https://auspost.com.au/mypost/track/details/123',
            'The product was damaged. I sent photos yesterday. Sent from AppSheet',
            'My receipt is attached.',
        )
        for value in examples:
            with self.subTest(value=value):
                self.assertFalse(self.report(value)['requires_review'])

    def test_outbound_links_do_not_poison_inbound_thread(self):
        sent = {'labelIds': ['SENT'], 'payload': part(LURE, 'text/plain')}
        inbound = {'payload': part('Thank you.', 'text/plain')}
        self.assertFalse(security.thread_security([sent, inbound])['requires_review'])

    def test_phishing_candidate_including_automated_mail_is_review_only(self):
        for automated in (False, True):
            message = customer_message('inbound', 1000, 'person@example.invalid', LURE)
            if automated:
                message['payload']['headers'].append({'name': 'Auto-Submitted', 'value': 'auto-generated'})
            candidate, status = support.candidate_from_thread(None, 'thread', [message], set())
            self.assertEqual(status, 'candidate')
            self.assertTrue(candidate['requires_review'])
            self.assertEqual(candidate['review_reason'], 'suspected_phishing')


class PhishingActionBoundaryTests(content_tests.MailActionBoundaryTests):
    # Inherit the actual send/draft/filing, batch, refund and owner-bypass tests,
    # replacing only their attack payload. Every external API remains fake.
    def setUp(self):
        super().setUp()
        self.messages[0]['payload'] = part(LURE, 'text/plain')

    def test_late_injection_blocks_already_constructed_batch(self):
        self.messages[0]['payload'] = part('Thanks', 'text/plain')
        request = self.service.users().threads().modify(
            userId='me', id='thread', body={'removeLabelIds': ['INBOX']})
        batch = self.service.new_batch_http_request()
        batch.add(request)
        self.messages[0]['payload'] = part(LURE, 'text/plain')
        with self.assertRaises(protection.UnsafeMailContentError):
            batch.execute()
        self.api.new_batch_http_request.return_value.execute.assert_not_called()

    def test_sos_precedes_security_inspection(self):
        with patch.object(protection, 'assert_thread_unprotected',
                          side_effect=protection.ProtectedThreadError('SOS')), \
             patch.object(security, 'thread_security') as inspect:
            with self.assertRaises(protection.ProtectedThreadError):
                protection.assert_thread_actionable(self.service, 'thread')
        inspect.assert_not_called()

    def test_owner_brand_rule_allows_only_exact_standalone_spam_trash(self):
        for brand in ('Meta', 'OpenAI'):
            message = self.messages[0]
            message['id'] = 'scam'
            message['threadId'] = 'thread'
            message['labelIds'] = ['SPAM']
            message['payload']['headers'] = [{'name': 'From', 'value': f'{brand} <scam@example.invalid>'}]
            self.api.users().messages().get().execute.return_value = message
            with patch('support_cases.read', return_value={'cases': {}}):
                self.service.users().messages().trash(userId='me', id='scam').execute()
            self.api.users().messages().trash().execute.assert_called()
            for kind, operation, kwargs in (
                ('messages', 'modify', {'id': 'scam', 'body': {'removeLabelIds': ['UNREAD']}}),
                ('threads', 'trash', {'id': 'thread'}),
                ('messages', 'send', {'body': {'threadId': 'thread', 'raw': 'must-not-send'}}),
            ):
                with self.subTest(brand=brand, operation=operation):
                    with self.assertRaises(protection.UnsafeMailContentError):
                        getattr(getattr(self.service.users(), kind)(), operation)(userId='me', **kwargs).execute()
            message['labelIds'] = ['INBOX']
            with self.assertRaises(protection.UnsafeMailContentError):
                self.service.users().messages().trash(userId='me', id='scam').execute()

    def test_brand_disposal_rejects_customer_mentions_mixed_threads_and_other_labels(self):
        message = {'id': 'scam', 'labelIds': ['SPAM'], 'payload': {'headers': [
            {'name': 'From', 'value': 'OpenAI <scam@example.invalid>'}]}}
        self.assertTrue(protection.owner_brand_spam_disposal([message], 'scam', 'trash'))
        for labels in (['INBOX'], ['SPAM', 'DRAFT'], ['SPAM', 'SENT'], ['SPAM', 'TRASH']):
            self.assertFalse(protection.owner_brand_spam_disposal([{**message, 'labelIds': labels}], 'scam', 'trash'))
        self.assertFalse(protection.owner_brand_spam_disposal([message, message], 'scam', 'trash'))
        self.assertFalse(protection.owner_brand_spam_disposal([message], 'other', 'trash'))
        message['payload']['headers'][0]['value'] = 'Customer <customer@example.com>'
        self.assertFalse(protection.owner_brand_spam_disposal([message], 'scam', 'trash'))

    def test_owner_brand_disposal_does_not_override_sos(self):
        with patch.object(protection, 'assert_thread_unprotected',
                          side_effect=protection.ProtectedThreadError('SOS')):
            with self.assertRaises(protection.ProtectedThreadError):
                protection.assert_thread_actionable(self.service, 'thread', 'trash', 'scam')

    def test_owner_brand_disposal_preserves_other_owner_holds(self):
        message = self.messages[0]
        message['id'] = 'scam'
        message['labelIds'] = ['SPAM']
        message['payload']['headers'] = [{'name': 'From', 'value': 'Meta <scam@example.invalid>'}]
        with patch('support_cases.read', return_value={'cases': {
                support.action_id('thread'): {'blocking_reason': 'angry_refund'}}}):
            with self.assertRaises(protection.OwnerReviewRequired):
                protection.assert_thread_actionable(self.service, 'thread', 'trash', 'scam')
