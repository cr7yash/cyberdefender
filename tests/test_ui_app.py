# Author: Praharsha Nelaturi (94725656)
# File: tests/test_ui_app.py — Streamlit AppTest checks that the UI page loads, runs and shows results
"""Tests for ui/app.py with Streamlit's AppTest (no browser, no Ollama).

The pipeline is replaced by a fake that writes a small finished run, so the Generate flow, the
background job and every results tab can be exercised quickly.
"""
import time

import pytest
from streamlit.testing.v1 import AppTest

from common.config import REPO_ROOT
from common.schemas import AppRun, ArchitecturePlan, ModulePlan, RunResult, TestReport, TraceEvent, Usage
from servers.paths import output_root

APP = str(REPO_ROOT / "ui" / "app.py")


def _fake_run(**kwargs):
    """Stand in for run_pipeline: write a tiny run folder and return its RunResult.

    Args:
        **kwargs: the arguments the UI passes (checked by the test through ``calls``).

    Returns:
        The RunResult, also saved as result.json.
    """
    _fake_run.calls.append(kwargs)
    kwargs["on_progress"]("requirements", "2 features")
    root = output_root() / "20261121-130000-beef"
    (root / "demo").mkdir(parents=True, exist_ok=True)
    (root / "demo" / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    result = RunResult(
        run_id=root.name, files=["demo/calc.py"], fr_subset=kwargs["fr_subset"] or [],
        plan=ArchitecturePlan(entry_point="demo/calc.py",
                              modules=[ModulePlan(path="demo/calc.py", purpose="math", functions=["add() -> int"])]),
        test_report=TestReport(passed=1), test_rounds=[TestReport(passed=1)],
        app_args=kwargs["app_args"] or [], app_run=AppRun(exit_code=0, stdout="ok"),
        usage_by_agent={"coder": Usage(calls=1, prompt_tokens=10, completion_tokens=5)},
        totals=Usage(calls=1, prompt_tokens=10, completion_tokens=5), calls_by_server={"coder": 1},
        trace=[TraceEvent(caller="orchestrator", server="coder", tool="write_module")])
    (root / "result.json").write_text(result.model_dump_json())
    return result


@pytest.fixture
def fake_pipeline(monkeypatch):
    """Replace the real pipeline with :func:`_fake_run` and record its calls.

    Args:
        monkeypatch: pytest's attribute patcher.

    Returns:
        The list of keyword arguments of every call.
    """
    import orchestrator.pipeline as pipeline

    _fake_run.calls = []
    monkeypatch.setattr(pipeline, "run_pipeline", _fake_run)
    return _fake_run.calls


def _wait_for_job(at: AppTest) -> None:
    """Wait until the background job of the page has finished.

    Args:
        at: the running AppTest.
    """
    deadline = time.monotonic() + 20
    while at.session_state["job"].running and time.monotonic() < deadline:
        time.sleep(0.05)


def test_page_loads_and_example_fills_the_inputs():
    """The page renders without errors, and the example button fills both areas and the FR choices."""
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    at.button[0].click().run()
    assert at.text_area[0].value.startswith("# CyberDefender")
    assert at.sidebar.multiselect[0].options[:2] == ["FR1", "FR2"]


def test_generate_needs_both_inputs(fake_pipeline):
    """Generate with empty inputs shows a message and does not start a run."""
    at = AppTest.from_file(APP, default_timeout=30).run()
    next(b for b in at.button if b.label == "Generate").click().run()
    assert "Enter a software description and requirements first." in [e.value for e in at.error]
    assert fake_pipeline == []


def test_generate_runs_in_the_background_and_shows_every_tab(fake_pipeline):
    """Generate starts the job with the sidebar options, then the results tabs appear."""
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.button[0].click().run()
    at.sidebar.multiselect[0].set_value(["FR6", "FR7"]).run()
    at.sidebar.toggle[0].set_value(False).run()
    next(b for b in at.button if b.label == "Generate").click().run()
    _wait_for_job(at)
    at.run()
    assert not at.exception
    call = fake_pipeline[0]
    assert call["fr_subset"] == ["FR6", "FR7"] and call["use_cache"] is False
    assert call["app_args"] == ["--help"]  # FR6+FR7 have no scan command
    assert [t.label for t in at.tabs] == ["Code", "Tests", "Test Results", "Run App", "LLM Usage",
                                         "Agent Trace", "Download"]
    assert at.session_state["result"].run_id == "20261121-130000-beef"
    assert ("LLM calls", "1") in [(m.label, m.value) for m in at.metric]


def test_past_run_can_be_reopened(fake_pipeline):
    """A run saved in output/ is listed in the sidebar and opens with its tabs."""
    _fake_run(on_progress=lambda stage, message: None, fr_subset=None, app_args=None)
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.sidebar.selectbox[0].set_value("20261121-130000-beef").run()
    next(b for b in at.sidebar.button if b.label == "Open run").click().run()
    assert not at.exception
    assert at.session_state["result"].run_id == "20261121-130000-beef"
    assert len(at.tabs) == 7


def test_rerun_report_replaces_the_counts(fake_pipeline, monkeypatch):
    """After Re-run tests, the counts show the new report, on the same redraw."""
    from ui import helpers

    monkeypatch.setattr(helpers, "rerun_tests", lambda run_id: TestReport(passed=0, errors=1))
    _fake_run(on_progress=lambda stage, message: None, fr_subset=None, app_args=None)
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.session_state["result"] = helpers.load_run("20261121-130000-beef")
    at.run()
    assert ("Errors", "0") in [(m.label, m.value) for m in at.metric]
    next(b for b in at.button if b.label == "Re-run tests").click().run()
    assert not at.exception
    assert ("Errors", "1") in [(m.label, m.value) for m in at.metric]
    assert any("Showing the re-run" in i.value for i in at.info)
