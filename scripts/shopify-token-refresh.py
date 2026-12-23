#!/usr/bin/env python3
"""Refresh a configured token and update the private legacy client bridge."""
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from public_support import WORKSPACE, settings, shopify_credentials
from support_public.state import atomic_json

if __name__ == '__main__':
    settings(required=True)
    atomic_json(WORKSPACE / 'STORE/API/shopify/.shopify-credentials', shopify_credentials())
    print('Shopify token available; private legacy bridge updated. No token printed.')
