"""Keep the reusable writing guide in the package and required draft workflow."""
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]


class WritingGuideTests(unittest.TestCase):
    def setUp(self):
        self.guide = (ROOT / 'references/writing-guide.md').read_text()

    def test_entrypoint_requires_guide_before_drafting(self):
        entrypoint = (ROOT / 'SKILL.md').read_text()
        self.assertIn('(references/writing-guide.md)', entrypoint)
        self.assertIn('before every draft, reply review or send', entrypoint)

    def test_setup_and_policy_template_keep_the_guide(self):
        for name in ['README.md', 'config/policy.example.md', 'references/setup.md', 'references/customization.md']:
            with self.subTest(file=name):
                self.assertIn('writing-guide.md', (ROOT / name).read_text())

    def test_tone_and_final_message_quality_are_both_documented(self):
        for heading in ['## Tone', '## Greeting and sign-off', '## Answer the actual question',
                        '## Facts, estimates and action wording', '## Draft quality gate']:
            with self.subTest(heading=heading):
                self.assertIn(heading, self.guide)
        for rule in ['two to five short sentences', 'specific empathy', 'em dashes',
                     'verified order number', 'original', 'plain-text and HTML',
                     'does not mean the reply passes this guide']:
            with self.subTest(rule=rule):
                self.assertIn(rule, self.guide)

    def test_guide_contains_no_literal_long_dashes_or_mailboxes(self):
        self.assertNotIn(chr(0x2014), self.guide)
        self.assertNotIn(chr(0x2013), self.guide)
        self.assertNotIn('@', self.guide)


if __name__ == '__main__': unittest.main()
