"""Deterministic stand-in for the LLM.

Used for local development, CI and staging without an API key. It is a
keyword-and-regex heuristic, not a model: it exists to exercise the pipeline
(contracts, retries, guards, integrations), not to measure answer quality.

`faults` injects provider misbehaviour per task, consumed one per call:
  "malformed"    -> truncated JSON with chatter
  "fenced"       -> valid JSON wrapped in prose and a code fence
  "invalid_enum" -> schema-violating value
  "timeout"      -> raises LLMError
"""
from __future__ import annotations

import json
import re
from datetime import datetime

from .base import AgentTurn, LLMError, ToolCall

AREA_KEYWORDS: dict[str, list[str]] = {
    "personal_injury": [r"accident", r"injur", r"hit by", r"slip", r"fell\b", r"whiplash", r"collision",
                        r"rear-ended", r"crash", r"hurt\b", r"other driver"],
    "employment": [r"fired", r"terminated", r"dismiss", r"severance", r"employer", r"laid off", r"overtime",
                   r"harass", r"employment", r"job offer", r"boss\b", r"wages", r"paid me", r"employee", r"workplace",
                   r"wrongful"],
    "family": [r"divorce", r"custody", r"separation", r"child support", r"spousal", r"ex-husband", r"ex-wife",
               r"marriage", r"common-law"],
    "immigration": [r"visa", r"permanent residence", r"refugee", r"work permit", r"deport", r"immigration",
                    r"sponsorship"],
    "real_estate": [r"landlord", r"tenant", r"lease", r"evict", r"closing date", r"mortgage", r"real estate",
                    r"\brent\b", r"condo", r"buying a house", r"selling (?:my|our) house"],
    "criminal": [r"arrested", r"charged", r"criminal", r"bail", r"impaired", r"police", r"charges"],
    "wills_estates": [r"my will\b", r"a will\b", r"(?<!real )estate", r"executor", r"probate", r"inheritance",
                      r"power of attorney"],
    "business": [r"incorporat", r"shareholder", r"breach of contract", r"partnership", r"invoice"],
}
HIGH = [r"court date", r"hearing", r"arrested", r"in custody", r"evict", r"deport", r"removal order",
        r"tomorrow", r"this week", r"urgent", r"deadline", r"served"]
MEDIUM = [r"next month", r"soon\b", r"expires"]
QUESTIONS = {
    "personal_injury": ["Did you receive medical treatment, and where?", "Was a police or incident report filed?",
                        "Have you spoken to any insurer?"],
    "employment": ["What was your start date and role?", "Do you have a written employment contract?",
                   "Were you given a termination letter or offer?"],
    "family": ["Is there an existing court order or separation agreement?", "Are there children, and their ages?"],
    "real_estate": ["Do you have a written lease or agreement?", "What notices have you received, and when?"],
    "wills_estates": ["Is there a will, and who is named executor?", "What are the main assets of the estate?"],
    "business": ["Is there a written contract?", "What amount is in dispute?"],
}
_NAME = re.compile(r"(?:[Mm]y name is|I am|I'm|I’m|[Tt]his is)\s+([A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+){1,2})")
_OPPOSING = re.compile(
    r"(?:against|suing|sue|dispute with|fired by|terminated by|employer(?: is|,)?|landlord(?: is|,)?|"
    r"driver named|ex-husband,?|ex-wife,?|company called|contractor,?|supplier,?|offer from|contract with)\s+"
    r"([A-Z][\w&'’-]*\.?(?:\s+(?:[A-Z][\w&'’-]*\.?|&|of|and)){0,4})"
)
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE = re.compile(r"(?<!\d)(?:\+?1[ .-]?)?\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}(?!\d)")
_ISO_DATE = re.compile(r"\b\d{4}-\d{2}-\d{2}\b")
_LONG_DATE = re.compile(
    r"\b(January|February|March|April|May|June|July|August|September|October|November|December)"
    r"\s+(\d{1,2}),?\s+(\d{4})\b"
)
_PROVINCES = ["Ontario", "British Columbia", "Alberta", "Quebec", "Manitoba", "Saskatchewan", "Nova Scotia"]
_NOT_NAMES = {"I", "He", "She", "They", "The", "My", "We", "It"}


def _between(tag: str, text: str) -> str | None:
    m = re.search(rf"<{tag}>(.*?)</{tag}>", text, re.S)
    return m.group(1).strip() if m else None


def _hits(patterns: list[str], text: str) -> int:
    return sum(1 for p in patterns if re.search(r"\b" + p, text, re.I))


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]


