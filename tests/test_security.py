"""Authentication, roles, tenant isolation, redaction and the audit log."""
from __future__ import annotations

import sqlite3

import pytest

from app import audit, db
from app.config import Settings
from app.security import hash_key, redact

from .conftest import make_env, submit


# ---- authentication and roles ----

def test_missing_and_bad_keys_are_rejected(env):
    assert env.call("GET", "/v1/intakes", key=None).status_code == 401
    assert env.client.get("/v1/intakes", headers={"X-API-Key": "ifk_not-a-real-key"}).status_code == 401


def test_keys_are_stored_hashed_only(env):
    stored = {r["key_hash"] for r in env.conn.execute("SELECT key_hash FROM api_keys")}
    assert hash_key(env.keys["a_staff"]) in stored
    assert not any(k in stored for k in env.keys.values())


def test_revoked_key_stops_working(env):
    key_id = db.lookup_api_key(env.conn, hash_key(env.keys["a_staff"]))["id"]
    assert db.revoke_api_key(env.conn, env.tenant_a, key_id)
    assert env.call("GET", "/v1/intakes").status_code == 401


def test_intake_key_can_submit_but_learns_nothing(env):
    resp = env.call("POST", "/v1/intakes", key="a_intake", json={
        "text": "I am Marcus Lee. I was fired by Northwind Logistics Inc. marcus.lee@example.com"})
    assert resp.status_code == 201
    assert resp.json() == {"id": resp.json()["id"], "status": "received"}  # no conflict info leaks to the form
    assert env.call("GET", "/v1/intakes", key="a_intake").status_code == 403
    assert env.call("GET", f"/v1/intakes/{resp.json()['id']}", key="a_intake").status_code == 403


def test_staff_cannot_use_admin_endpoints(env):
    assert env.call("GET", "/v1/audit").status_code == 403
    assert env.call("POST", "/v1/parties", json={"name": "X Corp", "role": "client"}).status_code == 403
    assert env.call("POST", "/v1/parties", key="a_admin", json={"name": "X Corp", "role": "client"}).status_code == 201


def test_only_admin_with_note_can_clear_a_conflict(env):
    intake = submit(env, "I am Marcus Lee. I was fired by Northwind Logistics Inc. marcus.lee@example.com")
    path = f"/v1/intakes/{intake['id']}/decision"
    assert env.call("POST", path, json={"decision": "approve", "note": "fine"}).status_code == 403
    assert env.call("POST", path, key="a_admin", json={"decision": "approve"}).status_code == 403
    ok = env.call("POST", path, key="a_admin", json={"decision": "approve", "note": "Different Northwind; checked."})
    assert ok.status_code == 200 and ok.json()["status"] == "approved"
    assert env.call("POST", path, key="a_admin", json={"decision": "reject"}).status_code == 409  # decided once


def test_input_validation(env):
    assert env.call("POST", "/v1/intakes", json={"text": "too short"}).status_code == 422
    assert env.call("POST", "/v1/intakes", json={"text": "x" * 10_001}).status_code == 422


def test_rate_limit_per_key(tmp_path):
    e = make_env(tmp_path, rate_limit_per_minute=2)
    body = {"json": {"text": "I need help with a lease dispute with my landlord."}}
    assert [e.call("POST", "/v1/intakes", **body).status_code for _ in range(3)] == [201, 201, 429]
    assert e.call("POST", "/v1/intakes", key="a_admin", **body).status_code == 201  # other keys unaffected
    e.conn.close()


# ---- tenant isolation ----

def test_other_tenant_cannot_see_or_act_on_an_intake(env):
    intake = submit(env)
    for method, path, kwargs in [
        ("GET", f"/v1/intakes/{intake['id']}", {}),
        ("GET", f"/v1/intakes/{intake['id']}/trace", {}),
        ("POST", f"/v1/intakes/{intake['id']}/rerun", {}),
        ("POST", f"/v1/intakes/{intake['id']}/decision", {"json": {"decision": "reject"}}),
    ]:
        assert env.call(method, path, key="b_admin", **kwargs).status_code == 404, path
    assert env.call("GET", "/v1/intakes", key="b_staff").json()["items"] == []
    assert env.call("GET", f"/v1/intakes/{intake['id']}").json()["status"] == "qualified"  # untouched


def test_conflict_lists_do_not_cross_tenants(env):
    # Northwind is Firm A's client. Firm B must get no hit and no hint.
    resp = env.call("POST", "/v1/intakes", key="b_staff", json={
        "text": "I am Marcus Lee. I was fired by Northwind Logistics Inc. marcus.lee@example.com"})
    assert resp.json()["result"]["conflicts"] == []


