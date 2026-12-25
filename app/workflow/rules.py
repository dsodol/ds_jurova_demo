"""Deterministic steps. Anything a firm must be able to rely on lives here, not in a prompt.

The LLM proposes; these rules decide. A model reply can raise urgency or
lower confidence, but it cannot clear a conflict, skip a limitation flag or
mark an intake qualified on its own.
"""
from __future__ import annotations

import re
from datetime import date
from difflib import SequenceMatcher

from ..schemas import Classification, ConflictHit, Extraction, Limitation, PracticeArea

_SUFFIXES = {"inc", "ltd", "corp", "llp", "llc", "co", "limited", "incorporated", "corporation", "company"}
CONFLICT_THRESHOLD = 0.88

# Screening heuristic only. Ontario's Limitations Act, 2002 sets a basic two-year
# period for most civil claims, running from discovery of the claim. Discoverability,
# notice periods and exceptions mean a lawyer must confirm the real date.
_TWO_YEAR_AREAS = {PracticeArea.personal_injury, PracticeArea.employment, PracticeArea.business}
LIMITATION_WARNING_DAYS = 90


def normalize_name(name: str) -> str:
    tokens = re.sub(r"[^a-z0-9 ]", " ", name.lower()).split()
    return " ".join(t for t in tokens if t not in _SUFFIXES)


def _score(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b or set(a.split()) == set(b.split()):
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


similarity = _score


def find_conflicts(extraction: Extraction, parties: list,
                   registered_names: list[str] | None = None) -> list[ConflictHit]:
    """Compare names in the intake with the firm's conflict list.

    Two directions matter: the other side is already a client of the firm, or
    the prospective client is someone the firm has acted against.
    `registered_names` are legal names a public registry returned for the
    opposing parties, so a client known under its registered name is still caught.
    """
    other_side = list(dict.fromkeys([*extraction.opposing_parties, *(registered_names or [])]))
    checks = [("opposing_party_is_client", name, "client") for name in other_side]
    if extraction.client_name:
        checks.append(("prospect_is_adverse_party", extraction.client_name, "adverse"))
    hits: list[ConflictHit] = []
    for kind, query, wanted_role in checks:
        norm = normalize_name(query)
        for party in parties:
            if party["role"] != wanted_role:
                continue
            score = _score(norm, party["name_norm"])
            if score >= CONFLICT_THRESHOLD:
                hits.append(ConflictHit(kind=kind, query=query, matched_name=party["name"],
                                        matter_ref=party["matter_ref"], score=round(score, 3)))
    return hits


def normalize_jurisdiction(value: str | None, default: str) -> str:
    if not value:
        return default
    v = value.strip().lower()
    return "ON" if v in {"on", "ontario", "ont", "ont."} else value.strip()


def add_years(d: date, years: int) -> date:
    try:
        return d.replace(year=d.year + years)
    except ValueError:  # 29 February
        return d.replace(year=d.year + years, day=28)


def limitation_flag(area: PracticeArea, incident_date: date | None, jurisdiction: str,
                    today: date) -> Limitation | None:
    if incident_date is None or jurisdiction != "ON" or area not in _TWO_YEAR_AREAS:
        return None
    if incident_date > today:
        return None
    deadline = add_years(incident_date, 2)
    return Limitation(
        deadline=deadline,
        days_remaining=(deadline - today).days,
        basis="Screening estimate: 2 years from the stated incident date (Ontario basic limitation "
              "period). Not legal advice; a lawyer must confirm.",
    )


def decide(accepted_areas: list[str], classification: Classification, conflicts: list[ConflictHit],
           extraction: Extraction, low_confidence: float) -> tuple[str, list[str]]:
    """First matching rule wins, most restrictive first."""
    if conflicts:
        return "needs_conflict_review", [f"possible conflict: {h.query} ~ {h.matched_name}" for h in conflicts]
    if classification.practice_area == PracticeArea.other or classification.confidence < low_confidence:
        return "needs_human_review", [f"low classification confidence ({classification.confidence:.2f})"]
    if classification.practice_area.value not in accepted_areas:
        return "refer_out", [f"firm does not take {classification.practice_area.value} matters"]
    if not extraction.email and not extraction.phone:
        return "needs_human_review", ["no contact details captured"]
    return "qualified", ["accepted practice area, no conflict found, contact details present"]
