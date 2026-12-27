"""Gemini through the Gemini API's generateContent endpoint. Reads GEMINI_API_KEY from the environment.

Plain REST over httpx, no SDK, so every field that goes to the provider is visible in this file.

generateContent is stateless: each request carries the whole conversation, and nothing about an
intake is kept on the provider's side as conversation state. Google now recommends its newer
Interactions API for new work. That one keeps state on the server unless told not to, which is
the wrong default for a law firm's intake, so this client stays on generateContent.

What the current models (Gemini 3 and later) require, and where this file does it:
  * A tool call comes back with a thought signature and an id. Both must be returned exactly as
    received, or the next request is refused. So the model's turn is kept whole (AgentTurn.raw)
    and replayed unchanged.
  * All results of one model turn travel together in one user turn, each with the id and the
    name of its call.
  * Sampling parameters (temperature and the like) stay at their defaults, as Google asks.

Not verified against the live API when written: no key was available. Request shapes follow
Google's REST documentation as of December 2026, and tests/test_gemini.py pins them.
"""
from __future__ import annotations

import os
import re
import time
from typing import Callable

import httpx

from .base import AgentTurn, LLMError, ToolCall

BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
# Thinking tokens count against the output budget on current models, so the pipeline's small
# per-step limits would cut replies short. One ceiling is used for every call instead: far above
# what a step writes, with room for a higher thinking level, and still an end to a runaway reply.
MAX_OUTPUT_TOKENS = 16384
THINKING_LEVELS = ("minimal", "low", "medium", "high")
DEFAULT_RATE_LIMIT_WAIT = 15.0
# Stand-in that Google documents for tool calls the API did not generate itself.
NO_SIGNATURE = "skip_thought_signature_validator"
_NO_ID = "noid-"
_SECONDS = re.compile(r"^(\d+(?:\.\d+)?)s$")


class GeminiError(LLMError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


def to_gemini_contents(transcript: list[dict]) -> list[dict]:
    """Convert the neutral transcript to generateContent's `contents`.

    A model turn is replayed from its raw form when there is one. Tool results that answer one
    model turn are merged into a single user turn: sending them one by one is refused.
    """
    contents: list[dict] = []
    in_results = False
    for item in transcript:
        role = item["role"]
        if role == "user":
            contents.append({"role": "user", "parts": [{"text": item["text"]}]})
            in_results = False
        elif role == "assistant":
            raw = item.get("raw")
            if isinstance(raw, dict) and raw.get("parts"):
                parts = raw["parts"]
            else:
                # A turn that did not come from this API (another provider, a test). It has no
                # signature, so the first call carries the documented stand-in.
                parts = [{"text": item["text"]}] if item.get("text") else []
                for n, call in enumerate(item.get("tool_calls", [])):
                    function_call = {"name": call.name, "args": call.input}
                    if not call.id.startswith(_NO_ID):
                        function_call["id"] = call.id
                    part: dict = {"functionCall": function_call}
                    if n == 0:
                        part["thoughtSignature"] = NO_SIGNATURE
                    parts.append(part)
            contents.append({"role": "model", "parts": parts})
            in_results = False
        elif role == "tool":
            response = {"name": item["name"],
                        "response": {"error" if item.get("is_error") else "result": item["content"]}}
            if not str(item["tool_call_id"]).startswith(_NO_ID):
                response["id"] = item["tool_call_id"]
            if in_results:
                contents[-1]["parts"].append({"functionResponse": response})
            else:
                contents.append({"role": "user", "parts": [{"functionResponse": response}]})
            in_results = True
        else:
            raise ValueError(f"unknown transcript role: {role}")
    return contents


def _error_summary(resp: httpx.Response) -> str:
    try:
        err = resp.json().get("error") or {}
    except ValueError:
        err = {}
    status = err.get("status") or "error"
    message = " ".join(str(err.get("message") or "").split())[:300]
    return f"HTTP {resp.status_code} {status}" + (f": {message}" if message else "")


def _rate_limit_wait(resp: httpx.Response) -> float | None:
    """Seconds to wait before one retry of a 429, or None when waiting cannot help.

    A per-minute limit clears by itself. A per-day quota does not, so that case fails at once and
    the intake goes to a person.
    """
    if "perday" in resp.text.lower().replace("_", "").replace(" ", ""):
        return None
    try:
        details = (resp.json().get("error") or {}).get("details") or []
    except ValueError:
        details = []
    for detail in details:
        if isinstance(detail, dict) and str(detail.get("@type", "")).endswith("RetryInfo"):
            match = _SECONDS.match(str(detail.get("retryDelay", "")))
            if match:
                return float(match.group(1))
    header = resp.headers.get("retry-after", "")
    if header.isdigit():
        return float(header)
    return DEFAULT_RATE_LIMIT_WAIT


def _candidate(data: dict) -> dict:
    candidates = data.get("candidates") or []
    if not candidates:
        reason = (data.get("promptFeedback") or {}).get("blockReason", "no reason given")
        raise GeminiError(f"no reply: the provider blocked the prompt ({reason})")
    return candidates[0]


def _visible_text(parts: list[dict]) -> str:
    # Thought summaries, when a deployment turns them on, arrive as parts marked "thought".
    return "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought"))


