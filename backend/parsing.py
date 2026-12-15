"""Pure, dependency-light helpers shared by the backend.

These mirror the parsing/formatting logic in the desktop tool (sms_tool.py) but
are kept standalone so the FastAPI backend can import them without triggering
sms_tool.py's start-up side effects (which read config.json and may exit).
"""

import re

COUNTRY_CODE = "91"

# HLR lookups return brand names; map each to the key used in the operators table.
OPERATOR_ALIASES = {
    "jio": "jio", "reliance jio": "jio",
    "airtel": "airtel", "bharti airtel": "airtel",
    "vi": "idea", "vodafone": "idea", "idea": "idea",
    "vodafone idea": "idea", "vodafone-idea": "idea",
    "bsnl": "bsnl",
}


def normalize(number):
    """Identify/compare phone numbers by their last 10 digits."""
    digits = re.sub(r"\D", "", str(number or ""))
    return digits[-10:]


def is_valid_mobile(number):
    """True for a 10-digit Indian mobile (first digit 6-9)."""
    n = normalize(number)
    return bool(re.fullmatch(r"[6-9]\d{9}", n))


def operator_key(operator_name):
    """Canonical operators-table key for a brand name (via aliases)."""
    key = (operator_name or "").strip().lower()
    return OPERATOR_ALIASES.get(key, key)


def build_message(fmt, mobile):
    """Substitute the country-coded mobile into an operator's format string."""
    num = COUNTRY_CODE + normalize(mobile)
    fmt = fmt or "{num}"
    if "{num}" in fmt:
        return fmt.replace("{num}", num)
    return f"{fmt} {num}".strip()


def parse_location(text):
    """Pull (lat, long, maps_link) out of an operator's reply, if present."""
    text = text or ""
    m = re.search(r"https?://maps\.google\.com/maps\?q=(-?\d+\.\d+),(-?\d+\.\d+)", text)
    if m:
        return m.group(1), m.group(2), m.group(0)
    lat = re.search(r"Lat[.\s:]*(-?\d+\.\d+)", text, re.I)
    lng = re.search(r"Long[.\s:]*(-?\d+\.\d+)", text, re.I)
    return (lat.group(1) if lat else "",
            lng.group(1) if lng else "",
            "")


def queried_numbers(text):
    """Candidate queried mobiles echoed in a reply, best guess first."""
    text = text or ""
    cands = []
    m = re.search(r"(?:MOB|MSISDN)\s*[:\-]?\s*(\d{10,13})", text, re.I)
    if m:
        cands.append(m.group(1)[-10:])
    flat = re.sub(r"[\s\-]", "", text)
    cands += [n[-10:] for n in re.findall(r"\d{10,13}", flat)]
    seen, ordered = set(), []
    for c in cands:
        if c not in seen:
            seen.add(c)
            ordered.append(c)
    return ordered
