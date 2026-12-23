"""Loopback routing must not weaken external proxy or workflow contracts."""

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
import os
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support_runtime import browser_environment


class BrowserEnvironmentTests(unittest.TestCase):
    def test_direct_support_alias_connects_without_a_startup_tab(self):
        script = Path(__file__).resolve().parents[4] / 'scripts/windows_chrome_harness.py'
        spec = importlib.util.spec_from_file_location('email_browser_wrapper', script)
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        with patch.dict(os.environ, {}, clear=True), patch.object(wrapper.subprocess, 'run',
                return_value=SimpleNamespace(returncode=0)):
            env = wrapper.prepare_harness('windows-support')
        self.assertEqual(env['BU_NAME'], 'managed-support')
        self.assertEqual(env['BH_ATTACH_ON_START'], '0')

    def test_interactive_work_startup_is_unchanged(self):
        script = Path(__file__).resolve().parents[4] / 'scripts/windows_chrome_harness.py'
        spec = importlib.util.spec_from_file_location('email_browser_wrapper', script)
        wrapper = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(wrapper)
        with patch.dict(os.environ, {}, clear=True), patch.object(wrapper.subprocess, 'run',
                return_value=SimpleNamespace(returncode=0)):
            env = wrapper.prepare_harness('windows-work')
        self.assertEqual(env['BU_NAME'], 'managed-work')
        self.assertNotIn('BH_ATTACH_ON_START', env)

    def test_child_bypasses_only_loopback_and_preserves_both_existing_lists(self):
        parent = {'HTTP_PROXY': 'http://proxy.invalid:8080', 'HTTPS_PROXY': 'http://proxy.invalid:8080',
                  'NO_PROXY': 'existing.example,127.0.0.1', 'no_proxy': 'other.example, localhost'}
        with patch.dict(os.environ, parent, clear=True):
            child = browser_environment(STORE_INQUIRY_CHECK_RECORDS='[]')
            self.assertEqual(dict(os.environ), parent)
        self.assertEqual(child['HTTP_PROXY'], parent['HTTP_PROXY'])
        self.assertEqual(child['HTTPS_PROXY'], parent['HTTPS_PROXY'])
        self.assertEqual(child['NO_PROXY'], child['no_proxy'])
        self.assertEqual(set(child['NO_PROXY'].split(',')),
                         {'existing.example', 'other.example', '127.0.0.1', 'localhost', '::1'})
        self.assertNotIn('*', child['NO_PROXY'])
        self.assertEqual(child['WINDOWS_CHROME_DAEMON'], 'windows-support')
        self.assertEqual(child['BH_ATTACH_ON_START'], '0')
        self.assertNotIn('BU_CDP_URL', child)
        self.assertEqual(child['STORE_INQUIRY_CHECK_RECORDS'], '[]')


if __name__ == '__main__':
    unittest.main()
