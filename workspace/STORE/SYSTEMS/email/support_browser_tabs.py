"""Email CLI tab ownership, including failures before a helper returns its ID.

Only proven-empty owned blanks are recovered automatically. A leaked navigated
page may contain a draft or a login step: preserve it and fail cleanup visibly.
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

import json
import os
from pathlib import Path
import sys
import uuid

from support_runtime import atomic_json, now_iso


STATE_DIR = Path(__file__).resolve().parents[3] / 'logs/browser-tabs/support'
OWNER = 'email-browser-runner'


class BrowserCleanupError(RuntimeError):
    pass


class OwnedTabGuard:
    def __init__(self, helpers, state_dir=STATE_DIR):
        self.helpers = helpers
        self.raw_cdp = helpers.cdp
        self.original_new_tab = helpers.new_tab
        self.orphan_remaining = []
        self.state_dir = Path(state_dir)
        self.path = self.state_dir / (uuid.uuid4().hex + '.json')
        self.state = {
            'version': 1, 'owner': OWNER, 'pid': os.getpid(),
            'endpoint': os.environ.get('BU_CDP_URL', ''),
            'daemon': os.environ.get('BU_NAME', ''),
            'started_at': now_iso(), 'status': 'active', 'targets': [],
        }

    def save(self):
        atomic_json(self.path, self.state)

    def cdp(self, method, *args, **kwargs):
        result = self.raw_cdp(method, *args, **kwargs)
        if method == 'Target.createTarget':
            # Persist BEFORE returning to new_tab/switch_tab or customer code.
            self.state['targets'].append(result['targetId'])
            self.save()
        return result

    def new_tab(self, url='about:blank'):
        # Core new_tab may reuse an attached pre-existing blank. Email jobs
        # must never navigate a tab merely because it happens to be blank.
        tid = self.cdp('Target.createTarget', url='about:blank', background=True)['targetId']
        self.helpers.switch_tab(tid)
        if url != 'about:blank':
            self.helpers.goto_url(url)
        return tid  # Same public return contract as Browser Harness.

    def pages(self):
        return {t['targetId']: t for t in self.raw_cdp('Target.getTargets')['targetInfos']
                if t.get('type') == 'page'}

    def close_empty_blank(self, tid):
        info = self.raw_cdp('Target.getTargetInfo', targetId=tid)['targetInfo']
        if info.get('type') != 'page' or info.get('url') != 'about:blank':
            raise BrowserCleanupError('Nonblank owned tab retained for review')
        session = self.raw_cdp('Target.attachToTarget', targetId=tid, flatten=True)['sessionId']
        try:
            history = self.raw_cdp('Page.getNavigationHistory', session_id=session)
            if (history.get('currentIndex') != 0 or len(history.get('entries', [])) != 1
                    or history['entries'][0].get('url') != 'about:blank'):
                raise BrowserCleanupError('Owned blank has navigation history; retained')
            empty = self.raw_cdp('Runtime.evaluate', session_id=session, returnByValue=True,
                expression="""location.href === 'about:blank' &&
                    document.head != null && document.body != null &&
                    [...document.head.children].every(e => e.tagName === 'TITLE') &&
                    document.body.childNodes.length === 0 && window.frames.length === 0""")
            if empty.get('exceptionDetails') or empty.get('result', {}).get('value') is not True:
                raise BrowserCleanupError('Owned blank content unverified; retained')
            # Recheck URL immediately before closing, not just at inventory time.
            current = self.raw_cdp('Target.getTargetInfo', targetId=tid)['targetInfo']
            if current.get('url') != 'about:blank':
                raise BrowserCleanupError('Owned tab navigated during cleanup; retained')
            self.helpers.close_tab(tid)
        finally:
            try:
                self.raw_cdp('Target.detachFromTarget', sessionId=session)
            except Exception:
                pass  # Closing the target also detaches its sessions.

    def cleanup(self, state, path):
        pages = self.pages()
        owned = set(state['targets'])
        # Popups are ours only through an exact owned opener chain, not by URL
        # or a before/after difference that could capture another task's work.
        while True:
            children = {tid for tid, info in pages.items() if info.get('openerId') in owned}
            if children <= owned:
                break
            owned.update(children)
        state['targets'] = sorted(owned)
        atomic_json(path, state)
        errors = {}
        for tid in owned & pages.keys():
            try:
                self.close_empty_blank(tid)
            except Exception as exc:
                errors[tid] = str(exc)
        remaining = sorted(owned & self.pages().keys())
        state.update(status='retained' if remaining else 'closed',
                     cleanup_verified=not remaining, remaining=remaining,
                     errors=errors, checked_at=now_iso())
        atomic_json(path, state)
        return state

    def recover_orphan_blanks(self):
        for path in self.state_dir.glob('*.json'):
            state = json.loads(path.read_text())
            if (state.get('version') != 1 or state.get('owner') != OWNER
                    or state.get('endpoint') != self.state['endpoint']
                    or state.get('status') == 'closed'):
                continue
            pid = state.get('pid')
            if not isinstance(pid, int) or pid <= 0:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                result = self.cleanup(state, path)
                if not result['cleanup_verified']:
                    self.orphan_remaining.extend(result['remaining'])
                    print(json.dumps({'orphan_browser_tabs_retained': result['remaining']}), file=sys.stderr)
            except PermissionError:
                continue

    def __enter__(self):
        self.recover_orphan_blanks()
        self.helpers.cdp = self.cdp
        self.helpers.new_tab = self.new_tab
        return self

    def __exit__(self, exc_type, exc, traceback):
        try:
            if not self.state['targets'] and not self.orphan_remaining:
                return False
            result = (self.cleanup(self.state, self.path) if self.state['targets'] else
                      {'cleanup_verified': True, 'targets': [], 'remaining': []})
            remaining = sorted(set(result['remaining'] + self.orphan_remaining))
            print(json.dumps({'browser_cleanup': {
                'verified': not remaining, 'owned_count': len(result['targets']),
                'remaining': remaining,
            }}), file=sys.stderr)
            if remaining:
                raise BrowserCleanupError('Email browser cleanup unverified; owned tabs preserved for review')
        finally:
            self.helpers.cdp = self.raw_cdp
            self.helpers.new_tab = self.original_new_tab
        return False
