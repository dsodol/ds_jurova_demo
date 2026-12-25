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