def test_audit_and_outbox_are_tenant_scoped(env):
    submit(env)
    assert env.call("GET", "/v1/audit", key="b_admin").json()["items"] == []
    assert env.call("GET", "/v1/outbox", key="b_admin").json()["items"] == []


def test_every_tenant_table_is_only_queried_with_a_tenant_filter():
    """Cheap static guard: SQL inside Repo must always mention tenant_id."""
    import inspect
    import re
    source = inspect.getsource(db.Repo)
    statements = re.findall(r'"((?:SELECT|UPDATE|DELETE|INSERT)[^"]*(?:"\s*\n\s*f?"[^"]*)*)"', source)
    assert len(statements) >= 10
    for sql in statements:
        assert "tenant_id" in sql or "FROM tenants WHERE id=?" in sql, sql


# ---- redaction ----

@pytest.mark.parametrize("raw,expected", [
    ("mail priya.nair@example.com now", "mail [EMAIL] now"),
    ("call 519-555-0142 or (226) 555 0188", "call [PHONE] or [PHONE]"),
    ("+1 416 555 0199", "[PHONE]"),
    ("SIN 046 454 286", "SIN [SIN]"),
    ("card 4111 1111 1111 1111 ok", "card [CARD] ok"),
    ("on 2026-06-02 at 14:30, file M-2031", "on 2026-06-02 at 14:30, file M-2031"),  # dates and refs survive
])
def test_redact(raw, expected):
    assert redact(raw) == expected


def test_traces_and_audit_hold_no_contact_details(env):
    intake = submit(env)
    env.call("GET", f"/v1/intakes/{intake['id']}")
    trace = env.call("GET", f"/v1/intakes/{intake['id']}/trace").text
    audit_text = env.call("GET", "/v1/audit", key="a_admin").text
    for secret in ("priya.nair@example.com", "519-555-0142"):
        assert secret not in trace and secret not in audit_text
    assert "[EMAIL]" in trace
    assert "Priya" not in audit_text  # audit holds ids and statuses only


# ---- audit log ----

def test_audit_records_the_lifecycle_and_verifies(env):
    intake = submit(env)
    env.call("POST", f"/v1/intakes/{intake['id']}/decision", json={"decision": "reject", "note": "dup"})
    body = env.call("GET", "/v1/audit", key="a_admin").json()
    actions = [i["action"] for i in reversed(body["items"])]
    assert actions == ["intake.created", "intake.processed", "intake.rejected"]
    assert body["integrity"] == {"ok": True, "entries": 3, "first_bad_seq": None}


