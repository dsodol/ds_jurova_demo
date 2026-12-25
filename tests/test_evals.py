from __future__ import annotations

from evals.run_evals import run


def test_eval_suite_passes_on_mock_provider():
    report = run("mock")
    assert report["failures"] == []
    assert report["checks"] >= 30
