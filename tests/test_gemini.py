"""The Gemini client against a scripted transport: no network and no key.

These tests pin the request shapes taken from Google's REST documentation. They cannot prove
that the live API accepts them; `python -m evals.run_evals --provider gemini` does that.
"""
from __future__ import annotations

import json

import httpx
import pytest

from app import db
from app.config import Settings
from app.llm import build_llm
from app.llm.base import LLMError, ToolCall
from app.llm.gemini_client import (DEFAULT_RATE_LIMIT_WAIT, MAX_OUTPUT_TOKENS, NO_SIGNATURE, GeminiError, GeminiLLM,
                                   to_gemini_contents)
from app.workflow import WorkflowRunner
from app.workflow.rules import normalize_name

from .conftest import AREAS_A, TODAY

SEARCH_TOOL = {"name": "search_conflict_list", "description": "Search the firm's conflict list.",
               "input_schema": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]}}


def reply(*parts, finish="STOP") -> dict:
    return {"candidates": [{"content": {"role": "model", "parts": list(parts)}, "finishReason": finish}]}


def ok(payload: dict) -> httpx.Response:
    return httpx.Response(200, json=payload)


def error(status: int, google_status: str, message: str, details: list | None = None, headers=None) -> httpx.Response:
    return httpx.Response(status, headers=headers or {}, json={
        "error": {"code": status, "status": google_status, "message": message, "details": details or []}})


def make(handler, **kwargs):
    """A client whose transport is `handler(request, n)`. Returns (llm, requests seen, sleeps asked for)."""
    seen: list[httpx.Request] = []
    slept: list[float] = []

    def transport(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request, len(seen))

    llm = GeminiLLM("gemini-test", api_key="k-test-secret", sleep=slept.append,
                    client=httpx.Client(transport=httpx.MockTransport(transport)), **kwargs)
    return llm, seen, slept


def body(request: httpx.Request) -> dict:
    return json.loads(request.content)


# ---- plain completion ----

def test_complete_sends_the_documented_shape_and_returns_only_visible_text():
    llm, seen, _ = make(lambda request, n: ok(reply({"text": "weighing it up", "thought": True}, {"text": '{"a": 1}'})))
    assert llm.complete(task="extract", system="SYSTEM TEXT", user="USER TEXT") == '{"a": 1}'
    request = seen[0]
    assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/models/gemini-test:generateContent"
    assert request.headers["x-goog-api-key"] == "k-test-secret"  # in a header, so never in a logged URL
    sent = body(request)
    assert sent["systemInstruction"] == {"parts": [{"text": "SYSTEM TEXT"}]}
    assert sent["contents"] == [{"role": "user", "parts": [{"text": "USER TEXT"}]}]
    config = sent["generationConfig"]
    assert config["responseMimeType"] == "application/json" and config["maxOutputTokens"] == MAX_OUTPUT_TOKENS >= 8192
    # Google asks that sampling parameters stay at their defaults on current models.
    assert not {"temperature", "topP", "topK", "thinkingConfig"} & set(config)


