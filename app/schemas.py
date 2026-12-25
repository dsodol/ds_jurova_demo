"""Typed contracts: API bodies and the structured output of every workflow step."""
from __future__ import annotations

from datetime import date
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class PracticeArea(str, Enum):
    personal_injury = "personal_injury"
    employment = "employment"
    family = "family"
    immigration = "immigration"
    real_estate = "real_estate"
    criminal = "criminal"
    wills_estates = "wills_estates"
    business = "business"
    other = "other"


class Urgency(str, Enum):
    low = "low"
    medium = "medium"
    high = "high"


URGENCY_RANK = {Urgency.low: 0, Urgency.medium: 1, Urgency.high: 2}


class StepOutput(BaseModel):
    # Unknown keys from the model are a contract violation, not something to ignore silently.
    model_config = ConfigDict(extra="forbid")


class Extraction(StepOutput):
    client_name: str | None = Field(default=None, max_length=200)
    email: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    opposing_parties: list[str] = Field(default_factory=list, max_length=10)
    incident_date: date | None = None
    jurisdiction: str | None = Field(default=None, max_length=100)
    key_facts: list[str] = Field(default_factory=list, max_length=12)


class Classification(StepOutput):
    practice_area: PracticeArea
    confidence: float = Field(ge=0, le=1)
    rationale: str = Field(max_length=600)


class Triage(StepOutput):
    urgency: Urgency
    reasons: list[str] = Field(default_factory=list, max_length=8)


class Draft(StepOutput):
    summary: str = Field(min_length=1, max_length=1500)
    follow_up_questions: list[str] = Field(default_factory=list, max_length=6)


class ConflictHit(BaseModel):
    kind: Literal["opposing_party_is_client", "prospect_is_adverse_party"]
    query: str
    matched_name: str
    matter_ref: str | None
    score: float


class EntityMatch(BaseModel):
    lei: str
    legal_name: str
    jurisdiction: str | None = None
    status: str | None = None
    city: str | None = None
    country: str | None = None
    registration_status: str | None = None
    url: str


class EntityLookup(BaseModel):
    """Result of looking one organisation name up in a public registry."""
    query: str
    source: str = "GLEIF"
    matches: list[EntityMatch] = Field(default_factory=list)
    error: str | None = None


class BusinessDayCheck(BaseModel):
    date: date
    is_business_day: bool
    reason: str | None  # "Saturday", "Sunday" or the holiday's name
    next_business_day: date
    subdivision: str
    source: str


class Limitation(BaseModel):
    deadline: date
    days_remaining: int
    basis: str
    business_day: BusinessDayCheck | None = None
    calendar_error: str | None = None


class InvestigationSummary(BaseModel):
    """What the investigator agent did. `status` is completed, stopped_at_limit or failed."""
    status: str
    turns: int
    tool_calls: int
    additional_names: list[str] = Field(default_factory=list)
    notes: str = ""


class IntakeResult(BaseModel):
    extraction: Extraction
    classification: Classification
    investigation: InvestigationSummary | None = None
    entity_lookups: list[EntityLookup] = Field(default_factory=list)
    conflicts: list[ConflictHit]
    triage: Triage
    limitation: Limitation | None
    draft: Draft
    disposition: Literal["qualified", "needs_human_review", "needs_conflict_review", "refer_out"]
    disposition_reasons: list[str]


# ---- API bodies ----

class IntakeCreate(BaseModel):
    text: str = Field(min_length=20, max_length=10_000)
    contact_name: str | None = Field(default=None, max_length=200)
    contact_email: str | None = Field(default=None, max_length=200)
    contact_phone: str | None = Field(default=None, max_length=50)


class Decision(BaseModel):
    decision: Literal["approve", "reject"]
    note: str = Field(default="", max_length=2000)


class FeedbackIn(BaseModel):
    """A lawyer's verdict on an analysis. `field` and `expected` say what should have come out."""
    verdict: Literal["correct", "incorrect"]
    field: Literal["practice_area", "urgency", "disposition", "client_name", "other"] | None = None
    expected: str | None = Field(default=None, max_length=200)
    note: str = Field(default="", max_length=1000)


class PartyIn(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    role: Literal["client", "adverse"]
    matter_ref: str | None = Field(default=None, max_length=100)
