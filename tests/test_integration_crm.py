"""CRM delivery through the real HTTP adapter against the mock CRM."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import audit, db
from app.integrations.base import CRMError
from app.integrations.clio import ClioLikeAdapter
from app.integrations.mock_crm import create_mock_crm
from app.integrations.outbox import deliver_pending

from .conftest import submit

PAYLOAD = {"intake_id": "int_1", "client_name": "Priya Nair", "email": "p@example.com", "phone": None,
           "practice_area": "personal_injury", "urgency": "low", "summary": "Rear-end collision."}


def adapter_for(crm_app, token="t", retries=3):
    return ClioLikeAdapter(token=token, client=TestClient(crm_app), max_retries=retries, sleep=lambda _s: None)


def approve(env, intake_id):
    resp = env.call("POST", f"/v1/intakes/{intake_id}/decision", json={"decision": "approve", "note": "ok"})
    assert resp.status_code == 200, resp.text
    return resp.json()


def outbox_row(env):
    return env.call("GET", "/v1/outbox", key="a_admin").json()["items"][0]


def test_approval_creates_contact_and_matter(crm_env):
    intake = submit(crm_env)
    approve(crm_env, intake["id"])  # delivery runs as a background task after the response
    row = outbox_row(crm_env)
    assert row["status"] == "delivered" and row["attempts"] == 1
    contact = crm_env.crm_state["contacts"][1]
    assert contact["name"] == "Priya Nair"
    assert contact["email_addresses"][0]["address"] == "priya.nair@example.com"
    matter = crm_env.crm_state["matters"][1001]
    assert matter["client"] == {"id": 1} and matter["custom_number"] == intake["id"]
    actions = [e["action"] for e in audit.entries(crm_env.conn, crm_env.tenant_a)]
    assert "crm.delivered" in actions


def test_rejected_intake_is_never_sent(crm_env):
    intake = submit(crm_env)
    crm_env.call("POST", f"/v1/intakes/{intake['id']}/decision", json={"decision": "reject"})
    assert crm_env.call("GET", "/v1/outbox", key="a_admin").json()["items"] == []
    assert crm_env.crm_state["writes_seen"] == 0


def test_adapter_retries_transient_errors():
    crm_app = create_mock_crm(fail_first=2, token="t")
    result = adapter_for(crm_app).push_intake(PAYLOAD, "intake:int_1")
    assert result == {"contact_id": 1, "matter_id": 1001}
    assert crm_app.state.crm["writes_seen"] == 4  # two 503s, then contact and matter


def test_adapter_does_not_retry_client_errors():
    crm_app = create_mock_crm(fail_first=0, token="t")
    with pytest.raises(CRMError) as excinfo:
        adapter_for(crm_app, token="wrong").push_intake(PAYLOAD, "intake:int_1")
    assert excinfo.value.retryable is False
    assert crm_app.state.crm["writes_seen"] == 0  # rejected at auth, once


def test_replay_with_same_key_creates_no_duplicates():
    crm_app = create_mock_crm(fail_first=0, token="t")
    adapter = adapter_for(crm_app)
    first = adapter.push_intake(PAYLOAD, "intake:int_1")
    second = adapter.push_intake(PAYLOAD, "intake:int_1")
    assert first == second
    assert len(crm_app.state.crm["contacts"]) == 1 and len(crm_app.state.crm["matters"]) == 1


def test_crash_between_contact_and_matter_is_safe_to_retry():
    """Contact succeeds, matter call fails: the retry must reuse the contact, not create a second."""
    crm_app = create_mock_crm(fail_first=0, token="t")
    state = crm_app.state.crm
    adapter = adapter_for(crm_app, retries=1)
    state["fail_kinds"] = {"matters"}  # the contact call succeeds, the matter call fails
    with pytest.raises(CRMError):
        adapter.push_intake(PAYLOAD, "intake:int_1")
    assert len(state["contacts"]) == 1 and len(state["matters"]) == 0
    state["fail_kinds"] = set()
    adapter.push_intake(PAYLOAD, "intake:int_1")
    assert len(state["contacts"]) == 1 and len(state["matters"]) == 1


def test_outage_backs_off_then_dead_letters_and_is_audited(crm_env):
    crm_env.crm_state["fail_first"] = 10_000  # CRM is down
    intake = submit(crm_env)
    approve(crm_env, intake["id"])
    row = outbox_row(crm_env)
    assert row["status"] == "pending" and row["attempts"] == 1 and "503" in row["last_error"]
    # Not due yet: flushing now does nothing.
    assert crm_env.call("POST", "/v1/outbox/flush", key="a_admin").json() == {"delivered": 0, "retry": 0, "dead": 0}
    # Later (past the backoff), still down: attempts are exhausted (max 2 in this fixture).
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    adapter = crm_env.app.state.crm_adapter
    counts = deliver_pending(crm_env.conn, adapter, crm_env.settings.outbox_max_attempts, now=later)
    assert counts == {"delivered": 0, "retry": 0, "dead": 1}
    assert outbox_row(crm_env)["status"] == "dead"
    assert "crm.delivery_failed" in [e["action"] for e in audit.entries(crm_env.conn, crm_env.tenant_a)]
    # The intake itself stays approved and visible; nothing is lost.
    assert crm_env.call("GET", f"/v1/intakes/{intake['id']}").json()["status"] == "approved"


def test_recovery_after_outage_delivers_exactly_once(crm_env):
    crm_env.crm_state["fail_first"] = 3  # down for the first delivery (3 adapter tries), then healthy
    intake = submit(crm_env)
    approve(crm_env, intake["id"])
    assert outbox_row(crm_env)["status"] == "pending"
    later = datetime.now(timezone.utc) + timedelta(hours=1)
    adapter = crm_env.app.state.crm_adapter
    assert deliver_pending(crm_env.conn, adapter, 5, now=later)["delivered"] == 1
    assert deliver_pending(crm_env.conn, adapter, 5, now=later) == {"delivered": 0, "retry": 0, "dead": 0}
    assert len(crm_env.crm_state["contacts"]) == 1 and len(crm_env.crm_state["matters"]) == 1


def test_delivery_is_scoped_to_the_callers_tenant(crm_env):
    crm_env.crm_state["fail_first"] = 3
    intake = submit(crm_env)
    approve(crm_env, intake["id"])
    conn = db.connect(crm_env.settings.database_path)
    conn.execute("UPDATE outbox SET next_attempt_at='2000-01-01T00:00:00+00:00'")  # make it due
    conn.close()
    # Firm B's admin flushing must not deliver Firm A's row.
    assert crm_env.call("POST", "/v1/outbox/flush", key="b_admin").json()["delivered"] == 0
    assert crm_env.call("POST", "/v1/outbox/flush", key="a_admin").json()["delivered"] == 1


class ReentrantCRM:
    """Simulates a second worker starting a delivery pass while the first is mid-request."""
    name = "reentrant"

    def __init__(self, conn):
        self.conn = conn
        self.pushes = 0
        self.nested = None

    def push_intake(self, payload, idempotency_key):
        self.pushes += 1
        if self.nested is None:
            self.nested = deliver_pending(self.conn, self, 5)
        return {"contact_id": 1, "matter_id": 1001}


def test_two_workers_never_deliver_the_same_row(env):
    """Regression: a manual flush racing the background task sent one intake to the CRM twice."""
    intake = submit(env)
    approve(env, intake["id"])  # env has no CRM configured, so the row stays pending
    crm = ReentrantCRM(env.conn)
    assert deliver_pending(env.conn, crm, 5) == {"delivered": 1, "retry": 0, "dead": 0}
    assert crm.nested == {"delivered": 0, "retry": 0, "dead": 0}
    assert crm.pushes == 1
    delivered = [e for e in audit.entries(env.conn, env.tenant_a) if e["action"] == "crm.delivered"]
    assert len(delivered) == 1


def test_row_abandoned_mid_send_is_reclaimed_after_the_lease(env):
    intake = submit(env)
    approve(env, intake["id"])
    env.conn.execute("UPDATE outbox SET status='sending'")  # a worker died after claiming the row
    crm = ReentrantCRM(env.conn)
    crm.nested = {}  # no nested pass in this test
    assert deliver_pending(env.conn, crm, 5)["delivered"] == 0  # lease still held
    later = datetime.now(timezone.utc) + timedelta(minutes=10)
    assert deliver_pending(env.conn, crm, 5, now=later)["delivered"] == 1
