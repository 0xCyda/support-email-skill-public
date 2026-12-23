#!/usr/bin/env python3
"""Read privacy-safe last-mile tracking data from the ParcelPanel/CWILL API."""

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
import json
import os
import re
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'SYSTEMS/email'))
from support_api_retry import retry_read, ReadRecoveryError


API_URL = "https://open.parcelwill.com/api/v2/tracking/order"
SUPPORTED_DESTINATIONS = {"AU", "CA", "NZ", "US", "GB", "UK"}
US_EXCLUDED_LAST_MILE_CARRIERS = {"uniuni", "speedx", "swiftx"}

# Fail closed. Add a carrier only after its official tracking domain is verified.
OFFICIAL_CARRIER_DOMAINS = {
    "australia-post": {"auspost.com.au"},
    "australiapost": {"auspost.com.au"},
    "auspost": {"auspost.com.au"},
    "aramex": {"aramex.com", "aramex.com.au", "aramex.co.nz"},
    "aramex-au": {"aramex.com.au"},
    "canada-post": {"canadapost.ca", "canadapost-postescanada.ca"},
    "canadapost": {"canadapost.ca", "canadapost-postescanada.ca"},
    "uniuni": {"uniuni.com"},
    "nz-post": {"nzpost.co.nz"},
    "nzpost": {"nzpost.co.nz"},
    "new-zealand-post": {"nzpost.co.nz"},
    "usps": {"usps.com"},
    "gofo": {"gofoexpress.com", "gofo.com"},
    "gofoexpress": {"gofoexpress.com", "gofo.com"},
    "ups": {"ups.com"},
    "fedex": {"fedex.com"},
    "dhl": {"dhl.com"},
    "dhl-express": {"dhl.com"},
    "royal-mail": {"royalmail.com"},
    "royalmail": {"royalmail.com"},
    "evri": {"evri.com"},
    "yodel": {"yodel.co.uk"},
    "dpd": {"dpd.co.uk", "dpd.com"},
    "dpd-uk": {"dpd.co.uk"},
}


class ParcelPanelError(RuntimeError):
    pass


def normalise(value: str | None) -> str:
    return "-".join((value or "").strip().lower().replace("&", "and").split())


def host_matches(hostname: str, allowed_domain: str) -> bool:
    return hostname == allowed_domain or hostname.endswith(f".{allowed_domain}")


def verify_last_mile_url(
    *, carrier_code: str | None, carrier_name: str | None, carrier_url: str | None
) -> tuple[bool, str]:
    if not carrier_url:
        return False, "ParcelPanel has not supplied a last-mile carrier URL"

    parsed = urlparse(carrier_url)
    if parsed.scheme != "https" or not parsed.hostname:
        return False, "Last-mile carrier URL is not a valid HTTPS URL"

    lookup_keys = [normalise(carrier_code), normalise(carrier_name)]
    allowed = set()
    for key in lookup_keys:
        allowed.update(OFFICIAL_CARRIER_DOMAINS.get(key, set()))

    if not allowed:
        return False, "Last-mile carrier is not yet in the verified-domain registry"

    hostname = parsed.hostname.lower().rstrip(".")
    if not any(host_matches(hostname, domain) for domain in allowed):
        return False, "Last-mile URL does not match the carrier's verified official domain"

    return True, "verified"


def load_api_key() -> str:
    # Gateway injects an opaque sentinel; the proxy substitutes it only at
    # the protected store entry's exact bound hostname. No plaintext fallback.
    key = os.environ.get("CWILL_API_KEY", "").strip()
    if not key:
        raise ParcelPanelError(
            "CWILL_API_KEY is unavailable; run through Gateway exec with the protected store binding"
        )
    return key


def fetch_tracking(*, order_number: str | None, order_id: str | None) -> dict:
    params = {k: v for k, v in {"order_number": order_number, "order_id": order_id}.items() if v}
    request = Request(
        f"{API_URL}?{urlencode(params)}",
        headers={
            "Accept": "application/json",
            "User-Agent": _public_support.expand("__STORE_NAME__-Email-Support/1.0"),
            "x-parcelpanel-api-key": load_api_key(),
        },
    )

    def read(timeout):
        try:
            with urlopen(request, timeout=timeout) as response:
                payload = json.load(response)
            if not isinstance(payload, dict) or not isinstance(payload.get("order"), dict):
                raise ParcelPanelError("ParcelPanel returned an unexpected response shape")
            return payload
        except HTTPError as exc:
            if exc.code == 404:
                raise ParcelPanelError("Order not found in ParcelPanel") from None
            if exc.code == 401:
                raise ParcelPanelError("ParcelPanel rejected the configured API key") from None
            raise
    try:
        return retry_read(read, provider='cwill')
    except ReadRecoveryError as exc:
        error = ParcelPanelError(f'ParcelPanel request failed after retries ({exc.code}; {exc.attempts} attempts)')
        error.recovery = {'action': 'render_shopify_saved_tracking_url', 'retry_after_seconds': exc.retry_after,
                          'requires_fresh_order_and_parcel_match': True, 'api_coverage_complete': False}
        raise error from None
    except HTTPError as exc:
        raise ParcelPanelError(f'ParcelPanel HTTP {exc.code}; inspect access, do not retry permission failures') from None
    except URLError:
        raise ParcelPanelError('ParcelPanel transport denied or TLS verification failed; preserve protected egress') from None


