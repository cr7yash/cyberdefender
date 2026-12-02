# Author: Praharsha Nelaturi (94725656)
# File: tests/test_ui_helpers.py — tests for the UI's Streamlit-free helpers
"""Tests for ui/helpers.py on a hand-made run folder. No Ollama needed."""
import io
import time
import zipfile

import pytest

from common.schemas import (
    AppRun,
    ArchitecturePlan,
    RunResult,
    Spec,
    TestFailure,
    TestReport,
    TraceEvent,
    Usage,
)
from ui import helpers

CALC = "def add(a, b):\n    return a + b\n"
TESTS = ("from demo.calc import add\n\n\ndef test_fr1_ac1_adds():\n    assert add(2, 2) == 4\n\n\n"
         "def test_fr1_ac1_negative():\n    assert add(-1, 1) == 0\n\n\ndef test_helper_without_ac():\n    assert True\n")


@pytest.fixture
def run(output_dir):
    """Write a small finished run (files, zip and result.json) into the temp output folder.

    Args:
        output_dir: the temp output root from conftest.

    Returns:
        The RunResult.
    """
    root = output_dir / "20261121-120000-abcd"
    (root / "demo").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "demo" / "calc.py").write_text(CALC)
    (root / "tests" / "test_calc.py").write_text(TESTS)
    (root / "usage.json").write_text("{}")
    zip_path = output_dir / f"{root.name}.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("demo/calc.py", CALC)
    spec = Spec.model_validate({"app_name": "Demo", "features": [
        {"id": "FR1", "name": "Add", "acceptance_criteria": [{"id": "FR1-AC1", "text": "add(2, 2) == 4"},
                                                             {"id": "FR1-AC2", "text": "add rejects strings"}]}]})
    failing = TestReport(passed=1, failed=1, failures=[
        TestFailure(test="tests/test_calc.py::test_fr1_ac1_negative", message="assert 1 == 0")])
    result = RunResult(
        run_id=root.name, spec=spec,
        plan=ArchitecturePlan(entry_point="demo/calc.py", modules=[]),
        files=["demo/calc.py", "tests/test_calc.py", "usage.json"], test_report=failing,
        test_rounds=[TestReport(passed=0, failed=2), failing],
        usage_by_agent={"coder": Usage(calls=2, prompt_tokens=100, completion_tokens=50),
                        "tester": Usage(cache_hits=1)},
        totals=Usage(calls=2, prompt_tokens=100, completion_tokens=50, cache_hits=1),
        calls_by_server={"workspace": 3, "coder": 1},
        trace=[TraceEvent(caller="orchestrator", server="coder", tool="write_module", arg_bytes=10, latency_ms=5,
                          usage=Usage(calls=2, prompt_tokens=100, completion_tokens=50)),
               TraceEvent(caller="coder", server="workspace", tool="write_file", error="boom")],
        zip_path=str(zip_path), stage_seconds={"coder": 1.5, "tests": 0.5})
    (root / "result.json").write_text(result.model_dump_json())
    return result


def test_example_inputs_load_without_header_comments():
    """The example button gets the real CyberDefender texts, minus the file header comments."""
    description, requirements = helpers.load_example()
    assert description.startswith("# CyberDefender") and "<!--" not in description
    assert helpers.fr_ids(requirements) == [f"FR{i}" for i in range(1, 12)]


def test_fr_ids_read_headings_once_in_order():
    """Only FR headings count, case-insensitively, without repeats."""
    text = "# Title\nFR9 mentioned in text\n## fr2 B\n### FR1 A\n## FR2 again\n## Non-functional\n"
    assert helpers.fr_ids(text) == ["FR2", "FR1"]


@pytest.mark.parametrize("subset, command", [
    ([], "scan inputs/samples/auth.log"),
    (["FR1", "FR2", "FR9", "FR4"], "scan inputs/samples/auth.log"),
    (["FR6", "FR7"], "--help"),
])
def test_default_app_command_fits_the_subset(subset, command):
    """Demo subsets without scan's features fall back to --help."""
    assert helpers.default_app_command(subset) == command


def test_past_runs_are_listed_and_reloaded(run):
    """A run with result.json shows up and loads back as the same RunResult."""
    assert helpers.list_runs() == [run.run_id]
    assert helpers.load_run(run.run_id) == run


