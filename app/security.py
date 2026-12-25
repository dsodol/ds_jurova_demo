"""API keys and PII redaction."""
from __future__ import annotations

import hashlib
import re
import secrets
from dataclasses import dataclass


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    role: str  # intake | staff | admin
    key_id: str

    @property
    def actor(self) -> str:
        return f"key:{self.key_id}"


def new_api_key() -> str:
    return "ifk_" + secrets.token_urlsafe(32)


def hash_key(key: str) -> str:
    # Keys are 256 bits of randomness, so a fast hash is enough (no password-style KDF needed).
    return hashlib.sha256(key.encode()).hexdigest()


# Order matters: longest digit runs first so a card number is not half-eaten as a phone number.
_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    ("CARD", re.compile(r"\b(?:\d[ -]?){12,15}\d\b")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)")),
    ("SIN", re.compile(r"(?<!\d)\d{3}[ -]?\d{3}[ -]?\d{3}(?!\d)")),
]


def redact(text: str | None) -> str | None:
    """Mask emails, card numbers, phone numbers and SIN-shaped numbers.

    Used for everything that leaves the primary record: step traces, error
    strings and logs. Names are not masked; traces are staff-only.
    """
    if text is None:
        return None
    for label, pattern in _PATTERNS:
        text = pattern.sub(f"[{label}]", text)
    return text
