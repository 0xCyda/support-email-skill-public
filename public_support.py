"""Public deployment settings shared by the retained workflow scripts.

No network, credentials or file writes on import. Runtime data stays untracked.
"""
from __future__ import annotations

import json
from functools import lru_cache
import copy
import os
from pathlib import Path
import re
from zoneinfo import ZoneInfo

REPO = Path(__file__).resolve().parent
WORKSPACE = Path(os.environ.get('SUPPORT_WORKSPACE', str(REPO / 'workspace'))).resolve()


def config_path():
    return Path(os.environ.get('SUPPORT_CONFIG', str(REPO / 'config/support.local.json'))).expanduser().resolve()


def settings(*, required=False):
    path = config_path()
    if not path.is_file():
        if required:
            raise RuntimeError('Run python scripts/support.py init and tailor config/support.local.json first')
        path = REPO / 'config/support.example.json'
    value = copy.deepcopy(_load_settings(str(path), path.stat().st_mtime_ns))
    ZoneInfo(value['timezone'])
    if not re.fullmatch(r'[A-Za-z0-9_-]*', value.get('order_prefix', '')):
        raise ValueError('order_prefix must contain only letters, digits, underscore or hyphen')
    return value


@lru_cache(maxsize=8)
def _load_settings(path, modified):
    return json.loads(Path(path).read_text())


def expand(value):
    """Resolve identity/path markers in the retained, sanitised source."""
    config = settings()
    replacements = {
        '__SUPPORT_REPO__': str(REPO),
        '__SUPPORT_WORKSPACE__': str(WORKSPACE),
        '__SUPPORT_TIMEZONE__': config['timezone'],
        '__STORE_NAME__': config['store_name'],
        '__STORE_DOMAIN__': config['store_domain'],
        '__SUPPORT_EMAIL__': config['support_email'],
        '__SIGNATURE_NAME__': config['signature_name'],
        '__WAREHOUSE_CHAT__': config['legacy']['warehouse_chat'],
    }
    for marker, replacement in replacements.items():
        value = value.replace(marker, replacement)
    return value


def secret_path(name):
    root = Path(os.environ.get('SUPPORT_SECRETS_DIR', str(REPO / '.secrets'))).expanduser().resolve()
    return root / name


def gmail_credentials(scopes):
    """User OAuth by default; Workspace delegation is a separate opt-in."""
    config = settings(required=True)
    auth = config['gmail'].get('auth', 'oauth')
    if auth == 'service_account':
        from google.oauth2 import service_account
        credentials = service_account.Credentials.from_service_account_file(
            secret_path('gmail-service-account.json'), scopes=scopes)
        return credentials.with_subject(config['gmail']['expected_account'])
    if auth != 'oauth':
        raise ValueError('gmail.auth must be oauth or service_account')
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    path = secret_path('gmail-token.json')
    if not path.is_file():
        raise RuntimeError('Gmail OAuth is not configured; run scripts/support.py gmail-auth')
    credentials = Credentials.from_authorized_user_file(path)
    if not credentials.has_scopes(scopes):
        raise RuntimeError('Gmail token lacks requested scopes; review scopes and re-authorize')
    if credentials.expired and credentials.refresh_token:
        credentials.refresh(Request())
        from support_public.state import atomic_json
        atomic_json(path, json.loads(credentials.to_json()))
    if not credentials.valid:
        raise RuntimeError('Gmail authorization expired; run gmail-auth again')
    return credentials


def require_legacy_profile():
    config = settings(required=True)
    legacy = config['legacy']
    if not legacy.get('enabled') or not legacy.get('policy_reviewed'):
        raise RuntimeError('Retained scripts are opt-in: read references/legacy-scripts.md and review your policy first')


def require_email_send():
    require_legacy_profile()
    if not settings()['legacy'].get('allow_email_sends'):
        raise RuntimeError('Email sends are disabled in the public setup')


def require_shopify_write():
    require_legacy_profile()
    if not settings()['legacy'].get('allow_shopify_writes'):
        raise RuntimeError('Shopify writes are disabled in the public setup')


def shopify_credentials():
    from support_public.shopify import access_token, shop_host
    config = settings(required=True)
    return {'storeUrl': shop_host(config), 'accessToken': access_token(config)}