def test_files_are_split_and_read_safely(run):
    """Sources and tests are told apart; reads outside the run give ''."""
    assert helpers.split_files(run) == (["demo/calc.py"], ["tests/test_calc.py"])
    assert helpers.read_run_file(run.run_id, "demo/calc.py") == CALC
    assert helpers.read_run_file(run.run_id, "../secret.txt") == ""
    assert helpers.read_run_file(run.run_id, "missing.py") == ""


def test_ac_coverage_maps_tests_to_criteria_and_shows_gaps(run):
    """Tests are matched to AC ids by name, failures are marked, and untested criteria are listed."""
    rows = {(r["AC"], r["test"]): r for r in helpers.ac_coverage_rows(run)}
    assert rows[("FR1-AC1", "test_fr1_ac1_adds")]["status"] == "passed"
    assert rows[("FR1-AC1", "test_fr1_ac1_negative")]["status"] == "failed"
    assert rows[("FR1-AC1", "test_fr1_ac1_adds")]["criterion"] == "add(2, 2) == 4"
    assert rows[("FR1-AC2", "(no test)")]["status"] == "missing"
    assert rows[("(none)", "test_helper_without_ac")]["file"] == "tests/test_calc.py"


def test_round_rows_give_the_pass_rate_per_round(run):
    """Each test run becomes a row; the pass rate is passed / all."""
    assert helpers.round_rows(run) == [
        {"round": "initial", "passed": 0, "failed": 2, "errors": 0, "pass rate %": 0.0},
        {"round": "after repair 1", "passed": 1, "failed": 1, "errors": 0, "pass rate %": 50.0}]


def test_usage_rows_have_every_agent_and_a_total(run):
    """The usage table has one row per agent, stage seconds, and a TOTAL row."""
    rows = helpers.usage_rows(run)
    assert [r["agent"] for r in rows] == ["coder", "tester", "TOTAL"]
    assert rows[0] == {"agent": "coder", "calls": 2, "prompt tokens": 100, "completion tokens": 50,
                       "total tokens": 150, "cache hits": 0, "seconds": 1.5}
    assert rows[1]["cache hits"] == 1 and rows[1]["seconds"] is None
    assert rows[2]["calls"] == 2 and rows[2]["seconds"] == 2.0


def test_server_trace_and_graph_rows(run):
    """MCP calls are counted per server, listed in order, and grouped by caller and server."""
    assert helpers.server_rows(run) == [{"server": "workspace", "MCP calls": 3}, {"server": "coder", "MCP calls": 1}]
    first, second = helpers.trace_rows(run)
    assert first["call"] == "coder.write_module" and first["tokens"] == 150 and first["LLM calls"] == 2
    assert second["#"] == 2 and second["tokens"] is None and second["error"] == "boom"
    assert helpers.call_graph_rows(run) == [{"caller": "coder", "server": "workspace", "calls": 1},
                                            {"caller": "orchestrator", "server": "coder", "calls": 1}]


def test_downloads_offer_the_zip_and_existing_reports(run):
    """The zip and the JSON reports that exist are offered; missing ones are skipped."""
    names = [name for _, name, _ in helpers.run_downloads(run)]
    assert names == [f"{run.run_id}.zip", f"{run.run_id}-usage.json", f"{run.run_id}-result.json"]


def test_downloads_rebuild_a_missing_zip_from_the_run_folder(run):
    """A run whose zip_path points to another machine still offers its code and tests as a zip."""
    moved = run.model_copy(update={"zip_path": "/elsewhere/old.zip"})
    label, name, data = helpers.run_downloads(moved)[0]
    assert label == "Project zip (code + tests)" and name == f"{run.run_id}.zip"
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        assert sorted(zf.namelist()) == [f"{run.run_id}/{f}" for f in sorted(run.files)]
    assert helpers.run_downloads(moved.model_copy(update={"files": ["../x.py", "gone.py"]}))[0][0] == "usage.json"


def test_rerun_tests_and_run_app_go_through_mcp(run, output_dir):
    """Re-run tests and Run app call the real test_runner server."""
    (output_dir / run.run_id / "demo" / "cli.py").write_text(
        "import sys\n\nif __name__ == '__main__':\n    print('args', sys.argv[1:])\n")
    report = helpers.rerun_tests(run.run_id)
    assert (report.passed, report.failed) == (3, 0)  # the real run passes all three
    app = helpers.run_app(run.run_id, "demo/cli.py", ["scan", "x.log"])
    assert app == AppRun(exit_code=0, stdout="args ['scan', 'x.log']", stderr="")


