from __future__ import annotations

from ..config import Settings
from .base import LLMClient, LLMError


def build_llm(settings: Settings) -> LLMClient:
    if settings.llm_provider == "mock":
        from .mock_client import MockLLM

        return MockLLM()
    if settings.llm_provider == "anthropic":
        from .anthropic_client import AnthropicLLM

        return AnthropicLLM(model=settings.anthropic_model)
    if settings.llm_provider == "gemini":
        from .gemini_client import GeminiLLM

        return GeminiLLM(model=settings.gemini_model, thinking_level=settings.gemini_thinking_level or None)
    raise ValueError(f"unknown LLM_PROVIDER: {settings.llm_provider}")


__all__ = ["LLMClient", "LLMError", "build_llm"]
