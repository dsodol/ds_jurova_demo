"""The intake workflow: extract -> classify -> investigate -> conflict check -> triage -> draft -> decide.

"investigate" is a bounded tool-using agent (see agent.py); every other LLM step is a single
schema-checked call.
Two optional enrichment steps call public APIs: a registry lookup for
organisations on the other side (before the conflict check) and a
business-day check on the limitation estimate (after triage).

Every attempt of every step is written to step_traces as it happens, so a
failed run can be reconstructed afterwards. A run that cannot finish never
drops the lead: the intake is routed to a human with the failure recorded.
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import date
from typing import Callable, TypeVar

from pydantic import BaseModel, ValidationError

from ..config import Settings
from ..db import Repo
from ..llm.base import LLMClient, LLMError
from ..llm.prompts import PROMPT_VERSION, SYSTEM, build_user
from ..schemas import (Classification, Draft, Extraction, IntakeResult, InvestigationSummary, Triage,
                       Urgency)
from ..security import redact
from . import rules
from .agent import Investigator
from .enrichment import Enrichment

log = logging.getLogger("intakeflow.workflow")
T = TypeVar("T", bound=BaseModel)


class StepFailed(Exception):
    def __init__(self, step: str, reason: str):
        super().__init__(f"{step}: {reason}")
        self.step = step
        self.reason = reason


def parse_json_object(raw: str) -> dict:
    """Accept a bare JSON object, or one wrapped in prose or a code fence."""
    text = raw.strip()
    fenced = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if fenced:
        text = fenced.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object found in model output")
    obj = json.loads(text[start:end + 1])
    if not isinstance(obj, dict):
        raise ValueError("model output is not a JSON object")
    return obj


class WorkflowRunner:
    def __init__(self, llm: LLMClient, repo: Repo, settings: Settings,
                 today: Callable[[], date] = date.today, sleep: Callable[[float], None] = time.sleep,
                 enrichment: Enrichment | None = None):
        self.enrichment = enrichment
        self.llm = llm
        self.repo = repo
        self.settings = settings
        self.today = today
        self.sleep = sleep

    # ---- one LLM step with validation, repair and tracing ----
    def _llm_step(self, run_id: str, step: str, user: str, model_cls: type[T]) -> T:
        prompt = user
        reason = "unknown"
        for attempt in range(1, self.settings.max_step_attempts + 1):
            started = time.perf_counter()
            raw: str | None = None
            try:
                raw = self.llm.complete(task=step, system=SYSTEM[step], user=prompt)
                parsed = model_cls.model_validate(parse_json_object(raw))
            except LLMError as exc:
                reason = f"llm_error: {exc}"
                backoff = 0.5 * 2 ** (attempt - 1)
            except (ValidationError, ValueError) as exc:
                reason = f"invalid_output: {_short(exc)}"
                backoff = 0.0
                # Repair turn: show the model what was wrong instead of repeating the same request.
                prompt = (f"{user}\n\nYour previous reply was rejected ({_short(exc)}). "
                          "Reply again with only a valid JSON object matching the required keys.")
            else:
                self._trace(run_id, step, attempt, "ok", prompt, raw, None, started)
                return parsed
            self._trace(run_id, step, attempt, "error", prompt, raw, reason, started)
            if backoff and attempt < self.settings.max_step_attempts:
                self.sleep(backoff)
        raise StepFailed(step, reason)

    def _trace(self, run_id, step, attempt, status, prompt, output, error, started) -> None:
        self.repo.add_trace(run_id, step, attempt, status, redact(prompt), redact(output), redact(error),
                            int((time.perf_counter() - started) * 1000))

    # ---- the pipeline ----
    def run(self, intake_id: str) -> IntakeResult | None:
        intake = self.repo.get_intake(intake_id)
        if intake is None:
            raise LookupError(intake_id)
        tenant = self.repo.tenant()
        text = intake["raw_text"]
        contact = json.loads(intake["contact_json"])
        run_id = self.repo.create_run(intake_id, self.llm.provider, self.llm.model, PROMPT_VERSION)
        try:
            extraction = self._llm_step(run_id, "extract", build_user(text), Extraction)
            # Values typed into the form by the client beat values inferred from free text.
            extraction = extraction.model_copy(update={
                "client_name": contact.get("name") or extraction.client_name,
                "email": contact.get("email") or extraction.email,
                "phone": contact.get("phone") or extraction.phone,
            })
            ctx: dict = {"extraction": extraction.model_dump(mode="json")}

            classification = self._llm_step(run_id, "classify", build_user(text, ctx), Classification)
            ctx["classification"] = classification.model_dump(mode="json")

            lookups = []
            extra_names: list[str] = []
            investigation = None
            parties = self.repo.list_parties()
            if self.settings.agent_enabled:
                found = Investigator(
                    self.llm, parties, self.enrichment,
                    trace=lambda step, attempt, status, prompt, output, error, started:
                        self._trace(run_id, step, attempt, status, prompt, output, error, started),
                ).run(text, extraction)
                investigation = InvestigationSummary(
                    status=found.status, turns=found.turns, tool_calls=found.tool_calls,
                    additional_names=found.additional_names, notes=found.notes)
                lookups, extra_names = found.lookups, found.additional_names
            if (self.enrichment and self.enrichment.registry
                    and (investigation is None or investigation.status == "failed")):
                # No agent, or the agent failed: fall back to the fixed lookup of each named organisation.
                started = time.perf_counter()
                lookups = self.enrichment.entity_lookups(extraction.opposing_parties)
                failed = [l.error for l in lookups if l.error]
                self._trace(run_id, "registry_lookup", 1, "error" if failed else "ok",
                            json.dumps([l.query for l in lookups]),
                            json.dumps({"lookups": len(lookups), "matches": sum(len(l.matches) for l in lookups)}),
                            "; ".join(failed) or None, started)

            started = time.perf_counter()
            registered = [m.legal_name for l in lookups for m in l.matches] + extra_names
            conflicts = rules.find_conflicts(extraction, parties, registered)
            self._trace(run_id, "conflict_check", 1, "ok", None,
                        json.dumps({"hits": len(conflicts)}), None, started)

            triage = self._llm_step(run_id, "triage", build_user(text, ctx), Triage)
            jurisdiction = rules.normalize_jurisdiction(extraction.jurisdiction, tenant["default_jurisdiction"])
            limitation = rules.limitation_flag(classification.practice_area, extraction.incident_date,
                                               jurisdiction, self.today())
            if limitation and self.enrichment and self.enrichment.calendar:
                # Informational only: urgency below always uses the earlier, unadjusted date.
                started = time.perf_counter()
                check, error = self.enrichment.business_day(limitation.deadline, jurisdiction)
                limitation = limitation.model_copy(update={"business_day": check, "calendar_error": error})
                self._trace(run_id, "deadline_calendar", 1, "error" if error else "ok",
                            str(limitation.deadline), check.model_dump_json() if check else None, error, started)
            if limitation and limitation.days_remaining <= rules.LIMITATION_WARNING_DAYS:
                # Guard: the model cannot talk urgency down when a deadline is near.
                note = (f"limitation estimate {limitation.deadline} "
                        f"({limitation.days_remaining} days remaining)")
                triage = Triage(urgency=Urgency.high, reasons=[note, *triage.reasons][:8])
            ctx["triage"] = triage.model_dump(mode="json")

            draft = self._llm_step(run_id, "draft", build_user(text, ctx), Draft)

            disposition, reasons = rules.decide(tenant["accepted_areas"], classification, conflicts,
                                                extraction, self.settings.low_confidence_threshold)
            result = IntakeResult(extraction=extraction, classification=classification,
                                  investigation=investigation, entity_lookups=lookups, conflicts=conflicts,
                                  triage=triage, limitation=limitation, draft=draft,
                                  disposition=disposition, disposition_reasons=reasons)
        except StepFailed as exc:
            log.warning("workflow failed run=%s step=%s reason=%s", run_id, exc.step, redact(exc.reason))
            self.repo.finish_run(run_id, "failed", redact(str(exc)))
            self.repo.update_intake(intake_id, only_if_undecided=True, status="needs_human_review",
                                    failure=f"automation failed at step '{exc.step}'; see trace {run_id}")
            return None
        self.repo.finish_run(run_id, "ok")
        self.repo.update_intake(intake_id, only_if_undecided=True, status=disposition,
                                result_json=result.model_dump_json(), failure=None)
        return result


def _short(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors()[:3])
    return str(exc)[:200]
