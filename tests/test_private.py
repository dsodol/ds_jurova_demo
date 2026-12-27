"""A private deployment: everything a person can open asks for the deployment's password."""
from __future__ import annotations

import base64

import pytest
from fastapi.testclient import TestClient

from app import main
from app.config import MIN_UI_PASSWORD, PUBLIC_DEMO_KEY, Settings
from app.llm.mock_client import MockLLM
from app.main import DEMO_CRM_TOKEN, bearer_matches, create_app, password_matches

from .conftest import PI_TEXT, TODAY

PASSWORD = "correct horse: battery staple"  # a colon inside the password must work
PROTECTED = ["/", "/static/app.js", "/v1/demo", "/v1/intakes", "/v1/integrations", "/readyz", "/docs", "/openapi.json",
             # the built-in mock CRM is a mounted application with pages of its own
             "/mock-crm/_debug/state", "/mock-crm/healthz", "/mock-crm/docs", "/mock-crm/openapi.json"]


@pytest.fixture
def private(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "FAILED_PASSWORD_DELAY", 0)
    settings = Settings(env="demo", database_path=str(tmp_path / "private.db"), demo_mode=True,
                        ui_password=PASSWORD, require_ui_password=True)
    app = create_app(settings, llm=MockLLM(), today=lambda: TODAY, sleep=lambda _s: None, enrichment=None)
    return settings, TestClient(app)


def test_everything_asks_for_the_password_except_the_health_check(private):
    _, client = private
    for path in PROTECTED:
        resp = client.get(path)
        assert resp.status_code == 401, path
        assert resp.headers["WWW-Authenticate"].startswith('Basic realm="IntakeFlow private workspace"')
        assert resp.headers["X-Content-Type-Options"] == "nosniff" and resp.headers["Cache-Control"] == "no-store"
        assert "Harbour" not in resp.text  # a refusal says nothing about what is behind it
    health = client.get("/healthz")
    assert health.status_code == 200 and set(health.json()) == {"ok", "version", "env"}


def test_only_the_right_password_opens_it(private):
    _, client = private
    assert client.get("/", auth=("denis", "wrong password here")).status_code == 401
    assert client.get("/", auth=("denis", PASSWORD + " ")).status_code == 401
    assert client.get("/", headers={"Authorization": "Basic not-base64!"}).status_code == 401
    assert client.get("/", headers={"Authorization": f"Bearer {PASSWORD}"}).status_code == 401
    for user in ("denis", "", "anyone at all"):  # the user name is not part of the secret
        page = client.get("/", auth=(user, PASSWORD))
        assert page.status_code == 200 and "Content-Security-Policy" in page.headers
    assert client.get("/static/app.js", auth=("x", PASSWORD)).status_code == 200


def test_the_workspace_key_is_its_own_and_the_published_one_is_dead(private):
    settings, client = private
    info = client.get("/v1/demo", auth=("x", PASSWORD)).json()
    assert info["private"] is True and info["llm"] == "mock" and info["model"] == "mock-heuristic-v1"
    key = info["key"]
    assert key == settings.demo_key and key != PUBLIC_DEMO_KEY and key.startswith("ifk_") and PASSWORD not in key
    # The key is not enough without the password, and the published key is not a key here at all.
    assert client.get("/v1/intakes", headers={"X-API-Key": key}).status_code == 401
    assert client.get("/v1/intakes", headers={"X-API-Key": PUBLIC_DEMO_KEY}, auth=("x", PASSWORD)).status_code == 401
    assert client.get("/v1/intakes", headers={"X-API-Key": key}, auth=("x", PASSWORD)).status_code == 200


def test_an_intake_runs_behind_the_password(private):
    settings, client = private
    resp = client.post("/v1/intakes", headers={"X-API-Key": settings.demo_key}, auth=("x", PASSWORD), json={"text": PI_TEXT})
    assert resp.status_code == 201 and resp.json()["status"] == "qualified"
    assert client.post("/v1/intakes", headers={"X-API-Key": settings.demo_key}, json={"text": PI_TEXT}).status_code == 401


