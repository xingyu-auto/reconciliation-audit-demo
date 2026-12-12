"""Pure parsing and normalisation helpers (amounts, dates, names, tokens, canonical JSON)."""

from __future__ import annotations

import hashlib
import json
import re
import string
import unicodedata
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

# ISO 4217 minor units for the few currencies that do not use two decimals.
_MINOR_UNITS = {
    "bif": 0, "clp": 0, "djf": 0, "gnf": 0, "isk": 0, "jpy": 0, "kmf": 0, "krw": 0,
    "pyg": 0, "rwf": 0, "ugx": 0, "vnd": 0, "vuv": 0, "xaf": 0, "xof": 0, "xpf": 0,
    "bhd": 3, "iqd": 3, "jod": 3, "kwd": 3, "lyd": 3, "omr": 3, "tnd": 3,
}

AMOUNT_RE = re.compile(r"-?\d+(?:\.\d+)?")
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
CURRENCY_RE = re.compile(r"[A-Za-z]{3}")
PAYOUT_TOKEN_RE = re.compile(r"\bpo_[A-Za-z0-9]+\b")

NAME_SUFFIXES = frozenset({"inc", "llc", "ltd", "corp", "corporation", "co"})


def canon(obj: Any) -> bytes:
    """Canonical JSON: sorted keys, no whitespace, UTF-8."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def minor_units(currency: str | None) -> int:
    return _MINOR_UNITS.get((currency or "").lower(), 2)


def quantum(places: int) -> Decimal:
    return Decimal(1).scaleb(-places)


# Contract section 1 (v1.6): |value| < 10^(15 - minor units), so a report cell (binary float,
# 15 significant digits) still round-trips to the cent. USD: below 10^13.
SIGNIFICANT_DIGITS = 15


def check_magnitude(value: Decimal, places: int) -> Decimal:
    exponent = SIGNIFICANT_DIGITS - places
    if abs(value) >= Decimal(10) ** exponent:
        raise ValueError(f"out of range (absolute value must be below 10^{exponent})")
    return value


def parse_amount(text: str, places: int) -> Decimal:
    """Strict major-unit decimal string; raises ValueError with an English reason."""
    if not AMOUNT_RE.fullmatch(text):
        raise ValueError(f"not a plain decimal amount: {text!r}")
    if "." in text and len(text.split(".", 1)[1]) > places:
        raise ValueError(f"amount {text!r} has more than {places} decimal places")
    try:
        value = Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - regex already guards this
        raise ValueError(f"not a decimal amount: {text!r}") from exc
    if not value.is_finite():
        raise ValueError(f"amount is not finite: {text!r}")
    return check_magnitude(value, places)


def parse_local_date(text: str) -> date:
    if not DATE_RE.fullmatch(text):
        raise ValueError(f"date must be YYYY-MM-DD: {text!r}")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"invalid calendar date: {text!r}") from exc


def parse_timestamp_local_date(text: str, tz: ZoneInfo) -> date:
    """ISO 8601 timestamp with an explicit offset, converted to a local date in tz."""
    try:
        ts = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"not an ISO 8601 timestamp: {text!r}") from exc
    if ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"timestamp has no time zone: {text!r}")
    return ts.astimezone(tz).date()


def money(value: Decimal, places: int = 2, rounding: str = "ROUND_HALF_UP") -> str:
    """Canonical amount string: fixed places, no sign on zero, no exponent."""
    q = value.quantize(quantum(places), rounding=rounding)
    if q == 0:
        q = abs(q)
    return format(q, "f")


def payout_tokens(*texts: str | None) -> set[str]:
    found: set[str] = set()
    for text in texts:
        if text:
            found.update(PAYOUT_TOKEN_RE.findall(text))
    return found


def normalize_customer(name: str | None) -> str:
    """Comparison key: lower case, punctuation removed, spaces collapsed, legal suffixes dropped."""
    if not name:
        return ""
    lowered = name.strip().lower()
    kept = "".join(
        ch for ch in lowered
        if not (unicodedata.category(ch).startswith("P") or ch in string.punctuation)
    )
    words = kept.split()
    while len(words) > 1 and words[-1] in NAME_SUFFIXES:
        words.pop()
    return " ".join(words)