class GeminiLLM:
    provider = "gemini"

    def __init__(self, model: str, api_key: str | None = None, *, thinking_level: str | None = None,
                 timeout: float = 60.0, client: httpx.Client | None = None,
                 sleep: Callable[[float], None] = time.sleep, max_rate_limit_wait: float = 20.0):
        # A key pasted into a host's form often ends with a space or a line break.
        key = (api_key or os.environ.get("GEMINI_API_KEY") or "").strip()
        if not key:
            raise ValueError("LLM_PROVIDER=gemini needs GEMINI_API_KEY")
        if thinking_level and thinking_level.lower() not in THINKING_LEVELS:
            raise ValueError(f"GEMINI_THINKING_LEVEL must be one of {', '.join(THINKING_LEVELS)}")
        self.model = model
        self._key = key
        self._thinking_level = thinking_level.lower() if thinking_level else None
        self._client = client or httpx.Client(timeout=timeout)
        self._sleep = sleep
        self._max_rate_limit_wait = max_rate_limit_wait
        self._json_mode = True

    # ---- transport ----
    def _generate(self, body: dict) -> dict:
        url = f"{BASE_URL}/models/{self.model}:generateContent"
        waited = False
        while True:
            try:
                # The key travels in a header, never in the URL, so it cannot end up in a log line.
                resp = self._client.post(url, json=body, headers={"x-goog-api-key": self._key})
            except httpx.HTTPError as exc:
                raise GeminiError(f"transport error: {type(exc).__name__}") from exc
            if resp.status_code == 429 and not waited:
                wait = _rate_limit_wait(resp)
                if wait is not None and wait <= self._max_rate_limit_wait:
                    self._sleep(wait)
                    waited = True
                    continue
            if resp.status_code >= 400:
                # The provider's message ends up in the step trace, which people read. It is not
                # known to repeat the key; the replace makes sure it cannot.
                raise GeminiError(_error_summary(resp).replace(self._key, "[key removed]"), status=resp.status_code)
            try:
                return resp.json()
            except ValueError as exc:
                raise GeminiError("the provider returned a body that is not JSON") from exc

    def _generation_config(self, json_mode: bool) -> dict:
        config: dict = {"maxOutputTokens": MAX_OUTPUT_TOKENS}
        if json_mode:
            config["responseMimeType"] = "application/json"
        if self._thinking_level:
            config["thinkingConfig"] = {"thinkingLevel": self._thinking_level.upper()}
        return config

    # ---- the provider interface ----
    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        # max_tokens is not passed on: see MAX_OUTPUT_TOKENS.
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}]}
        try:
            data = self._generate({**body, "generationConfig": self._generation_config(self._json_mode)})
        except GeminiError as exc:
            if exc.status != 400 or not self._json_mode:
                raise
            # The request was refused as malformed, and JSON mode is its one optional field. Try
            # once without it: the prompts already ask for JSON and the parser accepts a wrapped
            # reply. If that works, stay without it for the rest of this process.
            data = self._generate({**body, "generationConfig": self._generation_config(False)})
            self._json_mode = False
        candidate = _candidate(data)
        text = _visible_text((candidate.get("content") or {}).get("parts") or [])
        if not text.strip():
            raise GeminiError(f"empty reply (finishReason={candidate.get('finishReason', 'unknown')})")
        return text

    def agent_turn(self, *, task: str, system: str, transcript: list[dict], tools: list[dict],
                   max_tokens: int = 1024) -> AgentTurn:
        declarations = [{"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}
                        for t in tools]
        data = self._generate({
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": to_gemini_contents(transcript),
            "tools": [{"functionDeclarations": declarations}],
            "generationConfig": self._generation_config(json_mode=False),
        })
        candidate = _candidate(data)
        parts = [p for p in ((candidate.get("content") or {}).get("parts") or []) if isinstance(p, dict)]
        calls = []
        for n, part in enumerate(parts):
            function_call = part.get("functionCall")
            if isinstance(function_call, dict):
                calls.append(ToolCall(id=str(function_call.get("id") or f"{_NO_ID}{len(transcript)}-{n}"),
                                      name=str(function_call.get("name", "")),
                                      input=dict(function_call.get("args") or {})))
        text = _visible_text(parts)
        if not calls and not text.strip():
            # Neither a tool call nor an answer, for instance a reply cut off by the token limit or
            # a tool call the provider could not form. The reason goes into the step trace.
            raise GeminiError(f"empty reply (finishReason={candidate.get('finishReason', 'unknown')})")
        return AgentTurn(text=text, tool_calls=calls, raw={"role": "model", "parts": parts})
