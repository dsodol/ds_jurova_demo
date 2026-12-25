"""Public-API integrations, tested offline against responses recorded from the real services.

tests/fixtures/*.json were captured from date.nager.at and api.gleif.org on 2026-12-25.
Run the same checks against the live services with: RUN_LIVE=1 python -m pytest tests/test_public_apis.py
"""
from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.integrations.public_apis import EntityRegistry, HolidayCalendar, PublicApiClient, PublicApiError
from app.workflow.enrichment import Enrichment, looks_like_organisation

from .conftest import make_env, submit

FIXTURES = Path(__file__).parent / "fixtures"
NAGER_2027 = json.loads((FIXTURES / "nager_2027_CA.json").read_text())
GLEIF_SHOPIFY = json.loads((FIXTURES / "gleif_shopify.json").read_text())
EMPTY_GLEIF = {"data": []}


class FakeWeb:
    """Routes requests like the two real services do, and records what was asked."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.fail_with: int | Exception | None = None
        self.gleif = {"Shopify Inc": GLEIF_SHOPIFY}

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self.fail_with, Exception):
            raise self.fail_with
        if self.fail_with:
            return httpx.Response(self.fail_with)
        if request.url.path == "/api/v3/PublicHolidays/2027/CA":
            return httpx.Response(200, json=NAGER_2027)
        if request.url.path.startswith("/api/v3/PublicHolidays/"):
            return httpx.Response(404)
        if request.url.path == "/api/v1/lei-records":
            return httpx.Response(200, json=self.gleif.get(request.url.params["filter[entity.legalName]"], EMPTY_GLEIF))
        return httpx.Response(404)

    def client(self, name="test", **kwargs) -> PublicApiClient:
        http = httpx.Client(transport=httpx.MockTransport(self.handler), base_url="https://api.test")
        return PublicApiClient(name, "https://api.test", client=http, sleep=lambda _s: None, **kwargs)

    def enrichment(self) -> Enrichment:
        return Enrichment(registry=EntityRegistry(self.client("GLEIF")), calendar=HolidayCalendar(self.client("Nager.Date")))


@pytest.fixture
def web():
    return FakeWeb()


# ---- the HTTP client ----

def test_responses_are_cached(web):
    api = web.client()
    assert api.get_json("/api/v3/PublicHolidays/2027/CA") == api.get_json("/api/v3/PublicHolidays/2027/CA")
    assert len(web.requests) == 1
    assert (api.stats["calls"], api.stats["cache_hits"], api.stats["last_ok"]) == (1, 1, True)


def test_cache_expires(web):
    now = [0.0]
    api = web.client(ttl_seconds=60, clock=lambda: now[0])
    api.get_json("/api/v3/PublicHolidays/2027/CA")
    now[0] = 61
    api.get_json("/api/v3/PublicHolidays/2027/CA")
    assert len(web.requests) == 2


def test_server_errors_are_retried_once_then_reported(web):
    web.fail_with = 503
    api = web.client()
    with pytest.raises(PublicApiError, match="http 503"):
        api.get_json("/api/v3/PublicHolidays/2027/CA")
    assert len(web.requests) == 2 and api.stats["errors"] == 2 and api.stats["last_ok"] is False


def test_client_errors_are_not_retried(web):
    with pytest.raises(PublicApiError, match="http 404"):
        web.client().get_json("/api/v3/PublicHolidays/1999/CA")
    assert len(web.requests) == 1


def test_timeouts_become_public_api_errors(web):
    web.fail_with = httpx.ConnectTimeout("slow")
    with pytest.raises(PublicApiError, match="ConnectTimeout"):
        web.client().get_json("/anything")


def test_failures_are_not_cached(web):
    api = web.client()
    web.fail_with = 503
    with pytest.raises(PublicApiError):
        api.get_json("/api/v3/PublicHolidays/2027/CA")
    web.fail_with = None
    assert isinstance(api.get_json("/api/v3/PublicHolidays/2027/CA"), list)


# ---- holiday calendar (Nager.Date) ----

def test_national_holiday_rolls_to_next_business_day(web):
    check = HolidayCalendar(web.client()).check(date(2027, 1, 1), "CA-ON")  # a Friday
    assert (check.is_business_day, check.reason) == (False, "New Year's Day")
    assert check.next_business_day == date(2027, 1, 4)  # skips the weekend too


def test_weekend_needs_no_holiday_match(web):
    check = HolidayCalendar(web.client()).check(date(2027, 6, 5), "CA-ON")
    assert (check.reason, check.next_business_day) == ("Saturday", date(2027, 6, 7))


def test_regional_holidays_apply_only_in_their_province(web):
    calendar = HolidayCalendar(web.client())
    assert calendar.check(date(2027, 2, 15), "CA-ON").reason == "Family Day"
    assert calendar.check(date(2027, 2, 15), "CA-QC").is_business_day is True
    assert calendar.check(date(2027, 3, 10), "CA-ON").is_business_day is True


def test_unexpected_holiday_payload_is_an_error_not_a_crash():
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"oops": 1})),
                        base_url="https://api.test")
    with pytest.raises(PublicApiError, match="unexpected response shape"):
        HolidayCalendar(PublicApiClient("Nager.Date", "https://api.test", client=http)).check(date(2027, 3, 10), "CA-ON")


# ---- entity registry (GLEIF) ----

def test_registry_lookup_parses_a_real_record(web):
    (match,) = EntityRegistry(web.client()).lookup("Shopify Inc")
    assert match.legal_name == "SHOPIFY INC." and match.lei == "549300HGQ43STJLLP808"
    assert (match.jurisdiction, match.status, match.country) == ("CA-ON", "ACTIVE", "CA")
    assert match.url.endswith(match.lei)


def test_registry_shape_change_is_reported(web):
    web.gleif["Broken Inc"] = {"data": [{"attributes": {"entity": {}}}]}
    with pytest.raises(PublicApiError, match="unexpected response shape"):
        EntityRegistry(web.client()).lookup("Broken Inc")


def test_only_organisation_names_are_sent_out(web):
    assert looks_like_organisation("Northwind Logistics Inc.") and looks_like_organisation("Maple Property Group")
    assert not looks_like_organisation("Carl Jensen") and not looks_like_organisation("Daniel Alvarez")
    lookups = web.enrichment().entity_lookups(["Carl Jensen", "Shopify Inc", "Daniel Alvarez"])
    assert [l.query for l in lookups] == ["Shopify Inc"]
    sent = [r.url.params["filter[entity.legalName]"] for r in web.requests]
    assert sent == ["Shopify Inc"]


def test_loose_registry_matches_are_dropped(web):
    unrelated = json.loads(json.dumps(GLEIF_SHOPIFY))
    unrelated["data"][0]["attributes"]["entity"]["legalName"]["name"] = "SOMETHING ELSE ENTIRELY LTD"
    web.gleif["Acme Holdings Ltd"] = unrelated
    (lookup,) = web.enrichment().entity_lookups(["Acme Holdings Ltd"])
    assert lookup.matches == [] and lookup.error is None


# ---- through the whole workflow ----

NEW_YEAR_CASE = ("My name is Omar Haddad. I slipped and fell at a store in Ontario on 2025-01-01 and broke "
                 "my wrist. omar.h@example.com")
SHOPIFY_CASE = ("My name is Jordan Blake. I have a job offer from Shopify Inc. and want a lawyer to review "
                "the employment contract before I sign. jordan.blake@example.com")


def trace_steps(env, intake_id):
    runs = env.call("GET", f"/v1/intakes/{intake_id}/trace").json()["runs"]
    return {s["step"]: s for s in runs[-1]["steps"]}


def test_deadline_on_a_holiday_is_flagged_in_the_result(tmp_path, web):
    env = make_env(tmp_path, enrichment=web.enrichment())
    result = submit(env, NEW_YEAR_CASE)["result"]
    limitation = result["limitation"]
    assert limitation["deadline"] == "2027-01-01" and limitation["days_remaining"] == 7
    assert limitation["business_day"] == {
        "date": "2027-01-01", "is_business_day": False, "reason": "New Year's Day",
        "next_business_day": "2027-01-04", "subdivision": "CA-ON", "source": "Nager.Date"}
    # The guard still uses the earlier, unadjusted date.
    assert result["triage"]["urgency"] == "high" and "2027-01-01" in result["triage"]["reasons"][0]
    env.conn.close()


def test_registry_lookup_appears_in_result_and_trace(tmp_path, web):
    env = make_env(tmp_path, enrichment=web.enrichment())
    intake = submit(env, SHOPIFY_CASE)
    (lookup,) = intake["result"]["entity_lookups"]
    assert lookup["query"] == "Shopify Inc" and lookup["matches"][0]["legal_name"] == "SHOPIFY INC."
    assert intake["status"] == "qualified"
    assert trace_steps(env, intake["id"])["tool:lookup_company_registry"]["status"] == "ok"
    env.conn.close()


def test_registered_name_catches_a_conflict_the_typed_name_misses(tmp_path, web):
    text = "I am Marcus Lee. I was fired by Borealis Freight Inc. last week. marcus.lee@example.com"
    registered = json.loads(json.dumps(GLEIF_SHOPIFY))
    registered["data"][0]["attributes"]["entity"]["legalName"]["name"] = "BOREALIS FREIGHT SYSTEMS INC."
    web.gleif["Borealis Freight Inc"] = registered

    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    without = make_env(tmp_path / "a", enrichment=None)
    with_registry = make_env(tmp_path / "b", enrichment=web.enrichment())
    for env in (without, with_registry):
        env.call("POST", "/v1/parties", key="a_admin",
                 json={"name": "Borealis Freight Systems Inc.", "role": "client", "matter_ref": "M-9"})
    assert submit(without, text)["status"] == "qualified"  # "Borealis Freight" alone is not close enough
    flagged = submit(with_registry, text)
    assert flagged["status"] == "needs_conflict_review"
    assert flagged["result"]["conflicts"][0]["matched_name"] == "Borealis Freight Systems Inc."
    without.conn.close(), with_registry.conn.close()


def test_public_api_outage_degrades_without_failing_the_intake(tmp_path, web):
    web.fail_with = httpx.ConnectError("down")
    env = make_env(tmp_path, enrichment=web.enrichment())
    intake = submit(env, "My name is Omar Haddad. I slipped and fell in Ontario on 2025-01-01 at a warehouse "
                         "run by a supplier, Granite Foods Ltd., and broke my wrist. omar.h@example.com")
    result = intake["result"]
    assert intake["status"] == "qualified" and result["triage"]["urgency"] == "high"
    assert result["limitation"]["business_day"] is None
    assert "Nager.Date" in result["limitation"]["calendar_error"]
    assert "GLEIF" in result["entity_lookups"][0]["error"]
    steps = trace_steps(env, intake["id"])
    assert steps["deadline_calendar"]["status"] == "error"
    assert steps["tool:lookup_company_registry"]["status"] == "error"
    env.conn.close()


def test_integrations_endpoint_reports_call_statistics(tmp_path, web):
    env = make_env(tmp_path, enrichment=web.enrichment())
    submit(env, NEW_YEAR_CASE)
    body = env.call("GET", "/v1/integrations").json()
    nager = next(a for a in body["public_apis"] if a["name"] == "Nager.Date")
    assert nager["calls"] == 1 and nager["last_ok"] is True
    assert body["llm"]["provider"] == "mock" and body["crm"]["name"] == "none"
    assert env.call("GET", "/v1/integrations", key="a_intake").status_code == 403
    env.conn.close()


# ---- demo mode ----

def test_demo_mode_seeds_one_firm_and_publishes_its_key(tmp_path):
    from fastapi.testclient import TestClient
    from app import db
    from app.llm.mock_client import MockLLM
    from app.main import create_app

    settings = Settings(env="demo", database_path=str(tmp_path / "demo.db"), demo_mode=True)

    class NoCRM:  # keep the test offline; the built-in mock CRM is covered by scripts/staging_check.sh
        name = "stub"

        def push_intake(self, payload, idempotency_key):
            return {"contact_id": 1, "matter_id": 1001}

    for _ in range(2):  # a restart must not create a second firm
        app = create_app(settings, llm=MockLLM(), crm=NoCRM(), enrichment=None)
    client = TestClient(app)
    info = client.get("/v1/demo").json()
    assert info["demo"] is True and "Northwind Logistics Inc." in info["conflict_list"]
    resp = client.post("/v1/intakes", headers={"X-API-Key": info["key"]}, json={
        "text": "I am Marcus Lee. I was fired by Northwind Logistics Inc. marcus.lee@example.com"})
    assert resp.json()["status"] == "needs_conflict_review"
    conn = db.connect(settings.database_path)
    assert conn.execute("SELECT COUNT(*) FROM tenants").fetchone()[0] == 1
    conn.close()


def test_normal_mode_publishes_nothing(env):
    assert env.client.get("/v1/demo").json() == {"demo": False}
    assert env.client.get("/v1/intakes", headers={"X-API-Key": "ifk_public_demo_key"}).status_code == 401


def test_demo_mode_cannot_run_in_prod():
    with pytest.raises(ValueError, match="demo mode"):
        Settings(env="prod", llm_provider="anthropic", demo_mode=True)


# ---- opt-in: the same assertions against the real services ----

@pytest.mark.skipif(not os.environ.get("RUN_LIVE"), reason="set RUN_LIVE=1 to call the real APIs")
def test_live_services_still_match_the_recorded_shapes():
    check = HolidayCalendar().check(date(2027, 1, 1), "CA-ON")
    assert (check.reason, check.next_business_day) == ("New Year's Day", date(2027, 1, 4))
    matches = EntityRegistry().lookup("Shopify Inc")
    assert any(m.legal_name == "SHOPIFY INC." and m.jurisdiction == "CA-ON" for m in matches)
