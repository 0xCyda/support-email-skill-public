"""No browser or sends: exercise the support CLI's actual ownership guard."""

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
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support_browser_tabs import BrowserCleanupError, OwnedTabGuard, OWNER


class FakeBrowser:
    def __init__(self):
        self.pages = {'user': {'targetId': 'user', 'type': 'page', 'url': 'about:blank'}}
        self.closed = []
        self.counter = 0
        self.current = 'user'
        self.empty = True
        self.history = ['about:blank']
        self.fail_attach = False
        self.fail_close = False
        self.helpers = types.SimpleNamespace(cdp=self.cdp, new_tab=lambda url='about:blank': 'user',
            switch_tab=self.switch_tab, goto_url=self.goto_url, close_tab=self.close_tab)

    def cdp(self, method, **kwargs):
        if method == 'Target.createTarget':
            self.counter += 1
            tid = f'owned-{self.counter}'
            self.pages[tid] = {'targetId': tid, 'type': 'page', 'url': kwargs['url']}
            return {'targetId': tid}
        if method == 'Target.getTargets':
            return {'targetInfos': list(self.pages.values())}
        if method == 'Target.getTargetInfo':
            return {'targetInfo': dict(self.pages[kwargs['targetId']])}
        if method == 'Target.attachToTarget':
            if self.fail_attach:
                self.fail_attach = False
                raise RuntimeError('attachment failed')
            return {'sessionId': 'session-' + kwargs['targetId']}
        if method == 'Page.getNavigationHistory':
            return {'currentIndex': 0, 'entries': [{'url': u} for u in self.history]}
        if method == 'Runtime.evaluate':
            return {'result': {'value': self.empty}}
        if method == 'Target.detachFromTarget':
            return {}
        raise AssertionError(method)

    def switch_tab(self, tid):
        self.helpers.cdp('Target.attachToTarget', targetId=tid, flatten=True)
        self.current = tid

    def goto_url(self, url):
        self.pages[self.current]['url'] = url

    def close_tab(self, tid):
        if not self.fail_close:
            self.pages.pop(tid)
            self.closed.append(tid)


class TabGuardTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.browser = FakeBrowser()
        self.guard = OwnedTabGuard(self.browser.helpers, self.tmp.name)
        self.output = contextlib.redirect_stderr(io.StringIO())
        self.output.__enter__()
        self.addCleanup(self.output.__exit__, None, None, None)

    def test_wrong_return_type_after_creation_cannot_leak_a_blank(self):
        with self.assertRaises(TypeError):
            with self.guard:
                self.browser.helpers.new_tab()['targetId']
        self.assertEqual(set(self.browser.pages), {'user'})
        self.assertTrue(json.loads(self.guard.path.read_text())['cleanup_verified'])

    def test_records_id_durably_before_attachment_can_fail(self):
        self.browser.fail_attach = True
        with self.assertRaisesRegex(RuntimeError, 'attachment failed'):
            with self.guard:
                self.browser.helpers.new_tab()
        state = json.loads(self.guard.path.read_text())
        self.assertEqual(state['targets'], ['owned-1'])
        self.assertTrue(state['cleanup_verified'])
        self.assertEqual(self.browser.closed, ['owned-1'])

    def test_no_silent_reuse_of_preexisting_blank(self):
        with self.guard:
            tid = self.browser.helpers.new_tab()
            self.assertEqual(tid, 'owned-1')
            self.assertNotEqual(tid, 'user')
        self.assertIn('user', self.browser.pages)

    def test_direct_target_creation_is_also_owned(self):
        with self.guard:
            self.browser.helpers.cdp('Target.createTarget', url='about:blank')
        self.assertEqual(self.browser.closed, ['owned-1'])

    def test_existing_cleanup_and_navigated_target_need_no_second_close(self):
        with self.guard:
            tid = self.browser.helpers.new_tab('https://tracking.invalid/')
            self.browser.helpers.close_tab(tid)
        self.assertEqual(self.browser.closed, ['owned-1'])

    def test_navigated_page_or_draft_retained_and_success_becomes_failure(self):
        with self.assertRaisesRegex(BrowserCleanupError, 'cleanup unverified'):
            with self.guard:
                self.browser.helpers.new_tab('https://web.whatsapp.com/')
        self.assertEqual(self.browser.closed, [])
        self.assertFalse(json.loads(self.guard.path.read_text())['cleanup_verified'])

    def test_blank_with_content_is_never_closed(self):
        self.browser.empty = False
        with self.assertRaises(BrowserCleanupError):
            with self.guard:
                self.browser.helpers.new_tab()
        self.assertEqual(self.browser.closed, [])

    def test_blank_after_navigating_away_is_never_treated_as_empty_scratch(self):
        self.browser.history = ['about:blank', 'https://work.invalid/']
        with self.assertRaises(BrowserCleanupError):
            with self.guard:
                self.browser.helpers.new_tab()
        self.assertEqual(self.browser.closed, [])

    def test_raw_inventory_detects_failed_close(self):
        self.browser.fail_close = True
        with self.assertRaises(BrowserCleanupError):
            with self.guard:
                self.browser.helpers.new_tab()
        self.assertFalse(json.loads(self.guard.path.read_text())['cleanup_verified'])

    def test_owned_popup_closed_without_sweeping_another_tasks_new_blank(self):
        with self.guard:
            tid = self.browser.helpers.new_tab()
            self.browser.pages['popup'] = {'targetId': 'popup', 'type': 'page',
                                            'url': 'about:blank', 'openerId': tid}
            self.browser.pages['other-task'] = {'targetId': 'other-task', 'type': 'page', 'url': 'about:blank'}
        self.assertEqual(set(self.browser.closed), {'owned-1', 'popup'})
        self.assertEqual(set(self.browser.pages), {'user', 'other-task'})

    def test_dead_owner_blank_is_recovered_from_manifest(self):
        path = Path(self.tmp.name) / 'orphan.json'
        path.write_text(json.dumps({**self.guard.state, 'pid': 123456789,
                                    'targets': ['owned-old'], 'owner': OWNER}))
        self.browser.pages['owned-old'] = {'targetId': 'owned-old', 'type': 'page', 'url': 'about:blank'}
        with patch('support_browser_tabs.os.kill', side_effect=ProcessLookupError):
            with self.guard:
                pass
        self.assertEqual(self.browser.closed, ['owned-old'])
        self.assertTrue(json.loads(path.read_text())['cleanup_verified'])

    def test_active_owner_manifest_is_not_touched(self):
        path = Path(self.tmp.name) / 'active.json'
        original = json.dumps({**self.guard.state, 'targets': ['user']})
        path.write_text(original)
        with patch('support_browser_tabs.os.kill', return_value=None):
            with self.guard:
                pass
        self.assertEqual(self.browser.closed, [])
        self.assertEqual(path.read_text(), original)

    def test_navigated_orphan_preserved(self):
        path = Path(self.tmp.name) / 'orphan.json'
        path.write_text(json.dumps({**self.guard.state, 'pid': 123456789, 'targets': ['draft']}))
        self.browser.pages['draft'] = {'targetId': 'draft', 'type': 'page', 'url': 'https://web.whatsapp.com/'}
        with patch('support_browser_tabs.os.kill', side_effect=ProcessLookupError):
            with self.assertRaisesRegex(BrowserCleanupError, 'cleanup unverified'):
                with self.guard:
                    pass
        self.assertEqual(self.browser.closed, [])
        self.assertEqual(json.loads(path.read_text())['status'], 'retained')

    def test_helper_hooks_restored_after_exception(self):
        original = self.browser.helpers.new_tab
        with self.assertRaisesRegex(ValueError, 'task failed'):
            with self.guard:
                raise ValueError('task failed')
        self.assertIs(self.browser.helpers.new_tab, original)
        self.assertEqual(self.browser.helpers.cdp, self.browser.cdp)


if __name__ == '__main__':
    unittest.main()