def test_pipeline_job_runs_in_the_background_and_keeps_progress(monkeypatch):
    """The job calls run_pipeline in a thread, records progress, and keeps the result."""
    import orchestrator.pipeline as pipeline

    def fake_run_pipeline(**kwargs):
        """Stand in for the pipeline.

        Args:
            **kwargs: the job's arguments.

        Returns:
            A RunResult.
        """
        kwargs["on_progress"]("start", "hello")
        assert kwargs["fr_subset"] is None and kwargs["samples_dir"] == "inputs/samples"
        return RunResult(run_id="r1")

    monkeypatch.setattr(pipeline, "run_pipeline", fake_run_pipeline)
    job = helpers.PipelineJob("d", "r", [], True, ["--help"]).start()
    deadline = time.monotonic() + 10
    while job.running and time.monotonic() < deadline:
        time.sleep(0.05)
    assert job.result == RunResult(run_id="r1") and job.error == ""
    assert [(stage, message) for _, stage, message in job.snapshot()] == [("start", "hello")]


def test_pipeline_job_reports_the_innermost_error(monkeypatch):
    """An exception group from anyio is unwrapped to the real error."""
    import orchestrator.pipeline as pipeline

    def failing(**kwargs):
        """Fail like an MCP server that could not start.

        Args:
            **kwargs: ignored.

        Raises:
            ExceptionGroup: always.
        """
        raise ExceptionGroup("tasks", [RuntimeError("Connection closed")])

    monkeypatch.setattr(pipeline, "run_pipeline", failing)
    job = helpers.PipelineJob("d", "r", [], True, None).start()
    while job.running:
        time.sleep(0.05)
    assert job.error.startswith("RuntimeError: Connection closed (an MCP server exited at start")
    assert job.snapshot()[-1][1] == "error"


def test_tests_in_a_file_that_fails_to_import_are_errors(run, output_dir):
    """Yash's case: an import error makes the runner report the bare file path, so its tests are errors."""
    (output_dir / run.run_id / "tests" / "test_calc.py").write_text(
        "from demo.calc import nope\n\n\ndef test_fr1_ac1_x():\n    assert True\n")
    report = helpers.rerun_tests(run.run_id)  # the real test_runner server
    assert [f.test for f in report.failures] == ["tests/test_calc.py"] and report.errors == 1
    rows = helpers.ac_coverage_rows(run, report)
    assert [(r["test"], r["status"]) for r in rows if r["file"]] == [("test_fr1_ac1_x", "error")]


def test_tests_in_a_cut_off_file_are_listed_as_errors(run, output_dir):
    """A test file cut off mid-way still lists its tests (as errors) instead of hiding them."""
    (output_dir / run.run_id / "tests" / "test_calc.py").write_text(
        "def test_fr1_ac1_a():\n    assert True\n\n\ndef test_fr1_ac2_b():\n    x = 'unterminated\n")
    report = TestReport(errors=1, failures=[TestFailure(test="tests/test_calc.py", message="SyntaxError")])
    rows = {r["test"]: r["status"] for r in helpers.ac_coverage_rows(run, report)}
    assert rows == {"test_fr1_ac1_a": "error", "test_fr1_ac2_b": "error"}


@pytest.mark.parametrize("failures, counts, status", [
    ([], (0, 0), "passed"),
    (["tests/test_calc.py::test_fr1_ac1_adds"], (1, 0), "failed"),
    (["tests/test_calc.py"], (0, 1), "error"),
    (["(timeout)"], (0, 1), "error"),
    ([f"tests/test_calc.py::other_{i}" for i in range(10)], (12, 0), "unknown"),
])
def test_status_of_one_test(failures, counts, status):
    """A test is failed, error, unknown (failure list cut at 10) or passed, from the report alone."""
    report = TestReport(failed=counts[0], errors=counts[1],
                        failures=[TestFailure(test=t, message="m") for t in failures])
    assert helpers.status_of_test("tests/test_calc.py", "test_fr1_ac1_adds", report, ran=True) == status
    assert helpers.status_of_test("tests/test_calc.py", "test_fr1_ac1_adds", report, ran=False) == "not run"