def test_thinking_level_is_sent_only_when_configured():
    llm, seen, _ = make(lambda request, n: ok(reply({"text": "{}"})), thinking_level="Low")
    llm.complete(task="t", system="s", user="u")
    assert body(seen[0])["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    with pytest.raises(ValueError, match="GEMINI_THINKING_LEVEL"):
        GeminiLLM("gemini-test", api_key="k", thinking_level="maximum")


def test_json_mode_is_dropped_for_good_if_the_api_refuses_it():
    def handler(request, n):
        if "responseMimeType" in body(request)["generationConfig"]:
            return error(400, "INVALID_ARGUMENT", 'Unknown name "responseMimeType"')
        return ok(reply({"text": '```json\n{"a": 1}\n```'}))

    llm, seen, _ = make(handler)
    assert "a" in llm.complete(task="t", system="s", user="u")
    assert len(seen) == 2
    llm.complete(task="t", system="s", user="u")
    assert len(seen) == 3  # the second call went straight to the form that worked


def test_a_refused_key_is_reported_and_json_mode_is_kept():
    llm, seen, _ = make(lambda request, n: error(400, "INVALID_ARGUMENT", "API key not valid. Please pass a valid API key."))
    with pytest.raises(GeminiError, match="API key not valid") as caught:
        llm.complete(task="t", system="s", user="u")
    assert caught.value.status == 400 and len(seen) == 2
    assert "k-test-secret" not in str(caught.value)
    assert llm._json_mode is True  # one refused request is no reason to give the mode up


def test_an_error_message_that_repeats_the_key_is_shown_without_it():
    llm, _, _ = make(lambda request, n: error(403, "PERMISSION_DENIED", "The key k-test-secret is not allowed to call this API."))
    with pytest.raises(GeminiError, match="HTTP 403 PERMISSION_DENIED") as caught:
        llm.complete(task="t", system="s", user="u")
    assert "k-test-secret" not in str(caught.value) and "[key removed]" in str(caught.value)


def test_a_key_pasted_with_a_trailing_line_break_is_used_without_it(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "  k-from-a-form\n")
    seen = []

    def handler(request):
        seen.append(request.headers["x-goog-api-key"])
        return ok(reply({"text": '{"a": 1}'}))

    llm = GeminiLLM("gemini-test", client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert llm.complete(task="t", system="s", user="u") == '{"a": 1}' and seen == ["k-from-a-form"]
    monkeypatch.setenv("GEMINI_API_KEY", " \n")
    with pytest.raises(ValueError, match="needs GEMINI_API_KEY"):
        GeminiLLM("gemini-test")


# ---- rate limits and failures ----

def test_a_per_minute_limit_waits_as_told_and_retries_once():
    retry = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "2s"}]
    llm, seen, slept = make(lambda request, n: error(429, "RESOURCE_EXHAUSTED", "quota", retry) if n == 1
                            else ok(reply({"text": "{}"})))
    assert llm.complete(task="t", system="s", user="u") == "{}"
    assert slept == [2.0] and len(seen) == 2


def test_a_daily_quota_fails_at_once_because_waiting_cannot_help():
    quota = [{"@type": "type.googleapis.com/google.rpc.QuotaFailure",
              "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]},
             {"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3s"}]
    llm, seen, slept = make(lambda request, n: error(429, "RESOURCE_EXHAUSTED", "You exceeded your current quota.", quota))
    with pytest.raises(GeminiError, match="HTTP 429 RESOURCE_EXHAUSTED") as caught:
        llm.complete(task="t", system="s", user="u")
    assert caught.value.status == 429 and slept == [] and len(seen) == 1


def test_a_limit_without_a_hint_waits_the_default_once_then_gives_up():
    llm, seen, slept = make(lambda request, n: error(429, "RESOURCE_EXHAUSTED", "slow down"))
    with pytest.raises(GeminiError):
        llm.complete(task="t", system="s", user="u")
    assert slept == [DEFAULT_RATE_LIMIT_WAIT] and len(seen) == 2


def test_a_wait_longer_than_the_ceiling_is_not_taken():
    retry = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "45s"}]
    llm, seen, slept = make(lambda request, n: error(429, "RESOURCE_EXHAUSTED", "quota", retry))
    with pytest.raises(GeminiError):
        llm.complete(task="t", system="s", user="u")
    assert slept == [] and len(seen) == 1


def test_server_and_transport_failures_become_llm_errors_without_the_key():
    llm, _, _ = make(lambda request, n: error(503, "UNAVAILABLE", "The model is overloaded."))
    with pytest.raises(LLMError, match="HTTP 503 UNAVAILABLE: The model is overloaded"):
        llm.complete(task="t", system="s", user="u")

    def refuse(request, n):
        raise httpx.ConnectError("connection refused", request=request)

    llm, _, _ = make(refuse)
    with pytest.raises(LLMError, match="transport error: ConnectError") as caught:
        llm.complete(task="t", system="s", user="u")
    assert "k-test-secret" not in str(caught.value)


def test_a_blocked_prompt_and_an_empty_reply_are_errors_not_empty_answers():
    llm, _, _ = make(lambda request, n: ok({"promptFeedback": {"blockReason": "SAFETY"}}))
    with pytest.raises(GeminiError, match="blocked the prompt \\(SAFETY\\)"):
        llm.complete(task="t", system="s", user="u")
    llm, _, _ = make(lambda request, n: ok(reply(finish="MAX_TOKENS")))
    with pytest.raises(GeminiError, match="empty reply \\(finishReason=MAX_TOKENS\\)"):
        llm.complete(task="t", system="s", user="u")
    # The same in a tool-using turn: no call and no text is a failure with its reason, not a final answer.
    llm, _, _ = make(lambda request, n: ok(reply(finish="MALFORMED_FUNCTION_CALL")))
    with pytest.raises(GeminiError, match="empty reply \\(finishReason=MALFORMED_FUNCTION_CALL\\)"):
        llm.agent_turn(task="t", system="s", transcript=[{"role": "user", "text": "u"}], tools=[SEARCH_TOOL])


