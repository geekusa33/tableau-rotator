"""Helpers that keep identifiers and secret material out of logs and the journal."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

_PREFIX = b"tableau-rotator/v1:"


def fingerprint(value: str, length: int = 16) -> str:
    """Stable, non-reversible short identifier for a non-secret value (ARN, LUID, username).

    This is for correlating records, not for protecting secrets: never pass a
    password or private key here, because a short unsalted hash of a low-entropy
    secret can be brute-forced. Secret values are compared in memory only.
    """
    return hashlib.sha256(_PREFIX + value.encode("utf-8")).hexdigest()[:length]


def scrub(text: str, secrets: Iterable[str | None]) -> str:
    """Replace every occurrence of each secret in ``text`` with a marker."""
    for s in secrets:
        if s and len(s) >= 4:
            text = text.replace(s, "[REDACTED]")
    return text
