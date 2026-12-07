#!/usr/bin/env python3
"""
operator_lookup.py — find the CURRENT mobile operator for a phone number.

Uses recharge.com's internal HLR lookup (GraphQL). This is MNP-aware: it returns
the operator the number is currently on, even if it was ported (unlike offline
number-allocation databases).

Usage:
    python operator_lookup.py 9123456789
    python operator_lookup.py +919123456789
    python operator_lookup.py 9123456789 9876543210 9000000001   # multiple
"""

import sys
import json
import ssl
import urllib.request
import urllib.error

ENDPOINT = "https://www.recharge.com/v2/graphql"
DEFAULT_DIAL_CODE = "91"   # India
REDEEM_COUNTRY = "IN"
LOCALE = "en"

QUERY = (
    "query op($phoneNumber:String!,$localeSlug:LocaleSlug!){"
    "productByAttributes(phoneNumber:$phoneNumber,localeSlug:$localeSlug){"
    "id brandName slug}}"
)


def to_e164(raw: str) -> str:
    """Normalize an Indian mobile input to E.164 and reject malformed values."""
    value = str(raw or "").strip()
    digits = "".join(ch for ch in value if ch.isdigit())
    if not digits:
        raise ValueError("phone number is empty")
    if value.startswith("+"):
        if not 10 <= len(digits) <= 15:
            raise ValueError("international phone number must contain 10-15 digits")
        return "+" + digits
    if len(digits) == 10:
        return "+" + DEFAULT_DIAL_CODE + digits
    if digits.startswith(DEFAULT_DIAL_CODE) and len(digits) == 12:
        return "+" + digits
    if 10 <= len(digits) <= 15:
        return "+" + digits
    raise ValueError("phone number must be a 10-digit Indian number or a valid international number")


def lookup(raw_number: str) -> dict:
    try:
        phone = to_e164(raw_number)
    except ValueError as exc:
        return {"number": str(raw_number or ""), "operator": None, "error": str(exc)}
    body = json.dumps({
        "query": QUERY,
        "variables": {"phoneNumber": phone, "localeSlug": LOCALE},
    }).encode()

    req = urllib.request.Request(
        ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "recharge-label": "recharge.com",
            "Origin": "https://www.recharge.com",
            "User-Agent": "Mozilla/5.0",
        },
        method="POST",
    )
    ctx = ssl.create_default_context()
    try:
        with urllib.request.urlopen(req, context=ctx, timeout=20) as resp:
            data = json.loads(resp.read().decode())
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {"number": phone, "operator": None, "error": str(e)}
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return {"number": phone, "operator": None, "error": f"Invalid operator lookup response: {e}"}

    if not isinstance(data, dict):
        return {"number": phone, "operator": None, "error": "Unexpected operator lookup response"}
    errors = data.get("errors")
    if errors:
        first = errors[0] if isinstance(errors, list) and errors else errors
        message = first.get("message") if isinstance(first, dict) else str(first)
        return {"number": phone, "operator": None, "error": message or "Operator lookup failed"}

    payload = data.get("data")
    prod = payload.get("productByAttributes") if isinstance(payload, dict) else None
    if not isinstance(prod, dict):
        return {"number": phone, "operator": None,
                "error": "No operator found (invalid number or not supported)"}

    brand = prod.get("brandName")
    if not isinstance(brand, str) or not brand.strip():
        return {"number": phone, "operator": None,
                "error": "Operator lookup response did not include a brand name"}
    return {"number": phone, "operator": brand.strip(),
            "slug": prod.get("slug"), "id": prod.get("id"), "error": None}


def main():
    nums = sys.argv[1:]
    if not nums:
        nums = [input("Enter phone number: ").strip()]

    for n in nums:
        r = lookup(n)
        if r["operator"]:
            print(f"{r['number']}  ->  {r['operator']}")
        else:
            print(f"{r['number']}  ->  (unknown)  [{r['error']}]")


if __name__ == "__main__":
    main()
