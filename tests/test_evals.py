from __future__ import annotations

from evals.run_evals import run


def test_eval_suite_passes_on_mock_provider():
    report = run("mock")
    assert report["failures"] == []
    assert report["checks"] >= 30


def test_a_run_that_cannot_finish_is_reported_with_the_providers_error(monkeypatch):
    """What a live run against a rate-limited key looks like: the report has to say why, not only that it missed."""
    import evals.run_evals as runner_module
    from app.llm.mock_client import MockLLM

    monkeypatch.setattr(runner_module.time, "sleep", lambda _s: None)
    monkeypatch.setattr("app.workflow.runner.time.sleep", lambda _s: None)
    monkeypatch.setattr(runner_module, "build_llm", lambda settings: MockLLM(faults={"extract": ["timeout"] * 3}))
    report = run("mock", delay=5)
    assert report["errors"] == [{"case": "pi-basic", "error": "extract: llm_error: simulated provider timeout"}]
    assert {f["case"] for f in report["failures"]} == {"pi-basic"}  # only the first case lost its checks
    assert report["model"] == "mock-heuristic-v1"