class MockLLM:
    provider = "mock"
    model = "mock-heuristic-v1"

    def __init__(self, faults: dict[str, list[str]] | None = None):
        self.faults = {k: list(v) for k, v in (faults or {}).items()}
        self.calls: list[str] = []

    def complete(self, *, task: str, system: str, user: str, max_tokens: int = 1024) -> str:
        self.calls.append(task)
        fault = self.faults[task].pop(0) if self.faults.get(task) else None
        if fault == "timeout":
            raise LLMError("simulated provider timeout")
        if fault == "malformed":
            return 'Sure! Here is the JSON you asked for: {"client_name": "Jane'
        if fault == "invalid_enum":
            return json.dumps({"practice_area": "space_law", "confidence": 0.9, "rationale": "x",
                               "urgency": "extreme", "reasons": []})
        text = _between("intake", user) or user
        ctx = json.loads(_between("context", user) or "{}")
        body = json.dumps(getattr(self, f"_{task}")(text, ctx))
        if fault == "fenced":
            return f"Here you go:\n```json\n{body}\n```\nLet me know if you need anything else."
        return body

    def agent_turn(self, *, task: str, system: str, transcript: list[dict], tools: list[dict],
                   max_tokens: int = 1024) -> AgentTurn:
        """Scripted investigator: look up each organisation, search the conflict list, then answer.

        Extra faults: "loop" (never stops calling tools), "person_lookup" (tries to send a
        person's name to the registry), "invented_name" (proposes a name it never saw).
        """
        from ..workflow.enrichment import looks_like_organisation

        self.calls.append(task)
        fault = self.faults[task].pop(0) if self.faults.get(task) else None
        if fault == "timeout":
            raise LLMError("simulated provider timeout")
        if fault == "malformed":
            return AgentTurn(text="I think we are done here")
        ctx = json.loads(_between("context", transcript[0]["text"]) or "{}")
        offered = {t["name"] for t in tools}
        asked = {(c.name, c.input.get("name")) for item in transcript if item["role"] == "assistant"
                 for c in item.get("tool_calls", [])}
        n = len(asked)
        if fault == "loop":
            self.faults.setdefault(task, []).insert(0, "loop")
            return AgentTurn(tool_calls=[ToolCall(f"call_{n + i}", "search_conflict_list", {"name": f"guess {n + i}"})
                                         for i in range(3)])
        if fault == "person_lookup":
            return AgentTurn(tool_calls=[ToolCall(f"call_{n}", "lookup_company_registry",
                                                  {"name": ctx.get("client_name") or "Jane Doe"})])
        parties = ctx.get("opposing_parties") or []
        wanted = [("lookup_company_registry", p) for p in parties
                  if "lookup_company_registry" in offered and looks_like_organisation(p)]
        wanted += [("search_conflict_list", p) for p in parties]
        todo = [w for w in wanted if w not in asked]
        if todo:
            return AgentTurn(text="Checking the named parties.",
                             tool_calls=[ToolCall(f"call_{n + i}", name, {"name": party})
                                         for i, (name, party) in enumerate(todo)])
        registered = []
        for item in transcript:
            if item["role"] == "tool" and item["name"] == "lookup_company_registry" and not item["is_error"]:
                registered += [m["legal_name"] for m in json.loads(item["content"])]
        names = ["Completely Invented Holdings Ltd"] if fault == "invented_name" else registered
        notes = (f"Checked {len(parties)} named part{'y' if len(parties) == 1 else 'ies'} against the conflict "
                 f"list" + (f" and found {len(registered)} registered legal name(s)." if registered else "."))
        return AgentTurn(text=json.dumps({"additional_names": names[:5], "notes": notes}))

    def _extract(self, text: str, ctx: dict) -> dict:
        name = _NAME.search(text)
        email = _EMAIL.search(text)
        phone = _PHONE.search(text)
        opposing = []
        for m in _OPPOSING.finditer(text):
            party = re.sub(r"(\s+(and|of|&))+$", "", m.group(1)).strip(" .,")
            if party and party not in _NOT_NAMES and party not in opposing:
                opposing.append(party)
        incident = None
        if m := _ISO_DATE.search(text):
            incident = m.group(0)
        elif m := _LONG_DATE.search(text):
            incident = datetime.strptime(" ".join(m.groups()), "%B %d %Y").date().isoformat()
        return {
            "client_name": name.group(1) if name else None,
            "email": email.group(0) if email else None,
            "phone": phone.group(0).strip() if phone else None,
            "opposing_parties": opposing,
            "incident_date": incident,
            "jurisdiction": next((p for p in _PROVINCES if p.lower() in text.lower()), None),
            "key_facts": _sentences(text)[:4],
        }

    def _classify(self, text: str, ctx: dict) -> dict:
        scores = {area: _hits(words, text) for area, words in AREA_KEYWORDS.items()}
        area, hits = max(scores.items(), key=lambda kv: kv[1])
        if hits == 0:
            return {"practice_area": "other", "confidence": 0.3, "rationale": "No recognisable matter type."}
        return {"practice_area": area, "confidence": round(min(0.95, 0.55 + 0.15 * hits), 2),
                "rationale": f"{hits} indicator(s) of a {area.replace('_', ' ')} matter."}

    def _triage(self, text: str, ctx: dict) -> dict:
        high = [p for p in HIGH if re.search(r"\b" + p, text, re.I)]
        medium = [p for p in MEDIUM if re.search(r"\b" + p, text, re.I)]
        if high:
            return {"urgency": "high", "reasons": [f"mentions '{p}'" for p in high[:4]]}
        if medium:
            return {"urgency": "medium", "reasons": ["mentions a dated event in the coming weeks"]}
        return {"urgency": "low", "reasons": ["no time-critical event mentioned"]}

    def _draft(self, text: str, ctx: dict) -> dict:
        area = (ctx.get("classification") or {}).get("practice_area", "other")
        who = (ctx.get("extraction") or {}).get("client_name") or "The prospective client"
        gist = " ".join(_sentences(text)[:3])[:700]
        return {
            "summary": f"{who} reports a possible {area.replace('_', ' ')} matter. Stated facts: {gist}",
            "follow_up_questions": QUESTIONS.get(area, ["What outcome are you hoping for?",
                                                        "What documents do you have?"]),
        }