# ---- the agent's tool-use turn ----

def test_agent_turn_declares_tools_and_replays_the_models_turn_unchanged():
    first_call = {"functionCall": {"name": "search_conflict_list", "args": {"name": "Borealis"}, "id": "fc_1"},
                  "thoughtSignature": "SIG-A"}
    second_call = {"functionCall": {"name": "search_conflict_list", "args": {"name": "Borealis Freight"}, "id": "fc_2"}}
    final = {"text": '{"additional_names": [], "notes": "nothing found"}'}
    llm, seen, _ = make(lambda request, n: ok(reply(first_call, second_call)) if n == 1 else ok(reply(final)))

    transcript = [{"role": "user", "text": "the intake"}]
    turn = llm.agent_turn(task="investigate", system="SYS", transcript=transcript, tools=[SEARCH_TOOL])
    assert turn.tool_calls == [ToolCall("fc_1", "search_conflict_list", {"name": "Borealis"}),
                               ToolCall("fc_2", "search_conflict_list", {"name": "Borealis Freight"})]
    sent = body(seen[0])
    assert sent["tools"] == [{"functionDeclarations": [{
        "name": "search_conflict_list", "description": SEARCH_TOOL["description"],
        "parameters": SEARCH_TOOL["input_schema"]}]}]
    assert "responseMimeType" not in sent["generationConfig"]  # a tool turn is not forced into JSON

    # What the investigator appends: the model's turn, then one result per call.
    transcript.append({"role": "assistant", "text": turn.text, "tool_calls": turn.tool_calls, "raw": turn.raw})
    transcript.append({"role": "tool", "tool_call_id": "fc_1", "name": "search_conflict_list",
                       "content": "[]", "is_error": False})
    transcript.append({"role": "tool", "tool_call_id": "fc_2", "name": "search_conflict_list",
                       "content": "tool budget exhausted", "is_error": True})
    last = llm.agent_turn(task="investigate", system="SYS", transcript=transcript, tools=[SEARCH_TOOL])
    assert last.tool_calls == [] and "nothing found" in last.text

    contents = body(seen[1])["contents"]
    assert len(contents) == 3
    assert contents[0] == {"role": "user", "parts": [{"text": "the intake"}]}
    # The signature and the ids go back exactly where they came from.
    assert contents[1] == {"role": "model", "parts": [first_call, second_call]}
    # Both results in one user turn, in order, each naming its call.
    assert contents[2] == {"role": "user", "parts": [
        {"functionResponse": {"name": "search_conflict_list", "response": {"result": "[]"}, "id": "fc_1"}},
        {"functionResponse": {"name": "search_conflict_list", "response": {"error": "tool budget exhausted"},
                              "id": "fc_2"}}]}


def test_a_call_without_an_id_gets_a_local_one_that_is_never_sent_back():
    llm, seen, _ = make(lambda request, n: ok(reply({"functionCall": {"name": "search_conflict_list", "args": {"name": "X"}}})))
    turn = llm.agent_turn(task="investigate", system="S", transcript=[{"role": "user", "text": "u"}], tools=[SEARCH_TOOL])
    call = turn.tool_calls[0]
    assert call.id.startswith("noid-")
    contents = to_gemini_contents([
        {"role": "user", "text": "u"},
        {"role": "assistant", "text": "", "tool_calls": turn.tool_calls, "raw": turn.raw},
        {"role": "tool", "tool_call_id": call.id, "name": call.name, "content": "[]", "is_error": False}])
    assert contents[2]["parts"] == [{"functionResponse": {"name": "search_conflict_list", "response": {"result": "[]"}}}]