def test_audit_log_rejects_edits_and_detects_tampering(env):
    submit(env)
    submit(env)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        env.conn.execute("UPDATE audit_log SET actor='nobody'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        env.conn.execute("DELETE FROM audit_log")
    # Someone with direct database access removes the trigger and rewrites history:
    env.conn.execute("DROP TRIGGER audit_no_update")
    env.conn.execute("UPDATE audit_log SET action='intake.viewed' WHERE seq=2")
    assert audit.verify(env.conn, env.tenant_a) == {"ok": False, "entries": 1, "first_bad_seq": 2}


def test_prod_refuses_mock_llm():
    with pytest.raises(ValueError, match="mock"):
        Settings(env="prod", llm_provider="mock")


def test_prod_refuses_plaintext_crm_url():
    with pytest.raises(ValueError, match="https"):
        Settings(env="prod", llm_provider="anthropic", crm_provider="clio", crm_base_url="http://crm.internal")
    Settings(env="prod", llm_provider="anthropic", crm_provider="clio", crm_base_url="https://crm.example")


# ---- response headers and the console's content security policy ----

def test_security_headers_on_every_response(env):
    for path in ("/healthz", "/", "/static/app.js", "/v1/intakes"):
        headers = env.client.get(path).headers
        assert headers["x-content-type-options"] == "nosniff", path
        assert headers["x-frame-options"] == "DENY", path
        assert headers["referrer-policy"] == "no-referrer", path


def test_console_runs_under_a_policy_that_forbids_inline_script(env):
    page = env.client.get("/")
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "unsafe-inline' " not in csp.split("script-src")[1].split(";")[0]
    assert "frame-ancestors 'none'" in csp
    html = page.text
    assert html.count("<script") == 1 and '<script src="/static/app.js"></script>' in html
    assert " onclick=" not in html and "javascript:" not in html
    assert env.client.get("/static/app.js").status_code == 200


# ---- lawyer feedback ----

def test_feedback_is_recorded_audited_and_exported_as_eval_cases(env):
    intake = submit(env)
    path = f"/v1/intakes/{intake['id']}/feedback"
    assert env.call("POST", path, json={"verdict": "correct"}).status_code == 201
    assert env.call("POST", path, json={"verdict": "incorrect"}).status_code == 422  # must say what was wrong
    assert env.call("POST", path, json={"verdict": "incorrect", "field": "urgency", "expected": "medium",
                                        "note": "Client has surgery booked next month."}).status_code == 201
    assert len(env.call("GET", path).json()["items"]) == 2
    export = env.call("GET", "/v1/feedback/eval-cases", key="a_admin").json()
    assert (export["total_feedback"], export["correct"]) == (2, 1)
    (case,) = export["cases"]
    assert case["expect"] == {"urgency": "medium"} and case["text"] == intake["text"]
    actions = [i["action"] for i in env.call("GET", "/v1/audit", key="a_admin").json()["items"]]
    assert actions.count("feedback.recorded") == 2 and "feedback.exported" in actions


def test_feedback_is_tenant_scoped_and_export_is_admin_only(env):
    intake = submit(env)
    path = f"/v1/intakes/{intake['id']}/feedback"
    env.call("POST", path, json={"verdict": "incorrect", "field": "urgency", "expected": "high"})
    assert env.call("POST", path, key="b_staff", json={"verdict": "correct"}).status_code == 404
    assert env.call("GET", path, key="b_staff").status_code == 404
    assert env.call("GET", "/v1/feedback/eval-cases", key="b_admin").json()["cases"] == []
    assert env.call("GET", "/v1/feedback/eval-cases").status_code == 403
    assert env.call("POST", path, key="a_intake", json={"verdict": "correct"}).status_code == 403


# ---- spend cap for a paid model ----

def test_daily_model_budget_caps_paid_runs_but_not_the_mock(tmp_path):
    (tmp_path / "paid").mkdir(), (tmp_path / "free").mkdir()
    paid = make_env(tmp_path / "paid", llm_daily_intake_budget=2)
    paid.llm.provider = "paid-model"  # anything that is not the free stand-in
    body = {"json": {"text": "I need help with a lease dispute with my landlord."}}
    results = [paid.call("POST", "/v1/intakes", **body).json() for _ in range(3)]
    assert [r["result"] is not None for r in results] == [True, True, False]
    # Over budget: the lead is kept and routed to a person, just not analysed.
    assert results[2]["status"] == "needs_human_review" and "budget" in results[2]["failure"]
    assert paid.call("POST", f"/v1/intakes/{results[2]['id']}/rerun").status_code == 429
    free = make_env(tmp_path / "free", llm_daily_intake_budget=2)
    assert [free.call("POST", "/v1/intakes", **body).status_code for _ in range(3)] == [201, 201, 201]
    paid.conn.close(), free.conn.close()


# ---- races ----

def test_simultaneous_decisions_produce_exactly_one_outcome(crm_env):
    """Regression: eight approve/reject requests at once used to yield two 200s or a 500."""
    from concurrent.futures import ThreadPoolExecutor

    for _ in range(4):
        intake = submit(crm_env)
        path = f"/v1/intakes/{intake['id']}/decision"

        def decide(i):
            return crm_env.call("POST", path, json={"decision": "approve" if i % 2 == 0 else "reject", "note": "x"}).status_code

        with ThreadPoolExecutor(8) as pool:
            codes = sorted(pool.map(decide, range(8)))
        assert codes == [200] + [409] * 7, codes
    actions = [i["action"] for i in crm_env.call("GET", "/v1/audit", key="a_admin").json()["items"]]
    assert actions.count("intake.approved") + actions.count("intake.rejected") == 4
    assert len(crm_env.crm_state["contacts"]) == actions.count("intake.approved")


def test_a_late_workflow_run_cannot_overwrite_a_decision(env):
    from app import db

    intake = submit(env)
    env.call("POST", f"/v1/intakes/{intake['id']}/decision", json={"decision": "reject", "note": "dup"})
    repo = db.Repo(env.conn, env.tenant_a)
    assert repo.update_intake(intake["id"], only_if_undecided=True, status="qualified") is False
    assert env.call("GET", f"/v1/intakes/{intake['id']}").json()["status"] == "rejected"


def test_demo_mode_is_capped_by_default(monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("APP_ENV", "demo")
    monkeypatch.delenv("LLM_DAILY_INTAKE_BUDGET", raising=False)
    assert Settings.from_env().llm_daily_intake_budget == 150
    monkeypatch.setenv("DEMO_MODE", "0")
    assert Settings.from_env().llm_daily_intake_budget == 0
