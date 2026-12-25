from __future__ import annotations

from typing import Protocol


class CRMError(Exception):
    def __init__(self, message: str, retryable: bool):
        super().__init__(message)
        self.retryable = retryable


class CRMAdapter(Protocol):
    """One adapter per practice-management system. Add a system by implementing this."""

    name: str

    def push_intake(self, payload: dict, idempotency_key: str) -> dict:
        """Create the contact and matter. Must be safe to call twice with the same key."""
        ...
