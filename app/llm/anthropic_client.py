"""Claude via the Anthropic Messages API. Reads ANTHROPIC_API_KEY from the environment."""
from __future__ import annotations

from .base import AgentTurn, LLMError, ToolCall


def to_anthropic_messages(transcript: list[dict]) -> list[dict]:
    """Convert the neutral transcript to Messages API shape.

    Tool results that answer one assistant turn must travel together in a
    single user message, each tied to its tool_use id.
    """
    messages: list[dict] = []
    for item in transcript:
        if item["role"] == "user":
            messages.append({"role": "user", "content": item["text"]})
        elif item["role"] == "assistant":
            blocks: list[dict] = []
            if item.get("text"):
                blocks.append({"type": "text", "text": item["text"]})
            for call in item.get("tool_calls", []):
                blocks.append({"type": "tool_use", "id": call.id, "name": call.name, "input": call.input})
            messages.append({"role": "assistant", "content": blocks})
        elif item["role"] == "tool":
            result = {"type": "tool_result", "tool_use_id": item["tool_call_id"], "content": item["content"],
                      "is_error": bool(item.get("is_error"))}
            last = messages[-1] if messages else None
            if last and last["role"] == "user" and isinstance(last["content"], list):
                last["content"].append(result)
            else:
                messages.append({"role": "user", "content": [result]})
        else:
            raise ValueError(f"unknown transcript role: {item['role']}")
    return messages


class AnthropicLLM:
    provider = "anthropic"

    def __init__(self, model: str, api_key: str | None = None, timeout: float = 30.0):
        import anthropic  # imported lazily so the mock path needs no SDK

        self.model = model
        self._anthropic = anthropic
        # The SDK retries connection errors, 429s and 5xx itself (max_retries).
        self._client = anthropic.Anthropic(api_key=api_key, timeout=timeout, max_retries=2)

    def _create(self, **kwargs):
        try:
            return self._client.messages.create(model=self.model, **kwargs)
        except self._anthropic.APIError as exc:
            raise LLMError(f"{type(exc).__name__}: {exc}") from exc

    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        msg = self._create(max_tokens=max_tokens, system=system, messages=[{"role": "user", "content": user}])
        return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text")

    def agent_turn(self, *, task: str, system: str, transcript: list[dict], tools: list[dict],
                   max_tokens: int = 1024) -> AgentTurn:
        msg = self._create(max_tokens=max_tokens, system=system, messages=to_anthropic_messages(transcript),
                           tools=tools)
        text = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text")
        calls = [ToolCall(id=b.id, name=b.name, input=dict(b.input or {}))
                 for b in msg.content if getattr(b, "type", "") == "tool_use"]
        return AgentTurn(text=text, tool_calls=calls)
