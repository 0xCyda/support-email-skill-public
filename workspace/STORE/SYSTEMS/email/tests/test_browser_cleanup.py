"""No-send checks for owned-tab cleanup and retained drafts."""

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
import ast
import contextlib
import io
import json
from pathlib import Path
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_functions(filename, names, **namespace):
    tree = ast.parse((ROOT / filename).read_text())
    tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
    exec(compile(tree, filename, 'exec'), namespace)
    return types.SimpleNamespace(**namespace)


class CleanupTests(unittest.TestCase):
    def test_resend_attachment_failure_closes_only_newly_owned_target(self):
        def cdp(method, **kwargs):
            if method == 'Target.createTarget':
                return {'targetId': 'owned'}
            if method == 'Target.attachToTarget':
                raise RuntimeError('attach failed')
            raise AssertionError(method)
        cleanup = Mock()
        m = load_functions('delay-resend-whatsapp.py', {'main_resend'},
            os=types.SimpleNamespace(environ={'STORE_RESEND_ORDER': 'test-order'}),
            RESENDS=types.SimpleNamespace(read_text=lambda: json.dumps({
                'requests': {'test-order': {'status': 'send_unknown'}}})),
            _root=ROOT, file_lock=lambda path: contextlib.nullcontext(),
            json=json, cdp=Mock(side_effect=cdp), cleanup_whatsapp_tab=cleanup)
        with self.assertRaisesRegex(RuntimeError, 'attach failed'):
            m.main_resend()
        cleanup.assert_called_once_with('owned', None)

    def cleanup(self, value=False):
        def cdp(method, **kwargs):
            if method == 'Runtime.evaluate':
                return {'result': {'value': value}}
            return {'targetInfos': [{'targetId': 'user-tab'}]}
        return load_functions('size-change-whatsapp.py', {'cleanup_whatsapp_tab'},
                              cdp=Mock(side_effect=cdp), close_tab=Mock(), json=json)

    def test_empty_tab_closes_and_detaches_exact_session(self):
        m = self.cleanup()
        m.cleanup_whatsapp_tab('owned', 'session')
        m.close_tab.assert_called_once_with('owned')
        m.cdp.assert_any_call('Target.detachFromTarget', sessionId='session')

    def test_failed_attachment_closes_owned_blank(self):
        m = self.cleanup()
        m.cleanup_whatsapp_tab('owned', None)
        m.close_tab.assert_called_once_with('owned')
        self.assertFalse(any(c.args[0] == 'Runtime.evaluate' for c in m.cdp.call_args_list))

    def test_drafts_and_unknown_composer_preserved_and_reported(self):
        for value in (True, None):
            m = self.cleanup(value)
            with contextlib.redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(RuntimeError, 'cleanup unverified'):
                    m.cleanup_whatsapp_tab('owned', 'session')
            m.close_tab.assert_not_called()
            self.assertFalse(json.loads(output.getvalue())['retryable'])

    def test_close_failure_not_silent(self):
        m = self.cleanup()
        m.close_tab.side_effect = TimeoutError()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(RuntimeError):
                m.cleanup_whatsapp_tab('owned', 'session')

    def test_pdf_attachment_failure_closes_created_target(self):
        closed = []
        def cdp(method, **kwargs):
            if method == 'Target.createTarget':
                return {'targetId': 'owned'}
            return {'targetInfos': [{'targetId': 'user-tab'}]}
        helpers = types.ModuleType('browser_harness.helpers')
        helpers.cdp = cdp
        helpers.close_tab = closed.append
        helpers.list_tabs = lambda: [{'targetId': 'user-tab'}]
        helpers.switch_tab = Mock(side_effect=RuntimeError('attach failed'))
        helpers.wait = Mock()
        helpers.wait_for_load = Mock()
        m = load_functions('export-order-confirmation.py', {'capture_email'})
        with patch.dict('sys.modules', {'browser_harness': types.ModuleType('browser_harness'),
                                       'browser_harness.helpers': helpers}):
            with self.assertRaisesRegex(RuntimeError, 'attach failed'):
                m.capture_email({})
        self.assertEqual(closed, ['owned'])


if __name__ == '__main__':
    unittest.main()
