"""Fulfilled bundle interception timing, distinct from size-only amendments."""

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
from datetime import datetime, timezone


def warehouse_route(processed_at, now=None):
    start = datetime.fromisoformat(processed_at.replace('Z', '+00:00'))
    now = now or datetime.now(timezone.utc)
    if start.tzinfo is None or now.tzinfo is None:
        raise ValueError('Timezone-aware physical fulfilment timestamps required')
    hours = (now - start).total_seconds() / 3600
    if hours < 0:
        raise ValueError('Future physical fulfilment timestamp')
    return 'direct' if hours < 24 else 'question' if hours < 48 else 'outside_window'