def test_the_built_in_mock_crm_is_reached_only_with_this_process_token_or_the_password(private):
    _, client = private
    url, body = "/mock-crm/api/v4/contacts.json", {"data": {"name": "Test Person"}}
    # The header this process sends on its own calls to the mock CRM; the token is made at start-up.
    token = client.app.state.crm_adapter._auth["Authorization"].removeprefix("Bearer ")
    assert token != DEMO_CRM_TOKEN and len(token) >= 24
    # Without a credential, or with the token published in the repository, the gate refuses.
    for headers in ({}, {"Authorization": f"Bearer {DEMO_CRM_TOKEN}"}, {"Authorization": "Bearer "},
                    {"Authorization": f"bearer {token}x"}):
        resp = client.post(url, headers=headers, json=body)
        assert resp.status_code == 401 and resp.headers["WWW-Authenticate"].startswith("Basic"), headers
    # The app's own call passes the gate and is accepted by the CRM.
    assert client.post(url, headers={"Authorization": f"Bearer {token}"}, json=body).status_code == 201
    # The token opens nothing outside the mock CRM.
    assert client.get("/v1/demo", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    assert client.get("/", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    # A signed-in person can look at the mock CRM's state; the CRM still wants its token for writes.
    assert client.get("/mock-crm/_debug/state", auth=("x", PASSWORD)).json()["contacts"] == 1
    assert client.post(url, auth=("x", PASSWORD), json=body).json() == {"detail": "bad token"}


def test_it_cannot_start_unprotected_or_behind_a_weak_password(monkeypatch):
    with pytest.raises(ValueError, match="UI_PASSWORD is empty"):
        Settings(require_ui_password=True)
    with pytest.raises(ValueError, match=f"at least {MIN_UI_PASSWORD} characters"):
        Settings(ui_password="short")
    monkeypatch.setenv("REQUIRE_UI_PASSWORD", "1")
    monkeypatch.delenv("UI_PASSWORD", raising=False)
    with pytest.raises(ValueError, match="UI_PASSWORD is empty"):
        Settings.from_env()
    monkeypatch.setenv("UI_PASSWORD", PASSWORD)
    settings = Settings.from_env()
    assert settings.ui_password == PASSWORD and settings.demo_key != PUBLIC_DEMO_KEY
    monkeypatch.setenv("DEMO_KEY", "ifk_chosen_by_hand")
    assert Settings.from_env().demo_key == "ifk_chosen_by_hand"


def test_the_public_demo_is_unchanged(tmp_path):
    settings = Settings(env="demo", database_path=str(tmp_path / "public.db"), demo_mode=True)
    client = TestClient(create_app(settings, llm=MockLLM(), enrichment=None))
    assert client.get("/").status_code == 200
    info = client.get("/v1/demo").json()
    assert info["private"] is False and info["key"] == PUBLIC_DEMO_KEY


def test_password_matches():
    def header(user: str, password: str) -> str:
        return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()

    assert password_matches(header("u", "pässwörd-with-ünicode"), "pässwörd-with-ünicode")
    assert password_matches(header("", "a:b:c"), "a:b:c")
    assert password_matches("basic " + header("u", "secret-secret")[6:], "secret-secret")  # scheme is case-insensitive
    assert not password_matches(header("secret-secret", ""), "secret-secret")  # the password, not the user name
    assert not password_matches("Basic " + base64.b64encode(b"no-colon").decode(), "no-colon")
    assert not password_matches(None, "x") and not password_matches("", "x")


def test_a_password_pasted_with_a_trailing_line_break_is_used_without_it(monkeypatch, tmp_path):
    monkeypatch.setenv("UI_PASSWORD", f"  {PASSWORD}\n")
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "pasted.db"))
    settings = Settings.from_env()
    assert settings.ui_password == PASSWORD
    with TestClient(create_app(settings)) as client:
        assert client.get("/v1/demo", auth=("x", PASSWORD)).status_code == 200
        assert client.get("/v1/demo", auth=("x", PASSWORD + "\n")).status_code == 401
    monkeypatch.setenv("UI_PASSWORD", "short \n\n\n\n\n\n\n\n")  # padding does not make a password long enough
    with pytest.raises(ValueError, match="at least 12 characters"):
        Settings.from_env()


def test_bearer_matches():
    assert bearer_matches("Bearer abc123", "abc123")
    assert not bearer_matches("Bearer abc123", "abc1234") and not bearer_matches("bearer abc123", "abc123")
    assert not bearer_matches("Bearer ", "") and not bearer_matches("Bearer ", None) and not bearer_matches(None, "abc")
    assert not bearer_matches("Bearer tökèn", "token")  # odd characters do not raise
