"""Claude via the Anthropic Messages API. Reads ANTHROPIC_API_KEY from the environment."""
from __future__ import annotations

from .base import LLMError


class AnthropicLLM:
    provider = "anthropic"

    def __init__(self, model: str, api_key: str | None = None, timeout: float = 30.0):
        import anthropic  # imported lazily so the mock path needs no SDK

        self.model = model
        self._anthropic = anthropic
        # The SDK retries connection errors, 429s and 5xx itself (max_retries).
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=2)

    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        try:
            msg = self._client.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
            )
        except self._anthropic.APIError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc
        return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")
