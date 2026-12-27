"""HTTP API. Run: uvicorn --factory app.main:create_app"""
from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import secrets
import sqlite3
import time
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles

from . import __version__, audit, db
from .config import Settings
from .integrations import CRMAdapter, build_crm
from .integrations.outbox import deliver_pending
from .llm import LLMClient, build_llm
from .rate_limit import RateLimiter
from .schemas import Decision, FeedbackIn, IntakeCreate, PartyIn
from .security import Principal, hash_key
from .workflow import WorkflowRunner
from .workflow.enrichment import Enrichment, build_enrichment
from .workflow.rules import normalize_name

log = logging.getLogger("intakeflow.http")
STATIC = Path(__file__).parent / "static"
FINAL = {"approved", "rejected"}
EVAL_FIELDS = {"practice_area", "urgency", "disposition", "client_name"}
# The console loads only its own script and styles and talks only to this origin.
CONSOLE_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; "
               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'")
_DEFAULT = object()
DEMO_FIRM = {
    "name": "Harbour & Finch LLP (demo firm, fictional)",
    "areas": ["personal_injury", "employment", "family", "real_estate", "wills_estates", "business"],
    "parties": [("Northwind Logistics Inc.", "client", "M-2031"), ("Derek Olsen", "adverse", "M-1877")],
}
DEMO_CRM_TOKEN = "demo-crm-token"
FAILED_PASSWORD_DELAY = 0.5  # seconds; slows guessing on a private deployment


