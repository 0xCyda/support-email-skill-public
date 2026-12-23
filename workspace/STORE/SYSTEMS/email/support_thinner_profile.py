"""Same-size SampleProduct profile replacements for the support Inbox and warehouse batch."""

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
from collections import Counter


PROFILE = re.compile(r"\b(?:thinner|slimmer|(?:low(?:er)?|thin|slim)[ -]profile)\b", re.I)
UNAVAILABLE_SIZES = {"US13", "US14", "US15"}


class UnavailableSize(ValueError):
    """A thinner SampleProduct version is not made in this warehouse size."""


def require_available(allocations):
    unavailable = UNAVAILABLE_SIZES.intersection(item["warehouse_size"] for item in allocations)
    if unavailable:
        raise UnavailableSize("No thinner version for men's " + ", ".join(sorted(unavailable)))


def instruction(order, allocations):
    if not re.fullmatch(r"ORD\d+", order) or not allocations:
        raise ValueError("Verified order and thinner-pair allocation required")
    parts = []
    seen = set()
    for item in allocations:
        size, quantity = item["warehouse_size"], item["quantity"]
        if not re.fullmatch(r"US[1-9]\d*", size) or size in seen or type(quantity) is not int or not 1 <= quantity <= 20:
            raise ValueError("Use one whole men's-US size and positive pair count per allocation")
        seen.add(size)
        parts.append(f"{size} Thinner version" + (f" x{quantity}" if quantity > 1 else ""))
    return f"Please send {order} " + " + ".join(parts)


def verify_request(record, intent, context, request_time):
    if (not context.get("complete") or not record.get("customer_context_fingerprint")
            or context.get("fingerprint") != record["customer_context_fingerprint"]):
        raise RuntimeError("Review the unchanged direct, form and Sent history before dispatch")
    current = " ".join(intent.split())
    quote = " ".join(record["thinner_request_quote"].split())
    if not quote or quote not in current:
        raise RuntimeError("Thinner-version request must quote the current authored intent")
    if re.search(r"\b(?:don't|don’t|do not|no longer)\s+(?:want|need|send|ship|replace)\b[^.!?]{0,60}\b(?:thin\w*|slim\w*|replacement|version)\b", current, re.I):
        raise RuntimeError("Customer declined the replacement; reconcile their current intent")
    if re.fullmatch(r"(?:hi[^,]*,\s*)?(?:do you (?:have|make|sell|stock|offer)|is there)\b[^.?!]*[?.!]*", quote, re.I):
        raise RuntimeError("An availability question alone is not a shipment request")
    # The Inbox reviewer distinguishes requests from questions, refusals and
    # unmet conditions. A short acceptance needs an actual earlier Sent offer.
    if not PROFILE.search(quote):
        if re.search(r"\b(?:no thanks|no thank you|not interested|rather not|refund instead)\b", quote, re.I):
            raise RuntimeError("A declined offer is not a shipment request")
        if not any(m["message_id"] == record.get("thinner_offer_message_id")
                   and m["direction"] == "outbound" and not m["is_draft"]
                   and m["internal_date_ms"] < request_time and PROFILE.search(m["body"])
                   for thread in context["threads"] for m in thread["messages"]):
            raise RuntimeError("Short acceptance must be linked to the reviewed thinner-version offer")


def verify_allocation(lines, allocations):
    available = Counter()
    for item in lines:
        # Some historical variants have independently selected AU and US
        # labels. Do not silently convert a conflicting AU label into a US size.
        labels = re.findall(r"\b(?:men(?:['’]?s)?|m)\s*(AU|US)\s*(\d+)\b", item["variant_title"], re.I)
        sizes = {int(number) + (market.upper() == "AU") for market, number in labels}
        if len(sizes) != 1 or (item.get("current_variant_sku") and item.get("sku") != item["current_variant_sku"]):
            raise RuntimeError("Original SampleProduct size or SKU is ambiguous; reconcile before dispatch")
        available[f"US{sizes.pop()}"] += item["quantity"]
    if any(item["quantity"] > available[item["warehouse_size"]] for item in allocations):
        raise RuntimeError("Thinner pairs must match the affected original sizes and quantities")
