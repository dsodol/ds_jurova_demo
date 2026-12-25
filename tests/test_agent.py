"""The investigator: a bounded tool-using agent. These tests pin its limits and its failure modes."""
from __future__ import annotations

import json

from app.llm.anthropic_client import to_anthropic_messages
from app.llm.base import ToolCall
from app.workflow.agent import MAX_TOOL_CALLS, MAX_TURNS

from .conftest import make_env, submit
from .test_public_apis import GLEIF_SHOPIFY, FakeWeb

CONFLICT_TEXT = ("I am Marcus Lee. I was fired by Northwind Logistics Inc. last week without severance. "
                 "marcus.lee@example.com")


def agent_trace(env, intake_id, key="a_staff"):
    runs = env.call("GET", f"/v1/intakes/{intake_id}/trace", key=key).json()["runs"]
    return [s for s in runs[-1]["steps"] if s["step"] == "investigate" or s["step"].startswith("tool:")]


def test_agent_calls_tools_then_answers_and_every_step_is_traced(env):
    intake = submit(env, CONFLICT_TEXT)
    assert intake["result"]["investigation"] == {
        "status": "completed", "turns": 2, "tool_calls": 1, "additional_names": [],
        "notes": "Checked 1 named party against the conflict list."}
    trace = agent_trace(env, intake["id"])
    assert [(s["step"], s["attempt"], s["status"]) for s in trace] == [
        ("investigate", 1, "ok"), ("tool:search_conflict_list", 1, "ok"), ("investigate", 2, "ok")]
    assert json.loads(trace[0]["output_redacted"]) == [
        {"tool": "search_conflict_list", "input": {"name": "Northwind Logistics Inc"}}]
    hits = json.loads(trace[1]["output_redacted"])
    assert hits[0]["name"] == "Northwind Logistics Inc." and hits[0]["similarity"] == 1.0


def test_no_parties_means_no_tool_calls(env):
    intake = submit(env, "Hello, I have a legal problem and would like a call back please. 519-555-0100")
    assert intake["result"]["investigation"]["tool_calls"] == 0
    assert intake["result"]["investigation"]["status"] == "completed"


def test_agent_uses_the_registry_tool_when_it_is_offered(tmp_path):
    web = FakeWeb()
    env = make_env(tmp_path, enrichment=web.enrichment())
    intake = submit(env, "My name is Jordan Blake. I have a job offer from Shopify Inc. and want the "
                         "employment contract reviewed. jordan.blake@example.com")
    investigation = intake["result"]["investigation"]
    assert investigation["tool_calls"] == 2 and investigation["additional_names"] == ["SHOPIFY INC."]
    assert [s["step"] for s in agent_trace(env, intake["id"])] == [
        "investigate", "tool:lookup_company_registry", "tool:search_conflict_list", "investigate"]
    env.conn.close()


def test_a_runaway_agent_is_stopped_at_the_tool_budget(env):
    env.llm.faults["investigate"] = ["loop"]
    intake = submit(env, CONFLICT_TEXT)
    investigation = intake["result"]["investigation"]
    assert investigation["status"] == "stopped_at_limit"
    assert (investigation["turns"], investigation["tool_calls"]) == (MAX_TURNS, MAX_TOOL_CALLS)
    refused = [s for s in agent_trace(env, intake["id"]) if s["error"] and "budget exhausted" in s["error"]]
    assert len(refused) == MAX_TURNS * 3 - MAX_TOOL_CALLS
    assert intake["status"] == "needs_conflict_review"  # the fixed conflict check still ran


def test_registry_tool_refuses_a_persons_name_even_if_the_model_asks(tmp_path):
    web = FakeWeb()
    env = make_env(tmp_path, enrichment=web.enrichment())
    env.llm.faults["investigate"] = ["person_lookup"]
    intake = submit(env, CONFLICT_TEXT)
    refused = [s for s in agent_trace(env, intake["id"]) if s["step"] == "tool:lookup_company_registry"][0]
    assert refused["status"] == "error" and "only organisation names" in refused["error"]
    sent = [r.url.params["filter[entity.legalName]"] for r in web.requests]
    assert "Marcus Lee" not in sent  # the person's name never left the system
    assert intake["result"]["investigation"]["status"] == "completed"  # the agent recovered and finished
    env.conn.close()


