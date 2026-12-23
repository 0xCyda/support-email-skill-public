"""Verify that pagination cleanup cannot discard original email content."""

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
import importlib.util
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('confirmation_pagination', ROOT / 'export-order-confirmation.py')
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


@unittest.skipUnless(export.PDF_PYTHON.is_file(), 'Established PDF environment unavailable')
class ConfirmationPaginationTests(unittest.TestCase):
    def test_only_pixel_blank_trailing_pages_removed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'confirmation.pdf'
            code = '''import fitz,sys
doc=fitz.open()
doc.new_page().insert_text((40,40), "Order ORD12345 - men's US7")
doc.new_page()
page=doc.new_page()
page.draw_rect(fitz.Rect(40,40,60,60), color=(0,0,0), fill=(0,0,0))
doc.new_page()
doc.save(sys.argv[1])
'''
            subprocess.run([str(export.PDF_PYTHON), '-c', code, str(path)], check=True)
            observed = export.inspect_pdf(path)
            self.assertEqual(observed['pages'], 4)
            result = export.inspect_pdf(path, trim_blank_trailing=True)
            self.assertEqual(result['removed_blank_trailing_pages'], 1)
            self.assertEqual(result['pages'], 3)
            self.assertIn('ORD12345', result['texts'][0])
            # The internal blank and the content-only final page both remain.
            self.assertEqual(result['texts'][1:], ['', ''])
            self.assertEqual(export.inspect_pdf(path, trim_blank_trailing=True)['removed_blank_trailing_pages'], 0)


if __name__ == '__main__':
    unittest.main()
