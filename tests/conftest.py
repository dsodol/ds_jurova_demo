from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app import db
from app.config import Settings
from app.integrations.clio import ClioLikeAdapter
from app.integrations.mock_crm import create_mock_crm
from app.llm.mock_client import MockLLM
from app.main import create_app
from app.workflow.rules import normalize_name

TODAY = date(2026, 12, 25)
AREAS_A = ["personal_injury", "employment", "family", "real_estate", "wills_estates", "business"]
PI_TEXT = ("My name is Priya Nair. I was rear-ended in a collision in Ontario on 2026-06-02 by a driver "
           "named Carl Jensen and injured my neck. Reach me at priya.nair@example.com or 519-555-0142.")


def make_env(tmp_path, crm=None, enrichment=None, **overrides):
    # enrichment=None keeps the suite offline; tests that want it inject a fixture-backed one.
    settings = Settings(env="test", database_path=str(tmp_path / "test.db"), **overrides)
    llm = MockLLM()
    app = create_app(settings, llm=llm, crm=crm, today=lambda: TODAY, sleep=lambda _s: None,
                     enrichment=enrichment)
    conn = db.connect(settings.database_path)
    tenant_a = db.create_tenant(conn, "Firm A", AREAS_A)
    tenant_b = db.create_tenant(conn, "Firm B", ["immigration"])
    db.Repo(conn, tenant_a).add_party("Northwind Logistics Inc.", normalize_name("Northwind Logistics Inc."),
                                      "client", "M-2031")
    keys = {f"{name}_{role}": db.create_api_key(conn, tid, role)
            for name, tid in (("a", tenant_a), ("b", tenant_b)) for role in ("intake", "staff", "admin")}
    client = TestClient(app)

    def call(method: str, path: str, key: str | None = "a_staff", **kwargs):
        headers = {"X-API-Key": keys[key]} if key else {}
        return client.request(method, path, headers=headers, **kwargs)

    return SimpleNamespace(settings=settings, llm=llm, app=app, conn=conn, client=client, call=call,
                           keys=keys, tenant_a=tenant_a, tenant_b=tenant_b)


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    yield e
    e.conn.close()


@pytest.fixture
def crm_env(tmp_path):
    """App wired to the mock CRM through the real HTTP adapter."""
    crm_app = create_mock_crm(fail_first=0, token="t")
    adapter = ClioLikeAdapter(token="t", client=TestClient(crm_app), sleep=lambda _s: None)
    e = make_env(tmp_path, crm=adapter, outbox_max_attempts=2)
    e.crm_state = crm_app.state.crm
    yield e
    e.conn.close()


def submit(env, text: str = PI_TEXT, key: str = "a_staff") -> dict:
    resp = env.call("POST", "/v1/intakes", key=key, json={"text": text})
    assert resp.status_code == 201, resp.text
    return resp.json()