def test_an_invented_name_is_dropped_so_it_cannot_raise_a_false_conflict(env):
    env.call("POST", "/v1/parties", key="a_admin",
             json={"name": "Completely Invented Holdings Ltd", "role": "client"})
    env.llm.faults["investigate"] = [None, "invented_name"]
    intake = submit(env, "My name is Priya Nair. I was rear-ended by a driver named Carl Jensen. "
                         "priya.nair@example.com")
    assert intake["result"]["investigation"]["additional_names"] == []
    assert intake["result"]["conflicts"] == [] and intake["status"] == "qualified"


def test_agent_failure_falls_back_to_the_fixed_lookup(tmp_path):
    web = FakeWeb()
    env = make_env(tmp_path, enrichment=web.enrichment())
    env.llm.faults["investigate"] = ["timeout"]
    intake = submit(env, "My name is Jordan Blake. I have a job offer from Shopify Inc. and want the "
                         "employment contract reviewed. jordan.blake@example.com")
    assert intake["result"]["investigation"]["status"] == "failed"
    assert intake["result"]["entity_lookups"][0]["matches"][0]["legal_name"] == "SHOPIFY INC."
    runs = env.call("GET", f"/v1/intakes/{intake['id']}/trace").json()["runs"]
    assert "registry_lookup" in [s["step"] for s in runs[-1]["steps"]]
    assert intake["status"] == "qualified"
    env.conn.close()


def test_garbled_final_answer_fails_the_agent_not_the_intake(env):
    env.llm.faults["investigate"] = ["malformed"]
    intake = submit(env, CONFLICT_TEXT)
    assert intake["result"]["investigation"]["status"] == "failed"
    assert intake["status"] == "needs_conflict_review"


def test_agent_can_be_switched_off(tmp_path):
    env = make_env(tmp_path, agent_enabled=False)
    intake = submit(env, CONFLICT_TEXT)
    assert intake["result"]["investigation"] is None and agent_trace(env, intake["id"]) == []
    assert intake["status"] == "needs_conflict_review"
    env.conn.close()


def test_conflict_search_tool_sees_only_the_callers_firm(env):
    # Northwind is on Firm A's list only. Firm B's agent must find nothing.
    intake = submit(env, CONFLICT_TEXT, key="b_staff")
    tool = [s for s in agent_trace(env, intake["id"], key="b_staff") if s["step"] == "tool:search_conflict_list"][0]
    assert json.loads(tool["output_redacted"]) == []


def test_transcript_converts_to_the_messages_api_shape():
    transcript = [
        {"role": "user", "text": "hello"},
        {"role": "assistant", "text": "Checking.", "tool_calls": [
            ToolCall("call_0", "lookup_company_registry", {"name": "Acme Inc"}),
            ToolCall("call_1", "search_conflict_list", {"name": "Acme Inc"})]},
        {"role": "tool", "tool_call_id": "call_0", "name": "lookup_company_registry", "content": "[]", "is_error": False},
        {"role": "tool", "tool_call_id": "call_1", "name": "search_conflict_list", "content": "down", "is_error": True},
        {"role": "assistant", "text": "", "tool_calls": [ToolCall("call_2", "search_conflict_list", {"name": "Acme"})]},
        {"role": "tool", "tool_call_id": "call_2", "name": "search_conflict_list", "content": "[]", "is_error": False},
    ]
    messages = to_anthropic_messages(transcript)
    assert [m["role"] for m in messages] == ["user", "assistant", "user", "assistant", "user"]
    assert messages[1]["content"][0] == {"type": "text", "text": "Checking."}
    assert messages[1]["content"][1] == {"type": "tool_use", "id": "call_0", "name": "lookup_company_registry",
                                         "input": {"name": "Acme Inc"}}
    # both results of one assistant turn travel in a single user message
    assert [b["tool_use_id"] for b in messages[2]["content"]] == ["call_0", "call_1"]
    assert messages[2]["content"][1]["is_error"] is True
    assert messages[3]["content"] == [{"type": "tool_use", "id": "call_2", "name": "search_conflict_list",
                                       "input": {"name": "Acme"}}]
