#!/usr/bin/env python3
"""Export Shopify's stored sent-email HTML through the authenticated Work browser.

Read-only: never resends email, changes orders, or sends/creates Gmail messages.
Consumer: email-support/references/order-confirmation-pdf.md.
"""
from __future__ import annotations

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

import argparse
import base64
from collections import Counter
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata
from zoneinfo import ZoneInfo
from support_runtime import BROWSER_COMMAND, browser_environment

ROOT = Path(__file__).resolve().parent
WORKSPACE = ROOT.parents[2]
ASSETS = Path(_public_support.expand('__SUPPORT_REPO__/assets/order-confirmations'))
PDF_PYTHON = WORKSPACE / '.venvs/pdfedit/bin/python'


def words(text):
    return Counter(re.findall(r'\w+', unicodedata.normalize('NFKC', text).casefold()))


def require_order(text, number):
    if set(re.findall(r'\bORD\d+\b', text.upper())) != {number}:
        raise RuntimeError('Email/PDF order identity is missing or inconsistent')


def capture_email(config):
    """Runs inside Browser Harness, using explicit CDP sessions for every page act."""
    from browser_harness.helpers import cdp, close_tab, list_tabs, switch_tab, wait, wait_for_load

    original = {t['targetId'] for t in list_tabs()}
    owned = []
    remaining = []

    def evaluate(session, expression):
        result = cdp('Runtime.evaluate', session_id=session, expression=expression,
                     returnByValue=True, awaitPromise=True, _timeout=30)
        if result.get('exceptionDetails'):
            # Avoid leaking a customer body or authenticated URL from JS errors.
            raise RuntimeError('Browser email extraction failed; no verified PDF')
        return result.get('result', {}).get('value')

    def await_condition(session, condition):
        expression = '''new Promise(resolve => {
          const check = () => { try { return Boolean(CONDITION); } catch { return false; } };
          if (check()) return resolve(true);
          const observer = new MutationObserver(() => {
            if (check()) { observer.disconnect(); resolve(true); }
          });
          observer.observe(document.documentElement || document,
            {subtree:true, childList:true, characterData:true, attributes:true});
          setTimeout(() => { observer.disconnect(); resolve(check()); }, 25000);
        })'''.replace('CONDITION', condition)
        if not evaluate(session, expression):
            page_text = evaluate(session, 'document.body?.innerText || ""') or ''
            if "doesn't have permission to view this page" in page_text and 'Switch Accounts' in page_text:
                raise RuntimeError(_public_support.expand('Work Shopify account lacks access to this store; select the existing __STORE_NAME__ account in Switch Accounts, then retry'))
            raise RuntimeError('Shopify email view did not load; check Work store access or timeline availability')

    def create_tab():
        # Explicit blank creation never reuses a pre-existing user's blank tab.
        target = cdp('Target.createTarget', url='about:blank', background=True)['targetId']
        if target in original:
            raise RuntimeError('Refusing to reuse a pre-existing browser tab')
        owned.append(target)
        return target, switch_tab(target)

    try:
        target, session = create_tab()
        cdp('Page.navigate', session_id=session, url=config['admin_url'])
        wait_for_load(timeout=30)
        # Shopify defers offscreen timeline rendering with content-visibility.
        # Its stored DOM text remains available before innerText is populated.
        await_condition(session, "document.body && document.body.textContent.includes('Timeline')")
        if evaluate(session, 'location.origin + location.pathname') != config['admin_url']:
            raise RuntimeError('Shopify redirected away from the exact order; login/store access needed')
        event_label = f"{config['kind']} confirmation email"
        await_condition(session,
            "document.body.textContent.toLowerCase().includes(" + json.dumps(event_label) + ") && "
            "[...document.querySelectorAll('button')].some(b=>b.textContent.trim()==='View email')")

        # Match the smallest ancestor containing one View email action and its
        # specific event text, never the nth button across the entire timeline.
        selection = '''(() => {
          const kind = KIND;
          const pattern = kind === 'order' ? /order confirmation email/i : /shipping confirmation email/i;
          const viewButtons = root => [...root.querySelectorAll('button')]
            .filter(b => b.textContent.trim() === 'View email');
          const matches = viewButtons(document).filter(button => {
            for (let parent=button.parentElement; parent; parent=parent.parentElement) {
              if (viewButtons(parent).length !== 1) break;
              if (pattern.test(parent.textContent)) return true;
            }
            return false;
          });
          if (matches.length !== 1) return {count:matches.length};
          matches[0].click();
          return {count:1};
        })()'''.replace('KIND', json.dumps(config['kind']))
        selected = evaluate(session, selection)
        if selected.get('count') != 1:
            raise RuntimeError(f"Expected one {config['kind']} confirmation; found {selected.get('count')}. Select the exact timeline event manually.")
        expected_title = f"View {config['kind']} confirmation email"
        await_condition(session,
            "document.querySelector('[role=dialog] iframe')?.srcdoc.includes(" + json.dumps(config['number']) + ")")
        ready = evaluate(session, '''new Promise(resolve => {
          const frame=document.querySelector('[role=dialog] iframe');
          const check=()=>Boolean(frame.contentDocument?.body?.innerText?.trim());
          if (check()) return resolve(true);
          const loaded=()=>{frame.removeEventListener('load',loaded);resolve(check());};
          frame.addEventListener('load',loaded);
          setTimeout(()=>{frame.removeEventListener('load',loaded);resolve(check());},20000);
        })''')
        if not ready:
            raise RuntimeError('Stored email iframe did not finish rendering')
        source = evaluate(session, r'''(() => {
          const dialog = document.querySelector('[role=dialog]');
          const frame = dialog.querySelector('iframe[srcdoc]');
          return {title:dialog.querySelector('h2')?.innerText,
            subject:frame.title, html:frame.srcdoc,
            delivery_status:dialog.querySelector('s-internal-badge')?.textContent?.trim() || 'unknown',
            active_content:frame.contentDocument ? [...frame.contentDocument.querySelectorAll('*')]
              .some(e=>e.matches('script,iframe,object,embed,meta[http-equiv="refresh"]') ||
                [...e.attributes].some(a=>/^on/i.test(a.name) || /^\s*javascript:/i.test(a.value))) : true,
            text:frame.contentDocument?.body?.innerText || ''};
        })()''')
        if source['title'] != expected_title or len(source['html']) < 100 or not source['text']:
            raise RuntimeError('Unexpected or empty Shopify sent-email preview: '
                f"title_matches={source['title'] == expected_title}, html_chars={len(source['html'])}, text_chars={len(source['text'])}")
        require_order(source['subject'], config['number'])
        require_order(source['text'], config['number'])
        if source['active_content']:
            raise RuntimeError('Email includes active content; use manual Shopify printing')

        _, render_session = create_tab()
        # Accept only inert email markup, then print the unchanged HTML. Global
        # script disabling also disables the image/font-readiness timers below.
        frame_id = cdp('Page.getFrameTree', session_id=render_session)['frameTree']['frame']['id']
        cdp('Page.setDocumentContent', session_id=render_session, frameId=frame_id, html=source['html'])
        loaded = evaluate(render_session, '''Promise.race([
          Promise.all([...document.images].map(img => img.complete ? Promise.resolve() :
            new Promise(resolve => {img.onload=resolve;img.onerror=resolve;})))
            .then(() => document.fonts.ready).then(() => true),
          new Promise(resolve => setTimeout(() => resolve(false), 20000))
        ])''')
        rendered = evaluate(render_session, '''({text:document.body.innerText,
          broken_images:[...document.images].filter(i=>!i.complete || !i.naturalWidth).length})''')
        if not loaded or rendered['broken_images'] or words(rendered['text']) != words(source['text']):
            raise RuntimeError('Original email render is incomplete or has missing assets')
        pdf = cdp('Page.printToPDF', session_id=render_session, printBackground=True,
                  displayHeaderFooter=False, paperWidth=8.2677, paperHeight=11.6929,
                  marginTop=0.4, marginBottom=0.4, marginLeft=0.4, marginRight=0.4)
        result = {**source, 'pdf':pdf['data']}
    finally:
        for target in reversed(owned):
            try:
                close_tab(target)
            except Exception:
                remaining.append(target)
        # Target.closeTarget acknowledges before destruction. Allow the browser
        # a bounded two seconds to propagate that event, without another close.
        for _ in range(10):
            current = {t['targetId'] for t in cdp('Target.getTargets')['targetInfos']}
            remaining = sorted(set(owned) & current)
            if not remaining:
                break
            wait(0.2)
    if remaining:
        raise RuntimeError('PDF captured, but task-tab cleanup is unverified: ' + ', '.join(remaining))
    return result


