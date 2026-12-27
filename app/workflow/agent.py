"""The investigator: a bounded tool-using agent that works out who is really on the other side.

The fixed pipeline cannot guess that the intake's "Borealis Freight" is the
firm's client "Borealis Freight Systems Inc.". The model can: it chooses which
names to look up in the public company registry and which spellings to try
against the firm's conflict list, then proposes extra names to check.

What keeps this safe to run unattended:
  * Bounded: at most MAX_TURNS model turns and MAX_TOOL_CALLS tool calls.
  * It can only add names to the conflict check, never remove one or clear a hit.
  * A proposed name is kept only if it appears in the intake or in a tool result,
    so an invented name cannot cause a false alarm.
  * The registry tool refuses names that do not look like organisations, so a
    person's name cannot be sent to a third party even if the model asks.
  * Any failure degrades to the deterministic lookup; the intake never fails here.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Callable

from pydantic import Field, ValidationError

from ..llm.base import LLMClient, LLMError
from ..llm.prompts import SYSTEM, build_user
from ..schemas import EntityLookup, Extraction, StepOutput
from ..security import redact
from . import rules
from .enrichment import Enrichment, looks_like_organisation

MAX_TURNS = 4
MAX_TOOL_CALLS = 6
SEARCH_FLOOR = 0.6

REGISTRY_TOOL = {
    "name": "lookup_company_registry",
    "description": "Look up an organisation in the public GLEIF register of legal entities. Returns its "
                   "registered legal name, jurisdiction and status. Organisations only: never pass a person's name.",
    "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
}
CONFLICT_TOOL = {
    "name": "search_conflict_list",
    "description": "Search the firm's list of existing clients and adverse parties for names similar to the one "
                   "given. Use it to try fuller legal names, abbreviations and alternate spellings.",
    "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
}


class InvestigationOutput(StepOutput):
    additional_names: list[str] = Field(default_factory=list, max_length=5)
    notes: str = Field(default="", max_length=400)


@dataclass
class Investigation:
    status: str  # "completed" | "stopped_at_limit" | "failed"
    turns: int = 0
    tool_calls: int = 0
    additional_names: list[str] = field(default_factory=list)
    notes: str = ""
    lookups: list[EntityLookup] = field(default_factory=list)


class Investigator:
    def __init__(self, llm: LLMClient, parties: list, enrichment: Enrichment | None,
                 trace: Callable[..., None]):
        self.llm = llm
        self.parties = parties
        self.enrichment = enrichment
        self.trace = trace  # trace(step, attempt, status, input, output, error, started)
        self.lookups: list[EntityLookup] = []
        self.seen_text: list[str] = []  # everything a proposed name may legitimately come from

    # ---- tools ----
    def _tools(self) -> list[dict]:
        tools = [CONFLICT_TOOL]
        if self.enrichment and self.enrichment.registry:
            tools.insert(0, REGISTRY_TOOL)
        return tools

    def _call_tool(self, name: str, args: dict) -> tuple[str, bool]:
        """Returns (content, is_error). Errors go back to the model, which can adapt."""
        query = str(args.get("name", "")).strip()
        if not query or len(query) > 200:
            return "name is required (at most 200 characters)", True
        if name == "lookup_company_registry" and self.enrichment and self.enrichment.registry:
            if not looks_like_organisation(query):
                return "refused: only organisation names may be sent to the public registry", True
            (lookup,) = self.enrichment.entity_lookups([query]) or [EntityLookup(query=query)]
            self.lookups.append(lookup)
            if lookup.error:
                return f"registry unavailable: {lookup.error}", True
            return json.dumps([{"legal_name": m.legal_name, "jurisdiction": m.jurisdiction, "status": m.status}
                               for m in lookup.matches]), False
        if name == "search_conflict_list":
            norm = rules.normalize_name(query)
            scored = [(rules.similarity(norm, p["name_norm"]), p) for p in self.parties]
            hits = sorted((s for s in scored if s[0] >= SEARCH_FLOOR), key=lambda s: -s[0])[:5]
            return json.dumps([{"name": p["name"], "role": p["role"], "similarity": round(score, 2)}
                               for score, p in hits]), False
        return f"unknown tool: {name}", True

    # ---- the loop ----
    def run(self, intake_text: str, extraction: Extraction) -> Investigation:
        context = {"client_name": extraction.client_name, "opposing_parties": extraction.opposing_parties}
        transcript: list[dict] = [{"role": "user", "text": build_user(intake_text, context)}]
        self.seen_text = [intake_text]
        result = Investigation(status="stopped_at_limit")
        for turn in range(1, MAX_TURNS + 1):
            started = time.perf_counter()
            try:
                reply = self.llm.agent_turn(task="investigate", system=SYSTEM["investigate"],
                                            transcript=transcript, tools=self._tools())
            except LLMError as exc:
                self.trace("investigate", turn, "error", None, None, f"llm_error: {exc}", started)
                result.status = "failed"
                break
            result.turns = turn
            if not reply.tool_calls:
                result.status, result.additional_names, result.notes = self._finish(reply.text)
                self.trace("investigate", turn, "ok" if result.status == "completed" else "error",
                           None, reply.text, None if result.status == "completed" else "invalid final answer",
                           started)
                break
            self.trace("investigate", turn, "ok", None,
                       json.dumps([{"tool": c.name, "input": c.input} for c in reply.tool_calls]), None, started)
            transcript.append({"role": "assistant", "text": reply.text, "tool_calls": reply.tool_calls,
                               "raw": reply.raw})
            for call in reply.tool_calls:
                started = time.perf_counter()
                if result.tool_calls >= MAX_TOOL_CALLS:
                    content, is_error = "tool budget exhausted; give your final answer now", True
                else:
                    result.tool_calls += 1
                    content, is_error = self._call_tool(call.name, call.input)
                if not is_error:
                    self.seen_text.append(content)
                self.trace(f"tool:{call.name}", turn, "error" if is_error else "ok",
                           json.dumps(call.input), content, content if is_error else None, started)
                transcript.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                                   "content": content, "is_error": is_error})
        result.lookups = self.lookups
        return result

    def _finish(self, text: str) -> tuple[str, list[str], str]:
        from .runner import parse_json_object  # local import: runner imports this module

        try:
            out = InvestigationOutput.model_validate(parse_json_object(text))
        except (ValidationError, ValueError):
            return "failed", [], ""
        haystack = rules.normalize_name(" ".join(self.seen_text))
        grounded = [n for n in out.additional_names
                    if rules.normalize_name(n) and rules.normalize_name(n) in haystack]
        return "completed", grounded, redact(out.notes) or ""
