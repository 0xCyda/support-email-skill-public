"""Presentation rules for customer email, not for internal tracking evidence."""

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
import re


_GREETING = re.compile(
    r"\s*(?:hi|hello|hey|dear|good[ \t]+(?:morning|afternoon|evening))\b"
    r"(?:[ \t]+[^\s,!:;?]+){0,4}[ \t]*(?:[,!:]|\.(?=\s|$)|(?=[\r\n]|$))",
    re.IGNORECASE,
)


def _greeting_end(body: str) -> int:
    end = 0
    while match := _GREETING.match(body, end):
        end = match.end()
    return end


def with_one_greeting(body: str, greeting: str) -> str:
    """Replace consecutive opening salutations, keeping the actual reply and its spacing."""
    body = body.strip()
    end = _greeting_end(body)
    return greeting + body[end:] if end else greeting + "\n\n" + body


_NAMED_COURIERS = {
    re.sub(r"[\s-]+", "", name).casefold(): name for name in (
        "UPS", "USDS", "UDS", "USPS", "Australia Post", "AusPost", "FedEx",
        "DHL", "DHL Express", "Canada Post", "New Zealand Post", "NZ Post",
        "Royal Mail", "DPD", "Evri", "Yodel", "Aramex",
    )
}
_NAMED_COURIERS.update({
    "uniteddeliveryservice": "UDS", "unitedstatespostalservice": "USPS", "unitedparcelservice": "UPS",
})


def tracking_number_label(carrier: str) -> str:
    # Never interpolate the supplier's raw name, even for a new carrier.
    name = _NAMED_COURIERS.get(re.sub(r"[\s-]+", "", carrier).casefold())
    return f"{name} tracking number" if name else "Tracking number"


# Match URLs/contact details first: never rewrite an identifier to change prose.
_COPY_TOKEN = re.compile(
    r"(?P<locator>https?://[^\s<>]+|[\w.+-]+@[\w.-]+\.[a-z]{2,})|"
    r"\b(?:yan[\s-]*wen(?:[\s-]*(?:express|logistics))?|yun[\s-]*(?:express|track|tu)|4[\s-]*px|cai[\s-]*niao|"
    r"china[\s-]*post|sf[\s-]*express|cne(?:[\s-]*express)?|sun[\s-]*you|"
    r"jcex|ubi[\s-]*smart[\s-]*parcel|j\s*&\s*t[\s-]*express|orange[\s-]*connex|"
    r"speed[\s-]*pak|gofo(?:[\s-]*express)?|uni[\s-]*uni|speed[\s-]*x|swift[\s-]*x|"
    r"wan[\s-]*b(?:[\s-]*express)?|sdh[\s-]*express|intelcom|veho|[ei]mile|"
    r"(?:yto|zto|sto)[\s-]*express|sf[\s-]*international)\b",
    re.IGNORECASE,
)
_SCAN_ATTRIBUTION = re.compile(r"['’]s\s+(?:(?:latest|most recent|last|first)\s+)?(?:scan|tracking update)\b", re.I)


def customer_courier_copy(body: str) -> str:
    def replace(match):
        if match.lastgroup == "locator":
            return match.group()
        if _SCAN_ATTRIBUTION.match(match.string, match.end()):
            before = match.string[:match.start()].rstrip(" \t")
            return "The courier" if not before or before[-1] in ".!?\r\n" else "the courier"
        # Don't guess the grammar or alter an address in an ambiguous sentence.
        raise ValueError("Use 'the courier' instead of an unfamiliar carrier name in customer copy")

    start = _greeting_end(body)  # The customer's name is not a carrier attribution.
    return body[:start] + _COPY_TOKEN.sub(replace, body[start:])
