"""Run the labelled cases through the whole pipeline and score each field.

Run: python -m evals.run_evals                      (mock LLM: checks plumbing and guards)
     python -m evals.run_evals --provider anthropic (real model: checks answer quality)
     python -m evals.run_evals --provider gemini --delay 20  (a free key has low per-minute limits)

Exits non-zero if overall accuracy is under --threshold, so CI can gate on it.
"""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from datetime import date
from pathlib import Path

from app import db
from app.config import Settings
from app.llm import build_llm
from app.workflow import WorkflowRunner
from app.workflow.rules import LIMITATION_WARNING_DAYS, normalize_name

CASES = Path(__file__).with_name("cases.jsonl")
EVAL_TODAY = date(2026, 12, 25)  # fixed so limitation maths is reproducible
ACCEPTED = ["personal_injury", "employment", "family", "real_estate", "wills_estates", "business"]
PARTIES = [("Northwind Logistics Inc.", "client", "M-2031"), ("Derek Olsen", "adverse", "M-1877")]


def observed(result) -> dict:
    return {
        "practice_area": result.classification.practice_area.value,
        "urgency": result.triage.urgency.value,
        "disposition": result.disposition,
        "client_name": result.extraction.client_name,
        "limitation_flag": bool(result.limitation and result.limitation.days_remaining <= LIMITATION_WARNING_DAYS),
    }


def run(provider: str, model: str | None = None, delay: float = 0.0) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        settings = Settings(env="test", database_path=f"{tmp}/eval.db", llm_provider=provider,
                            **({f"{provider}_model": model} if model and provider != "mock" else {}))
        db.init_db(settings.database_path)
        conn = db.connect(settings.database_path)
        repo = db.Repo(conn, db.create_tenant(conn, "Eval firm", ACCEPTED))
        for name, role, ref in PARTIES:
            repo.add_party(name, normalize_name(name), role, ref)
        runner = WorkflowRunner(build_llm(settings), repo, settings, today=lambda: EVAL_TODAY)
        checks = passed = 0
        failures = []
        errors = []  # runs the automation could not finish, with the last error from the step trace
        for n, line in enumerate(CASES.read_text().splitlines()):
            case = json.loads(line)
            if n and delay:
                time.sleep(delay)  # stay under a provider's per-minute limit
            intake_id = repo.create_intake(case["text"], {})
            result = runner.run(intake_id)
            got = observed(result) if result else {}
            if result is None:
                steps = repo.runs_with_traces(intake_id)[-1]["steps"]
                errors.append({"case": case["id"], "error": next(
                    (f"{s['step']}: {s['error']}" for s in reversed(steps) if s["error"]), "unknown")})
            for field, want in case["expect"].items():
                checks += 1
                if got.get(field) == want:
                    passed += 1
                else:
                    failures.append({"case": case["id"], "field": field, "want": want, "got": got.get(field)})
        conn.close()
    return {"provider": provider, "model": runner.llm.model, "checks": checks, "passed": passed,
            "accuracy": round(passed / checks, 3), "failures": failures, "errors": errors}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default="mock", choices=["mock", "anthropic", "gemini"])
    parser.add_argument("--model", default=None)
    parser.add_argument("--delay", type=float, default=0.0, help="seconds to wait between cases")
    parser.add_argument("--threshold", type=float, default=0.9)
    args = parser.parse_args()
    report = run(args.provider, args.model, args.delay)
    print(json.dumps(report, indent=2))
    sys.exit(0 if report["accuracy"] >= args.threshold else 1)


if __name__ == "__main__":
    main()
