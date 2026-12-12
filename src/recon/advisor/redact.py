"""Privacy helpers for Advisor requests: in-memory customer pseudonyms and free-text scrubbing."""

from __future__ import annotations

import re

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")
LONG_NUMBER_RE = re.compile(r"\d{6,}")
TEXT_LIMIT = 200


def scrub_text(text: str) -> str:
    """Replace e-mails, phone numbers and long digit runs, in that order, then truncate."""
    text = EMAIL_RE.sub("[EMAIL]", text)
    text = PHONE_RE.sub("[PHONE]", text)
    text = LONG_NUMBER_RE.sub("[NUM]", text)
    return text[:TEXT_LIMIT]


class Pseudonyms:
    """Normalized customer name -> CUST_0001, CUST_0002, ... in order of first use. Memory only."""

    def __init__(self) -> None:
        self._codes: dict[str, str] = {}

    def code(self, normalized_name: str) -> str:
        found = self._codes.get(normalized_name)
        if found is None:
            found = f"CUST_{len(self._codes) + 1:04d}"
            self._codes[normalized_name] = found
        return found
