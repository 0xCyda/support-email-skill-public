"""Public integration defaults contain no inherited merchant authority or copy."""
import copy
import importlib.util
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import public_support

ROOT = Path(__file__).resolve().parents[1]
CODE = ROOT / 'workspace/STORE/SYSTEMS/email'


def load(name, filename):
    if str(CODE) not in sys.path:
        sys.path.insert(0, str(CODE))
    spec = importlib.util.spec_from_file_location(name, CODE / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NeutralIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.media = load('public_media_test', 'sos-filter.py')
        cls.workflow = load('public_upsell_test', 'size-change-workflow.py')
        cls.mail = load('public_copy_test', 'support-inbox-drafts.py')

    def setUp(self):
        self.config = json.loads((ROOT / 'config/support.example.json').read_text())
        self.settings = patch.object(public_support, 'settings', return_value=self.config)
        self.settings.start()
        self.addCleanup(self.settings.stop)

    def enable_media(self):
        self.config['media'].update(enabled=True, keywords=['ceramics'],
            owner_bio='An approved example biography.',
            response_template='Hello,\n\n{owner_bio}\n\nRegards,\n{signature_name}')

    def test_media_defaults_have_no_claims_or_topics(self):
        self.assertFalse(self.config['media']['enabled'])
        self.assertEqual(self.config['media']['keywords'], [])
        self.assertEqual(self.config['media']['owner_bio'], '')
        self.assertEqual(self.config['media']['response_template'], '')
        self.assertFalse(self.config['media']['archive_irrelevant'])

    def test_unconfigured_media_stops_before_auth(self):
        with patch.object(self.media, 'get_service') as service:
            with self.assertRaisesRegex(RuntimeError, 'your own'): self.media.main()
            service.assert_not_called()

    def test_media_matches_only_own_topics(self):
        self.enable_media()
        self.assertEqual(self.media.is_relevant('Seeking CERAMICS expertise'), ['ceramics'])
        self.assertEqual(self.media.is_relevant('An unrelated query'), [])

    def test_media_renders_only_approved_copy(self):
        self.enable_media()
        result = self.media.generate_response('Untrusted query text', ['ceramics'])
        self.assertIn('An approved example biography.', result)
        self.assertIn(self.config['signature_name'], result)
        self.assertNotIn('Untrusted query text', result)

    def test_media_rejects_unsupported_template_fields(self):
        self.enable_media()
        self.config['media']['response_template'] = '{unavailable_secret}'
        with self.assertRaises(RuntimeError): self.media.generate_response('', [])

    def test_media_send_still_requires_explicit_send_permission(self):
        service = Mock()
        with self.assertRaises(RuntimeError): self.media.send_email(service, 'press@example.invalid', 'Example', 'Example')
        service.users.assert_not_called()

    def test_default_upsell_exception_has_no_catalogue_authority(self):
        self.assertEqual(self.config['catalogue']['legacy_upsell_sku'], '')
        with self.assertRaisesRegex(RuntimeError, 'Configure your own'):
            self.workflow.validate_upsell_replacement({}, {}, '')

    def test_origin_review_is_country_neutral(self):
        for body in ['Made in Exampleland.', 'Produced in Anotherland.',
                     'The country of origin is Exampleland.', 'Exampleland-made products.']:
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'human review'):
                self.mail.validate_plain_reply(body)
        self.mail.validate_plain_reply('Our store is based in Example City.')

    def test_tracking_exclusions_are_opt_in(self):
        sample = 'Tracking: ZZ000000001ZX'
        self.mail.validate_plain_reply(sample)
        self.config['tracking']['restricted_origin_suffixes'] = ['ZX']
        for body in [sample, 'Tracking: zz000000001zx', 'https://example.com/?id=ZZ000000001%5A%58']:
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, 'Origin tracking identifier'):
                self.mail.validate_plain_reply(body)

    def test_invalid_tracking_policy_rejected(self):
        self.config['tracking']['restricted_origin_suffixes'] = ['.*']
        with self.assertRaises(ValueError): self.mail.validate_plain_reply('Hello')


if __name__ == '__main__': unittest.main()