def test_a_turn_that_did_not_come_from_this_api_carries_the_documented_stand_in_signature():
    contents = to_gemini_contents([
        {"role": "user", "text": "u"},
        {"role": "assistant", "text": "Checking.", "tool_calls": [
            ToolCall("toolu_1", "search_conflict_list", {"name": "X"}),
            ToolCall("toolu_2", "search_conflict_list", {"name": "Y"})]},
    ])
    assert contents[1] == {"role": "model", "parts": [
        {"text": "Checking."},
        {"functionCall": {"name": "search_conflict_list", "args": {"name": "X"}, "id": "toolu_1"},
         "thoughtSignature": NO_SIGNATURE},
        {"functionCall": {"name": "search_conflict_list", "args": {"name": "Y"}, "id": "toolu_2"}}]}
    with pytest.raises(ValueError, match="unknown transcript role"):
        to_gemini_contents([{"role": "system", "text": "x"}])


# ---- wiring ----

def test_the_provider_needs_a_key_and_reads_its_model_from_settings(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        build_llm(Settings(llm_provider="gemini"))
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    llm = build_llm(Settings(llm_provider="gemini", gemini_model="gemini-3.8-flash", gemini_thinking_level="low"))
    assert (llm.provider, llm.model) == ("gemini", "gemini-3.8-flash")


def test_the_whole_workflow_runs_on_the_gemini_client(tmp_path):
    """Every step, and the agent's two turns, through the real runner on a scripted Gemini."""
    answers = {
        "Extract facts": {"client_name": "Marcus Lee", "email": "marcus.lee@example.com", "phone": None,
                          "opposing_parties": ["Northwind Logistics"], "incident_date": None,
                          "jurisdiction": None, "key_facts": ["Fired after nine years."]},
        "Classify the matter": {"practice_area": "employment", "confidence": 0.93, "rationale": "A dismissal."},
        "Assess how quickly": {"urgency": "low", "reasons": ["no dated event"]},
        "Write for the reviewing lawyer": {"summary": "Marcus Lee reports a dismissal.", "follow_up_questions": []},
    }
    tool_call = {"functionCall": {"name": "search_conflict_list", "args": {"name": "Northwind Logistics"}, "id": "fc_9"},
                 "thoughtSignature": "SIG-9"}

    def handler(request, n):
        sent = body(request)
        system = sent["systemInstruction"]["parts"][0]["text"]
        if "conflict-of-interest investigator" in system:
            if len(sent["contents"]) == 1:
                return ok(reply(tool_call))
            assert sent["contents"][1] == {"role": "model", "parts": [tool_call]}
            result = sent["contents"][2]["parts"][0]["functionResponse"]
            assert result["id"] == "fc_9" and "Northwind Logistics Inc." in result["response"]["result"]
            # The fuller name comes from the tool result, so the grounding check keeps it.
            return ok(reply({"text": json.dumps({"additional_names": ["Northwind Logistics Inc."],
                                                  "notes": "The conflict list has the fuller name."})}))
        answer = next(value for marker, value in answers.items() if marker in system)
        return ok(reply({"text": "```json\n" + json.dumps(answer) + "\n```"}))  # wrapped, as models sometimes do

    llm, seen, _ = make(handler)
    settings = Settings(env="test", database_path=str(tmp_path / "gemini.db"), llm_provider="gemini")
    db.init_db(settings.database_path)
    conn = db.connect(settings.database_path)
    repo = db.Repo(conn, db.create_tenant(conn, "Firm", AREAS_A))
    repo.add_party("Northwind Logistics Inc.", normalize_name("Northwind Logistics Inc."), "client", "M-2031")
    intake_id = repo.create_intake("I am Marcus Lee. I was fired by Northwind Logistics. marcus.lee@example.com", {})

    result = WorkflowRunner(llm, repo, settings, today=lambda: TODAY, sleep=lambda _s: None).run(intake_id)

    assert result is not None and result.disposition == "needs_conflict_review"
    assert result.investigation.status == "completed" and result.investigation.tool_calls == 1
    assert result.investigation.additional_names == ["Northwind Logistics Inc."]
    assert len(seen) == 6  # extract, classify, two agent turns, triage, draft
    run = repo.runs_with_traces(intake_id)[0]
    assert (run["provider"], run["model"], run["status"]) == ("gemini", "gemini-test", "ok")
    assert [s["step"] for s in run["steps"]] == ["extract", "classify", "investigate", "tool:search_conflict_list",
                                                 "investigate", "conflict_check", "triage", "draft"]
    conn.close()
