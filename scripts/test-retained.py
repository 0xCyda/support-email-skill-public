#!/usr/bin/env python3
"""Run the retained synthetic regressions in a temporary network-denied copy."""
from pathlib import Path
import json
import base64
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='support-retained-tests-') as temporary:
    target = Path(temporary) / 'package'
    target.mkdir()
    inventory = json.loads((ROOT / 'scripts/source-inventory.json').read_text())['scripts']
    for rel in [*inventory, 'public_support.py', 'config/support.example.json']:
        src, dest = ROOT / rel, target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    shutil.copytree(ROOT / 'support_public', target / 'support_public', ignore=shutil.ignore_patterns('__pycache__'))
    config = json.loads((ROOT / 'config/support.example.json').read_text())
    # Existing business-day fixtures use a synthetic +08 timezone. No production
    # policy, state, email address, credentials or timezone is read by this runner.
    config['timezone'] = 'Asia/Singapore'
    config['gmail']['auth'] = 'service_account'
    config['catalogue']['legacy_upsell_sku'] = 'EXAMPLE-LEGACY-UPSELL'
    config['tracking']['restricted_origin_suffixes'] = ['ZX']
    config['legacy'].update(enabled=True, policy_reviewed=True, allow_email_sends=True, allow_shopify_writes=True)
    fixture = Path(temporary) / 'fixture.json'
    fixture.write_text(json.dumps(config))
    # Synthetic image only. No real merchant assets are copied or published.
    assets = target / 'assets'
    assets.mkdir()
    (assets / 'scamadviser-your-store-trust-score.png').write_bytes(base64.b64decode(
        'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a6YkAAAAASUVORK5CYII='))
    email_config = target / 'workspace/config/email'
    email_config.mkdir(parents=True, exist_ok=True)
    (email_config / 'retries.json').write_text(json.dumps({'delay_seconds': 1800, 'sources': {}}))
    guard = Path(temporary) / 'guard'
    guard.mkdir()
    (guard / 'sitecustomize.py').write_text('''import socket
def _blocked(*args, **kwargs):
    raise RuntimeError("Outbound network is disabled in synthetic tests")
socket.create_connection = _blocked
socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
''')
    env = {k: v for k, v in os.environ.items() if not any(s in k.upper() for s in ['TOKEN', 'SECRET', 'PASSWORD', 'SHOPIFY', 'GOOGLE_APPLICATION_CREDENTIALS', 'SUPPORT_'])}
    env.update(SUPPORT_CONFIG=str(fixture), SUPPORT_WORKSPACE=str(target / 'workspace'),
               SUPPORT_SECRETS_DIR=str(Path(temporary) / 'empty-secrets'),
               PYTHONPATH=os.pathsep.join([str(guard), str(target)]), PYTHONDONTWRITEBYTECODE='1')
    result = subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s',
        'workspace/STORE/SYSTEMS/email/tests', '-v'], cwd=target, env=env)
    raise SystemExit(result.returncode)