def password_matches(authorization: str | None, expected: str) -> bool:
    """True if an HTTP Basic header carries the deployment's password. The user name is ignored."""
    if not authorization or not authorization.lower().startswith("basic "):
        return False
    try:
        decoded = base64.b64decode(authorization[6:].strip(), validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return False
    _user, sep, password = decoded.partition(":")
    return bool(sep) and secrets.compare_digest(password.encode(), expected.encode())


def bearer_matches(authorization: str | None, expected: str | None) -> bool:
    """True if the header is exactly "Bearer <expected>". Compared in constant time."""
    if not authorization or not expected:
        return False
    return secrets.compare_digest(authorization.encode(), f"Bearer {expected}".encode())


def ensure_demo_data(settings: Settings) -> None:
    """Idempotent: create the demo firm and its published key if the key does not exist yet."""
    conn = db.connect(settings.database_path)
    try:
        if db.lookup_api_key(conn, hash_key(settings.demo_key)) is None:
            tenant_id = db.create_tenant(conn, DEMO_FIRM["name"], DEMO_FIRM["areas"])
            repo = db.Repo(conn, tenant_id)
            for name, role, ref in DEMO_FIRM["parties"]:
                repo.add_party(name, normalize_name(name), role, ref)
            db.create_api_key(conn, tenant_id, "admin", label="public demo", key=settings.demo_key)
    finally:
        conn.close()


def _intake_view(row: sqlite3.Row, full: bool = True) -> dict:
    result = json.loads(row["result_json"]) if row["result_json"] else None
    view = {
        "id": row["id"], "status": row["status"], "created_at": row["created_at"],
        "updated_at": row["updated_at"], "failure": row["failure"], "decision_note": row["decision_note"],
    }
    if full:
        view.update(text=row["raw_text"], contact=json.loads(row["contact_json"]), result=result)
    elif result:
        view.update(client_name=result["extraction"]["client_name"],
                    practice_area=result["classification"]["practice_area"],
                    urgency=result["triage"]["urgency"])
    return view


def create_app(settings: Settings | None = None, llm: LLMClient | None = None,
               crm: CRMAdapter | None = None, today: Callable[[], date] = date.today,
               sleep: Callable[[float], None] = time.sleep, enrichment=_DEFAULT) -> FastAPI:
    settings = settings or Settings.from_env()
    logging.basicConfig(level=settings.log_level, format="%(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines print full outbound URLs
    db.init_db(settings.database_path)
    llm = llm or build_llm(settings)
    crm = crm if crm is not None else build_crm(settings)
    enrich: Enrichment | None = build_enrichment(settings) if enrichment is _DEFAULT else enrichment
    limiter = RateLimiter(max_requests=settings.rate_limit_per_minute, window_seconds=60)

    app = FastAPI(title="IntakeFlow", version=__version__,
                  docs_url=None if settings.env == "prod" else "/docs", redoc_url=None)
    own_crm_token: str | None = None  # set when this process runs the built-in mock CRM behind a password
    if settings.demo_mode:
        ensure_demo_data(settings)
        if crm is None:
            # The demo has no real practice-management system, so it runs the mock CRM inside this
            # process and talks to it over real HTTP through the same adapter production would use.
            from .integrations.clio import ClioLikeAdapter
            from .integrations.mock_crm import create_mock_crm

            # Behind a password the mock CRM gets a token of its own, made at start-up: the demo
            # token is in the public repository. This process presents that token when it calls
            # the mock CRM, and the password gate below lets those calls through on it.
            crm_token = secrets.token_urlsafe(24) if settings.ui_password else DEMO_CRM_TOKEN
            own_crm_token = crm_token if settings.ui_password else None
            app.mount("/mock-crm", create_mock_crm(fail_first=0, token=crm_token))
            crm = ClioLikeAdapter(base_url=f"http://127.0.0.1:{settings.port}/mock-crm", token=crm_token)
            crm.name = "built-in mock CRM (Clio-style API)"
    app.state.crm_adapter = crm

    def runner(repo: db.Repo) -> WorkflowRunner:
        return WorkflowRunner(llm, repo, settings, today=today, sleep=sleep, enrichment=enrich)

    if settings.ui_password:
        @app.middleware("http")
        async def password_gate(request: Request, call_next):
            # One shared password in front of everything: the console, its files, the API and the
            # API reference. One path stays open: the health check, which the host polls. The
            # built-in mock CRM is called by this process alone, which cannot send the password, so
            # under /mock-crm/ the token made at start-up is accepted in its place.
            # Registered before access_log, so that one wraps it: refusals are logged and carry
            # the same security headers as every other response.
            path = request.url.path
            if path == "/healthz":
                return await call_next(request)
            header = request.headers.get("authorization")
            if password_matches(header, settings.ui_password) or (
                    path.startswith("/mock-crm/") and bearer_matches(header, own_crm_token)):
                return await call_next(request)
            if header:
                await asyncio.sleep(FAILED_PASSWORD_DELAY)
            return PlainTextResponse("This workspace is private. A password is required.", status_code=401, headers={
                "WWW-Authenticate": 'Basic realm="IntakeFlow private workspace", charset="UTF-8"',
                "Cache-Control": "no-store"})

    @app.middleware("http")
    async def access_log(request: Request, call_next):
        # Structured access log. Never logs bodies, query strings or credentials.
        request_id = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        started = time.perf_counter()
        response = await call_next(request)
        log.info(json.dumps({
            "event": "http", "request_id": request_id, "method": request.method,
            "path": request.url.path, "status": response.status_code,
            "ms": int((time.perf_counter() - started) * 1000), "env": settings.env,
        }))
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        if settings.env not in {"dev", "test"}:
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    def over_llm_budget(conn: sqlite3.Connection) -> bool:
        """Spend cap for deployments that run a paid model, such as a public demo with a real key."""
        if settings.llm_daily_intake_budget <= 0 or llm.provider == "mock":
            return False
        midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
        used = db.count_runs_since(conn, midnight.isoformat(timespec="seconds"))
        return used >= settings.llm_daily_intake_budget

    def get_conn() -> Iterator[sqlite3.Connection]:
        conn = db.connect(settings.database_path)
        try:
            yield conn
        finally:
            conn.close()

    def principal(x_api_key: str | None = Header(None), conn: sqlite3.Connection = Depends(get_conn)) -> Principal:
        if not x_api_key:
            raise HTTPException(401, "missing X-API-Key header")
        row = db.lookup_api_key(conn, hash_key(x_api_key))
        if row is None:
            raise HTTPException(401, "invalid or revoked API key")
        return Principal(tenant_id=row["tenant_id"], role=row["role"], key_id=row["id"])

    def require(*roles: str):
        def dependency(p: Principal = Depends(principal)) -> Principal:
            if p.role not in roles:
                raise HTTPException(403, f"role '{p.role}' may not do this")
            return p
        return dependency

    def run_delivery(tenant_id: str | None = None) -> dict:
        if crm is None:
            return {"skipped": "no CRM configured"}
        conn = db.connect(settings.database_path)
        try:
            return deliver_pending(conn, crm, settings.outbox_max_attempts, tenant_id=tenant_id)
        finally:
            conn.close()

    # ---- ops ----
    @app.get("/healthz")
    def healthz():
        return {"ok": True, "version": __version__, "env": settings.env}

    @app.get("/readyz")
    def readyz(conn: sqlite3.Connection = Depends(get_conn)):
        conn.execute("SELECT 1 FROM tenants LIMIT 1")
        return {"ok": True, "llm": llm.provider, "crm": crm.name if crm else "none"}

    @app.get("/", include_in_schema=False)
    def ui():
        return FileResponse(STATIC / "index.html", headers={
            "Cache-Control": "no-cache", "Content-Security-Policy": CONSOLE_CSP})

    @app.get("/v1/demo")
    def demo():
        """Tells the console whether this is a demo workspace. The key is handed out only in demo mode.

        In the public demo that key is published. In a private deployment this route, like every
        other, sits behind the password, and the key is the workspace's own.
        """
        if not settings.demo_mode:
            return {"demo": False}
        return {"demo": True, "private": bool(settings.ui_password), "key": settings.demo_key,
                "firm": DEMO_FIRM["name"], "llm": llm.provider, "model": llm.model,
                "conflict_list": [name for name, _role, _ref in DEMO_FIRM["parties"]]}

    @app.get("/v1/integrations")
    def integrations(p: Principal = Depends(require("staff", "admin")),
                     conn: sqlite3.Connection = Depends(get_conn)):
        return {
            "llm": {"provider": llm.provider, "model": llm.model},
            "public_apis": enrich.stats() if enrich else [],
            "crm": {"name": crm.name if crm else "none", "outbox": db.Repo(conn, p.tenant_id).outbox_counts()},
        }

    # ---- intakes ----
    @app.post("/v1/intakes", status_code=201)
    def create_intake(body: IntakeCreate, p: Principal = Depends(require("intake", "staff", "admin")),
                      conn: sqlite3.Connection = Depends(get_conn)):
        if not limiter.allow(p.key_id):
            raise HTTPException(429, "rate limit exceeded", headers={"Retry-After": "60"})
        repo = db.Repo(conn, p.tenant_id)
        contact = {"name": body.contact_name, "email": body.contact_email, "phone": body.contact_phone}
        intake_id = repo.create_intake(body.text, contact)
        audit.append(conn, p.tenant_id, p.actor, "intake.created", intake_id)
        if over_llm_budget(conn):
            # Keep the lead, skip the paid analysis, and put it in front of a person.
            repo.update_intake(intake_id, status="needs_human_review",
                               failure="not analysed: today's model budget for this deployment is used up")
        else:
            runner(repo).run(intake_id)
        row = repo.get_intake(intake_id)
        audit.append(conn, p.tenant_id, "system:workflow", "intake.processed", intake_id, {"status": row["status"]})
        if p.role == "intake":
            # The public form key learns nothing about the firm's analysis or conflicts.
            return {"id": intake_id, "status": "received"}
        return _intake_view(row)

    @app.get("/v1/intakes")
    def list_intakes(p: Principal = Depends(require("staff", "admin")),
                     conn: sqlite3.Connection = Depends(get_conn)):
        return {"items": [_intake_view(r, full=False) for r in db.Repo(conn, p.tenant_id).list_intakes()]}

    def _get_or_404(repo: db.Repo, intake_id: str) -> sqlite3.Row:
        row = repo.get_intake(intake_id)
        if row is None:  # also the answer for another tenant's id: do not reveal that it exists
            raise HTTPException(404, "intake not found")
        return row

    @app.get("/v1/intakes/{intake_id}")
    def get_intake(intake_id: str, p: Principal = Depends(require("staff", "admin")),
                   conn: sqlite3.Connection = Depends(get_conn)):
        row = _get_or_404(db.Repo(conn, p.tenant_id), intake_id)
        audit.append(conn, p.tenant_id, p.actor, "intake.viewed", intake_id)
        return _intake_view(row)

    @app.get("/v1/intakes/{intake_id}/trace")
    def get_trace(intake_id: str, p: Principal = Depends(require("staff", "admin")),
                  conn: sqlite3.Connection = Depends(get_conn)):
        repo = db.Repo(conn, p.tenant_id)
        _get_or_404(repo, intake_id)
        return {"runs": repo.runs_with_traces(intake_id)}

    @app.post("/v1/intakes/{intake_id}/rerun")
    def rerun(intake_id: str, p: Principal = Depends(require("staff", "admin")),
              conn: sqlite3.Connection = Depends(get_conn)):
        repo = db.Repo(conn, p.tenant_id)
        if _get_or_404(repo, intake_id)["status"] in FINAL:
            raise HTTPException(409, "intake already decided")
        if over_llm_budget(conn):
            raise HTTPException(429, "today's model budget for this deployment is used up; try again tomorrow")
        audit.append(conn, p.tenant_id, p.actor, "intake.rerun", intake_id)
        runner(repo).run(intake_id)
        return _intake_view(repo.get_intake(intake_id))

    @app.post("/v1/intakes/{intake_id}/decision")
    def decide(intake_id: str, body: Decision, background: BackgroundTasks,
               p: Principal = Depends(require("staff", "admin")),
               conn: sqlite3.Connection = Depends(get_conn)):
        repo = db.Repo(conn, p.tenant_id)
        # The whole decision runs under the write lock, and the status is read inside it. Reading it
        # first and writing later let two simultaneous requests both pass the "already decided" check.
        with db.transaction(conn):
            row = _get_or_404(repo, intake_id)
            if row["status"] in FINAL:
                raise HTTPException(409, f"intake already {row['status']}")
            if body.decision == "reject":
                repo.update_intake(intake_id, status="rejected", decision_note=body.note)
                audit.append(conn, p.tenant_id, p.actor, "intake.rejected", intake_id,
                             {"previous_status": row["status"]})
            else:
                if not row["result_json"]:
                    raise HTTPException(409, "no completed analysis to approve; rerun the workflow first")
                if row["status"] == "needs_conflict_review" and (p.role != "admin" or not body.note.strip()):
                    raise HTTPException(403, "a possible conflict can only be cleared by an admin, with a note")
                result = json.loads(row["result_json"])
                payload = {
                    "intake_id": intake_id,
                    "client_name": result["extraction"]["client_name"],
                    "email": result["extraction"]["email"],
                    "phone": result["extraction"]["phone"],
                    "practice_area": result["classification"]["practice_area"],
                    "urgency": result["triage"]["urgency"],
                    "summary": result["draft"]["summary"],
                }
                # status change, outbox row and audit entry commit together
                repo.update_intake(intake_id, status="approved", decision_note=body.note)
                repo.enqueue_outbox(intake_id, payload)
                audit.append(conn, p.tenant_id, p.actor, "intake.approved", intake_id,
                             {"previous_status": row["status"]})
        if body.decision == "approve":
            background.add_task(run_delivery, p.tenant_id)
        return _intake_view(repo.get_intake(intake_id))

    # ---- lawyer feedback: the loop from review back into the eval set ----
    @app.post("/v1/intakes/{intake_id}/feedback", status_code=201)
    def add_feedback(intake_id: str, body: FeedbackIn, p: Principal = Depends(require("staff", "admin")),
                     conn: sqlite3.Connection = Depends(get_conn)):
        repo = db.Repo(conn, p.tenant_id)
        _get_or_404(repo, intake_id)
        if body.verdict == "incorrect" and not (body.field or body.note.strip()):
            raise HTTPException(422, "say what was wrong: pick a field or add a note")
        feedback_id = repo.add_feedback(intake_id, body.verdict, body.field, body.expected, body.note, p.actor)
        audit.append(conn, p.tenant_id, p.actor, "feedback.recorded", intake_id,
                     {"feedback_id": feedback_id, "verdict": body.verdict, "field": body.field})
        return {"id": feedback_id}

    @app.get("/v1/intakes/{intake_id}/feedback")
    def intake_feedback(intake_id: str, p: Principal = Depends(require("staff", "admin")),
                        conn: sqlite3.Connection = Depends(get_conn)):
        repo = db.Repo(conn, p.tenant_id)
        _get_or_404(repo, intake_id)
        return {"items": [{k: r[k] for k in ("id", "verdict", "field", "expected", "note", "created_at")}
                          for r in repo.list_feedback(intake_id)]}

    @app.get("/v1/feedback/eval-cases")
    def feedback_eval_cases(p: Principal = Depends(require("admin")),
                            conn: sqlite3.Connection = Depends(get_conn)):
        """Corrections in the format of evals/cases.jsonl, so a real miss becomes a regression case.

        These contain client text. Anonymise before committing them to the repository.
        """
        rows = db.Repo(conn, p.tenant_id).list_feedback()
        audit.append(conn, p.tenant_id, p.actor, "feedback.exported", "eval-cases", {"count": len(rows)})
        return {"cases": [{"id": f"feedback-{r['id']}", "text": r["raw_text"], "expect": {r["field"]: r["expected"]},
                           "note": r["note"]}
                          for r in rows if r["verdict"] == "incorrect" and r["field"] in EVAL_FIELDS and r["expected"]],
                "total_feedback": len(rows),
                "correct": sum(1 for r in rows if r["verdict"] == "correct")}

    # ---- admin ----
    @app.post("/v1/parties", status_code=201)
    def add_party(body: PartyIn, p: Principal = Depends(require("admin")),
                  conn: sqlite3.Connection = Depends(get_conn)):
        party_id = db.Repo(conn, p.tenant_id).add_party(body.name, normalize_name(body.name), body.role,
                                                        body.matter_ref)
        audit.append(conn, p.tenant_id, p.actor, "party.added", party_id, {"role": body.role})
        return {"id": party_id}

    @app.get("/v1/outbox")
    def outbox(p: Principal = Depends(require("admin")), conn: sqlite3.Connection = Depends(get_conn)):
        return {"items": [dict(r) for r in db.Repo(conn, p.tenant_id).list_outbox()]}

    @app.post("/v1/outbox/flush")
    def flush(p: Principal = Depends(require("admin"))):
        return run_delivery(p.tenant_id)

    @app.get("/v1/audit")
    def audit_log(p: Principal = Depends(require("admin")), conn: sqlite3.Connection = Depends(get_conn)):
        return {"integrity": audit.verify(conn, p.tenant_id), "items": audit.entries(conn, p.tenant_id)}

    return app
