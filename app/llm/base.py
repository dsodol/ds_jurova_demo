from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol


class LLMError(Exception):
    """The provider call itself failed (timeout, rate limit, 5xx, auth)."""


@dataclass
class ToolCall:
    id: str
    name: str
    input: dict


@dataclass
class AgentTurn:
    """One model reply in a tool-using conversation: text, tool calls, or both."""
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)


class LLMClient(Protocol):
    provider: str
    model: str

    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        """Return the model's raw text reply. `task` names the workflow step."""
        ...

    def agent_turn(self, *, task: str, system: str, transcript: list[dict], tools: list[dict],
                   max_tokens: int = 1024) -> AgentTurn:
        """Advance a tool-using conversation by one model turn.

        `transcript` is provider-neutral, oldest first:
          {"role": "user", "text": str}
          {"role": "assistant", "text": str, "tool_calls": [ToolCall, ...]}
          {"role": "tool", "tool_call_id": str, "name": str, "content": str, "is_error": bool}
        `tools` entries are {"name", "description", "input_schema"} (JSON Schema).
        """
        ...
