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
    """Normalise user input to E.164 (+<country><number>)."""
    digits = "".join(ch for ch in raw if ch.isdigit())
    if raw.strip().startswith("+"):
        return "+" + digits
    if len(digits) == 10:                       # bare 10-digit Indian number
        return "+" + DEFAULT_DIAL_CODE + digits
    if digits.startswith(DEFAULT_DIAL_CODE):     # already has country code
        return "+" + digits
    return "+" + digits


def lookup(raw_number: str) -> dict:
    phone = to_e164(raw_number)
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
    except urllib.error.URLError as e:
        return {"number": phone, "operator": None, "error": str(e)}

    if data.get("errors"):
        return {"number": phone, "operator": None,
                "error": data["errors"][0].get("message")}

    prod = (data.get("data") or {}).get("productByAttributes")
    if not prod:
        return {"number": phone, "operator": None,
                "error": "No operator found (invalid number or not supported)"}

    return {"number": phone, "operator": prod.get("brandName"),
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