def inspect_pdf(path, *, trim_blank_trailing=False):
    code = '''import fitz,json,sys
data = None
with fitz.open(sys.argv[1]) as doc:
    removed = 0
    if sys.argv[2] == "trim":
        while len(doc) > 1:
            page = doc[-1]
            if page.get_text().strip() or list(page.annots()):
                break
            pix = page.get_pixmap(matrix=fitz.Matrix(1,1), colorspace=fitz.csRGB, alpha=False)
            if pix.samples != b"\\xff" * len(pix.samples):
                break
            doc.delete_page(len(doc)-1)
            removed += 1
        if removed:
            data = doc.tobytes()
    result = {"pages":len(doc), "texts":[page.get_text() for page in doc],
              "removed_blank_trailing_pages":removed}
if data is not None:
    from pathlib import Path
    Path(sys.argv[1]).write_bytes(data)
print(json.dumps(result))
'''
    run = subprocess.run([str(PDF_PYTHON), '-c', code, str(path),
                          'trim' if trim_blank_trailing else 'inspect'],
                         capture_output=True, text=True, timeout=30)
    if run.returncode:
        raise RuntimeError('PDF inspection failed; no verified artifact published')
    return json.loads(run.stdout)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--order', required=True, help='Exact order number, e.g. ORD37316')
    parser.add_argument('--kind', choices=('order', 'shipping'), default='order')
    args = parser.parse_args(argv)
    number = args.order.strip().lstrip('#').upper()
    if not re.fullmatch(r'ORD\d+', number):
        parser.error('--order must be an exact ORD order number')
    if not PDF_PYTHON.is_file():
        raise RuntimeError('The established PDF inspection environment is unavailable')
    from support_runtime import atomic_json, file_lock
    from support_shopify import graphql, order_by_number

    order = order_by_number(number)
    store = graphql('{shop{myshopifyDomain}}', {})['shop']['myshopifyDomain']
    if not re.fullmatch(r'[a-zA-Z0-9-]+\.myshopify\.com', store):
        raise RuntimeError('Unexpected Shopify store hostname')
    if order['name'].lstrip('#').upper() != number or not re.fullmatch(r'gid://shopify/Order/\d+', order['id']):
        raise RuntimeError('Exact Shopify order identity did not verify')
    admin_url = f"https://admin.shopify.com/store/{store.split('.')[0]}/orders/{order['id'].rsplit('/',1)[1]}"
    config = {'number':number, 'kind':args.kind, 'admin_url':admin_url}
    code = f"import runpy,json\nm=runpy.run_path({str(Path(__file__).resolve())!r})\nprint(json.dumps(m['capture_email']({config!r})))\n"
    env = browser_environment()
    with file_lock(ROOT / '.work-browser'):
        run = subprocess.run(BROWSER_COMMAND, input=code, env=env, text=True,
                             capture_output=True, timeout=210)
    if run.returncode:
        # The worker's deliberately sanitised RuntimeError is safe to report.
        error = next((line for line in reversed(run.stderr.splitlines()) if line.startswith('RuntimeError:')), '')
        raise RuntimeError(error or 'Browser export failed; no verified artifact published')
    source = json.loads(run.stdout)
    data = base64.b64decode(source.pop('pdf'), validate=True)
    if not data.startswith(b'%PDF-') or len(data) < 1000:
        raise RuntimeError('Browser did not return a valid PDF')

    # A unique private folder avoids replacing any previously attached evidence.
    destination = ASSETS / number
    destination.mkdir(parents=True, exist_ok=True, mode=0o700)
    run_dir = Path(tempfile.mkdtemp(prefix=f'{args.kind}-', dir=destination))
    pdf_path = run_dir / _public_support.expand(f'__STORE_NAME__-{number}-{args.kind}-confirmation.pdf')
    with tempfile.TemporaryDirectory(prefix='confirmation-', dir=WORKSPACE / 'tmp') as stage:
        staged_pdf = Path(stage) / pdf_path.name
        staged_pdf.write_bytes(data)
        os.chmod(staged_pdf, 0o600)
        # Chromium can paginate a wholly white trailing sheet. Remove only
        # pixel-proven blank trailing pages, never content or internal pages.
        inspection = inspect_pdf(staged_pdf, trim_blank_trailing=True)
        text = '\n'.join(inspection['texts'])
        require_order(text, number)
        if not inspection['pages'] or any(not t.strip() for t in inspection['texts']):
            raise RuntimeError('PDF has blank pages; inspect before attachment')
        if words(source['text']) - words(text):
            raise RuntimeError('PDF text is incomplete compared with the stored email')
        data = staged_pdf.read_bytes()
        os.replace(staged_pdf, pdf_path)
    manifest = {
        'version':1, 'order':order['name'], 'shopify_order_id':order['id'],
        'kind':args.kind, 'subject':source['subject'], 'delivery_status':source['delivery_status'],
        'source':'Shopify order timeline stored sent-email preview (unmodified iframe srcdoc)',
        'admin_url':admin_url,
        'exported_at_awst':datetime.now(ZoneInfo(_public_support.expand('__SUPPORT_TIMEZONE__'))).isoformat(timespec='seconds'),
        'source_html_sha256':hashlib.sha256(source['html'].encode()).hexdigest(),
        'pdf_sha256':hashlib.sha256(data).hexdigest(), 'pdf_bytes':len(data),
        'pages':inspection['pages'], 'source_text_coverage_verified':True,
        'removed_blank_trailing_pages':inspection['removed_blank_trailing_pages'],
        'visual_review_required':True, 'pdf':str(pdf_path), 'emails_sent':0,
    }
    atomic_json(pdf_path.with_suffix('.json'), manifest)
    print(json.dumps(manifest, indent=2))


if __name__ == '__main__':
    try:
        main()
    except (RuntimeError, subprocess.TimeoutExpired) as exc:
        print(json.dumps({'status':'blocked', 'error':str(exc), 'emails_sent':0}), file=sys.stderr)
        sys.exit(1)