def privacy_safe_result(
    payload: dict,
    expected_country_code: str | None,
    requested_order_number: str | None,
    requested_order_id: str | None,
) -> dict:
    order = payload["order"]
    destination = ((order.get("shipping_address") or {}).get("country_code") or "").upper()
    expected = (expected_country_code or "").upper()

    country_match = not expected or destination == expected or {destination, expected} == {"GB", "UK"}
    supported_destination = destination in SUPPORTED_DESTINATIONS
    if requested_order_number:
        returned = str(order.get("order_number") or "").lstrip("#").upper()
        order_match = returned == requested_order_number.lstrip("#").upper()
    else:
        order_match = str(order.get("order_id") or "") == str(requested_order_id)

    shipments = []
    for shipment in order.get("shipments") or []:
        last_mile = shipment.get("last_mile") or {}
        verified, reason = verify_last_mile_url(
            carrier_code=last_mile.get("carrier_code"),
            carrier_name=last_mile.get("carrier_name"),
            carrier_url=last_mile.get("carrier_url"),
        )
        # Owner's US customer-link policy is narrower than domain verification.
        # Preserve the registry and non-US handling; omit excluded US links.
        carrier_keys = {
            re.sub(r"[^a-z0-9]", "", str(value or "").lower())
            for value in (last_mile.get("carrier_code"), last_mile.get("carrier_name"))
        }
        if destination == "US" and carrier_keys & US_EXCLUDED_LAST_MILE_CARRIERS:
            verified = False
            reason = _public_support.expand("US last-mile carrier is excluded by owner policy; use __STORE_NAME__ ParcelPanel")
        usable = bool(order_match and country_match and supported_destination and verified)
        if not order_match:
            verification_reason = "ParcelPanel returned a different order"
        elif not country_match:
            verification_reason = "ParcelPanel destination does not match Shopify"
        elif not supported_destination:
            verification_reason = "Destination is outside the approved local-carrier workflow"
        else:
            verification_reason = reason
        shipments.append(
            {
                "status": shipment.get("status"),
                "status_label": shipment.get("status_label"),
                "substatus": shipment.get("substatus"),
                "substatus_label": shipment.get("substatus_label"),
                "fulfillment_date": shipment.get("fulfillment_date"),
                "last_mile_tracking_supported": shipment.get("last_mile_tracking_supported"),
                "last_mile": {
                    "carrier_name": last_mile.get("carrier_name"),
                    "carrier_code": last_mile.get("carrier_code"),
                    "tracking_number": last_mile.get("tracking_number"),
                    "carrier_url": last_mile.get("carrier_url") if usable else None,
                    "url_verified": usable,
                    "verification_reason": "verified" if usable else verification_reason,
                },
            }
        )

    return {
        "order_number": order.get("order_number"),
        "requested_order_match": order_match,
        "destination_country_code": destination or None,
        "expected_country_match": country_match,
        "supported_destination": supported_destination,
        "shipments": shipments,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Fetch privacy-safe destination-carrier tracking from ParcelPanel/CWILL."
    )
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--order-number")
    target.add_argument("--order-id")
    parser.add_argument(
        "--expected-country-code",
        help="Fail link verification when ParcelPanel's destination does not match this ISO code.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        payload = fetch_tracking(order_number=args.order_number, order_id=args.order_id)
        result = privacy_safe_result(
            payload,
            args.expected_country_code,
            args.order_number,
            args.order_id,
        )
    except ParcelPanelError as exc:
        print(json.dumps({"status": "blocked", "error": str(exc),
                          "recovery": getattr(exc, 'recovery', {'action': 'inspect_access_or_order',
                                                               'api_coverage_complete': False})}, indent=2))
        return 1

    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
