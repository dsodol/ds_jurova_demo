from __future__ import annotations

from typing import Protocol


class LLMError(Exception):
    """The provider call itself failed (timeout, rate limit, 5xx, auth)."""


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        """Return the model's raw text reply. `task` names the workflow step."""
        ...
