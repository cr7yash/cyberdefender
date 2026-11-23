# Author: Yash Srivastava (90811621)
# File: tests/test_pipeline.py — end-to-end pipeline tests with stub agents and FakeLLM
"""Tests for orchestrator/pipeline.py: real MCP processes, scripted LLM replies, no Ollama."""
import asyncio
import json

import pytest

from common.llm_client import FAKE_ENV
from common.mcp_client import MCPToolError
from common.schemas import ArchitecturePlan, RunResult, TestFailure, TestReport, Usage
from orchestrator.pipeline import (
    _debug_files,
    _failure_groups,
    _plan_and_build,
    _repair,
    _why_worse,
    _Run,
    main,
    new_run_id,
    run_pipeline,
    select_requirements,
)

STUBS = {name: "tests.stub_agents" for name in ["requirements", "architect", "coder", "tester", "debugger"]}

SPEC = {"app_name": "Demo", "features": [
    {"id": "FR1", "name": "Add", "acceptance_criteria": [{"id": "FR1-AC1", "text": "add(2, 2) == 4"}]},
    {"id": "FR2", "name": "Greet", "acceptance_criteria": [{"id": "FR2-AC1", "text": "greet('Ann') == 'Hi Ann'"}]},
]}
PLAN = {"entry_point": "demo/cli.py", "modules": [
    {"path": "demo/calc.py", "purpose": "math", "functions": ["add(a: int, b: int) -> int"], "features": ["FR1"]},
    {"path": "demo/greet.py", "purpose": "greeting", "functions": ["greet(name: str) -> str"], "features": ["FR2"]},
]}
CALC = {"path": "demo/calc.py", "content": "def add(a, b):\n    return a + b\n"}
GREET = {"path": "demo/greet.py", "content": "def greet(name):\n    return 'Hello ' + name\n"}  # bug on purpose
GREET_FIXED = {"path": "demo/greet.py", "content": "def greet(name):\n    return 'Hi ' + name\n"}
TEST_CALC = {"path": "tests/test_calc.py",
             "content": "from demo.calc import add\n\ndef test_fr1_ac1_add():\n    assert add(2, 2) == 4\n"}
TEST_GREET = {"path": "tests/test_greet.py",
              "content": "from demo.greet import greet\n\ndef test_fr2_ac1_greet():\n    assert greet('Ann') == 'Hi Ann'\n"}
FIX = {"text": {"changed_files": [GREET_FIXED], "tests_pass": True}}
NO_FIX = {"text": {"changed_files": [], "tests_pass": False}}
REQS = "# Reqs\nIntro.\n\n## FR1 Add\nadd numbers\n\n## FR2 Greet\ngreet people\n\n## Non-functional requirements\noffline\n"


def _script(tmp_path, monkeypatch, **overrides):
    """Write a FakeLLM script for all stub agents and point every process at it.

    Args:
        tmp_path: pytest temp folder.
        monkeypatch: pytest env patcher.
        **overrides: agent name -> replacement reply list.
    """
    script = {"requirements": [{"text": SPEC}], "architect": [{"text": PLAN}],
              "coder": [{"text": CALC}, {"text": GREET}], "tester": [{"text": TEST_CALC}, {"text": TEST_GREET}],
              "debugger": [FIX]}
    script.update(overrides)
    path = tmp_path / "script.json"
    path.write_text(json.dumps(script))
    monkeypatch.setenv(FAKE_ENV, str(path))


def test_full_run_with_one_repair_round(tmp_path, monkeypatch, output_dir):
    """Happy path: code + tests, one failing test, the debugger fixes it, usage/trace/zip/result saved."""
    _script(tmp_path, monkeypatch)
    stages = []
    result = run_pipeline("A demo app", REQS, on_progress=lambda s, m: stages.append(s), run_id="run1", servers=STUBS)

    assert result.errors == []
    assert result.spec.app_name == "Demo" and len(result.plan.modules) == 2
    assert {"demo/calc.py", "demo/greet.py", "tests/test_calc.py", "tests/test_greet.py"} <= set(result.files)
    initial, repaired = result.test_rounds
    assert (initial.passed, initial.failed) == (1, 1)
    assert initial.failures[0].test == "tests/test_greet.py::test_fr2_ac1_greet"
    assert (repaired.passed, repaired.failed, repaired.errors) == (2, 0, 0) and result.test_report == repaired
    assert "Hi " in (output_dir / "run1" / "demo" / "greet.py").read_text()

    calls = {agent: u.calls for agent, u in result.usage_by_agent.items()}
    assert calls == {"requirements": 1, "architect": 1, "coder": 2, "tester": 2, "debugger": 1}
    assert result.totals.calls == 7 and result.totals.total_tokens > 0

    # agents' own workspace writes are merged into the run trace, attributed to them
    writes = [e.caller for e in result.trace if e.tool == "write_file"]
    assert writes == ["coder", "tester", "coder", "tester", "debugger"]
    # initial run, the check after the debugger's change (kept: more tests pass), the round's re-run
    assert result.calls_by_server["test_runner"] == 3 and result.calls_by_server["debugger"] == 1

    assert stages[0] == "start" and stages[-1] == "done"
    assert {"requirements", "architect", "coder", "tester", "tests", "debugger", "package"} <= set(stages)
    run = output_dir / "run1"
    assert json.loads((run / "usage.json").read_text())["totals"]["calls"] == 7
    assert len(json.loads((run / "trace.json").read_text())["events"]) == len(result.trace)
    assert RunResult.model_validate_json((run / "result.json").read_text()).test_rounds == result.test_rounds
    assert result.zip_path.endswith("run1.zip")
    assert result.app_run is None  # no app_args given


def test_repair_stops_after_max_rounds_when_nothing_helps(tmp_path, monkeypatch, output_dir):
    """A debugger that cannot fix the bug is called once per round, then the run moves on."""
    _script(tmp_path, monkeypatch, debugger=[NO_FIX])
    result = run_pipeline("A demo app", REQS, run_id="run2", servers=STUBS, max_repair_rounds=2)
    assert len(result.test_rounds) == 3 and result.test_report.failed == 1
    assert result.usage_by_agent["debugger"].calls == 2


class _RecordingMCP:
    """In-process stand-in for MCPClient that records calls and returns canned results."""

    def __init__(self, test_reports=None):
        """Start with no recorded calls.

        Args:
            test_reports: run_pytest results to return in order (default: one passing run).
        """
        self.calls = []
        self.test_reports = list(test_reports or [{"passed": 1}])

    async def call(self, server, tool, args):
        """Record the call and answer like the real server would.

        Args:
            server: server short name.
            tool: tool name.
            args: tool arguments.

        Returns:
            A canned AgentResult dict or tool result.
        """
        self.calls.append((server, tool, args))
        canned = {"analyze": SPEC, "design": PLAN, "write_module": CALC, "write_tests": TEST_CALC,
                  "fix": {"changed_files": [], "tests_pass": True}}
        if tool in canned:
            return {"result": canned[tool], "usage": {"calls": 1}}
        if tool == "read_file":
            return {"path": args["path"], "content": ""}
        if tool == "write_file":
            return f"wrote {args['path']}"
        return self.test_reports.pop(0) if len(self.test_reports) > 1 else self.test_reports[0]


def test_each_coder_and_tester_gets_only_its_slice_and_earlier_signatures():
    """Per-module context: own features/criteria only, and only the signatures of earlier modules."""
    mcp = _RecordingMCP()
    asyncio.run(_plan_and_build(_Run("r", None, use_cache=False), mcp, "d", "r"))
    coder_args = [a for s, t, a in mcp.calls if t == "write_module"]
    tester_args = [a for s, t, a in mcp.calls if t == "write_tests"]
    assert [[f["id"] for f in json.loads(a["spec_slice_json"])] for a in coder_args] == [["FR1"], ["FR2"]]
    assert [[c["id"] for c in json.loads(a["acceptance_criteria_json"])] for a in tester_args] == [["FR1-AC1"], ["FR2-AC1"]]
    first = {"path": PLAN["modules"][0]["path"], "functions": PLAN["modules"][0]["functions"]}
    assert [json.loads(a["interfaces_json"]) for a in coder_args] == [[], [first]]
    assert all(a["use_cache"] is False for s, t, a in mcp.calls if s in STUBS)


def test_cli_is_written_last_and_sees_every_other_module():
    """The entry point is moved to the end of the build order, whatever the architect's order was."""
    cli_first = {"entry_point": "demo/cli.py", "modules": [
        {"path": "demo/cli.py", "purpose": "cli", "functions": ["main() -> int"], "features": []}, *PLAN["modules"]]}

    class _CliFirstMCP(_RecordingMCP):
        """Recording MCP whose architect lists the CLI first."""

        async def call(self, server, tool, args):
            """Answer design with the CLI-first plan, everything else as usual.

            Args:
                server: server short name.
                tool: tool name.
                args: tool arguments.

            Returns:
                The canned result.
            """
            if tool == "design":
                self.calls.append((server, tool, args))
                return {"result": cli_first, "usage": {"calls": 1}}
            return await super().call(server, tool, args)

    mcp = _CliFirstMCP()
    asyncio.run(_plan_and_build(_Run("r", None, use_cache=False), mcp, "d", "r"))
    coder_args = [a for s, t, a in mcp.calls if t == "write_module"]
    order = [json.loads(a["module_plan_json"])["path"] for a in coder_args]
    assert order == ["demo/calc.py", "demo/greet.py", "demo/cli.py"]
    assert [m["path"] for m in json.loads(coder_args[-1]["interfaces_json"])] == ["demo/calc.py", "demo/greet.py"]


def test_every_coder_and_tester_gets_the_shared_records():
    """The plan's records reach each module plan, so modules agree on dict keys; a shared record wins."""
    event = "dict: timestamp (str), ip (str), event_type (str)"
    calc = {**PLAN["modules"][0], "records": {"event": "dict: type (str)", "total": "int"}}
    with_records = {**PLAN, "modules": [calc, PLAN["modules"][1]], "records": {"event": event}}

    class _RecordsMCP(_RecordingMCP):
        """Recording MCP whose architect returns shared records."""

        async def call(self, server, tool, args):
            """Answer design with the plan that has records, everything else as usual.

            Args:
                server: server short name.
                tool: tool name.
                args: tool arguments.

            Returns:
                The canned result.
            """
            if tool == "design":
                self.calls.append((server, tool, args))
                return {"result": with_records, "usage": {"calls": 1}}
            return await super().call(server, tool, args)

    mcp = _RecordsMCP()
    asyncio.run(_plan_and_build(_Run("r", None, use_cache=False), mcp, "d", "r"))
    sent = [json.loads(a["module_plan_json"])["records"] for s, t, a in mcp.calls if t in ("write_module", "write_tests")]
    assert sent == [{"event": event, "total": "int"}] * 2 + [{"event": event}] * 2


def test_debugger_gets_only_one_files_failures_and_the_two_files_involved():
    """Each fix call carries one test file's failures plus that test file and its module."""
    failing = {"passed": 0, "failed": 2, "failures": [
        {"test": "tests/test_greet.py::test_a", "message": "boom a"},
        {"test": "tests/test_calc.py::test_b", "message": "boom b"},
        {"test": "(timeout)", "message": "no file to fix"}]}
    mcp = _RecordingMCP(test_reports=[{"passed": 2}])
    run = _Run("r", None, use_cache=True)
    run.test_to_module = {"tests/test_greet.py": "demo/greet.py", "tests/test_calc.py": "demo/calc.py"}
    run.result.test_rounds.append(TestReport.model_validate(failing))
    asyncio.run(_repair(run, mcp, max_rounds=2))
    fixes = [a for s, t, a in mcp.calls if t == "fix"]
    assert [json.loads(a["file_paths_json"]) for a in fixes] == [["tests/test_greet.py", "demo/greet.py"],
                                                                 ["tests/test_calc.py", "demo/calc.py"]]
    assert [[f["message"] for f in json.loads(a["failures_json"])] for a in fixes] == [["boom a"], ["boom b"]]
    assert len(run.result.test_rounds) == 2  # one repair round, then everything passed


def test_a_debugger_change_that_breaks_passing_tests_is_undone(tmp_path, monkeypatch, output_dir):
    """Real runs saw the debugger turn 3 passing tests into 0. Its change is written back to the old
    file when fewer tests pass afterwards, so a repair round can never make the result worse."""
    two_tests = {"path": "tests/test_greet.py", "content": (
        "from demo.greet import greet\n\ndef test_fr2_ac1_greet():\n    assert greet('Ann') == 'Hi Ann'\n\n"
        "def test_fr2_ac1_greet_returns_text():\n    assert isinstance(greet('Ann'), str)\n")}
    breaks_it = {"text": {"changed_files": [{"path": "demo/greet.py", "content": "def greet(name):\n    return None\n"}],
                          "tests_pass": False}}
    _script(tmp_path, monkeypatch, tester=[{"text": TEST_CALC}, {"text": two_tests}], debugger=[breaks_it])
    messages = []
    result = run_pipeline("A demo app", REQS, on_progress=lambda s, m: messages.append(m), run_id="run7",
                          servers=STUBS, max_repair_rounds=1)
    assert [(r.passed, r.failed) for r in result.test_rounds] == [(2, 1), (2, 1)]
    assert (output_dir / "run7" / "demo" / "greet.py").read_text() == GREET["content"]
    assert any(m.startswith("undid demo/greet.py: passing tests fell from 2 to 1") for m in messages)
    writes = [(e.caller, e.server) for e in result.trace if e.tool == "write_file"][-2:]
    assert writes == [("debugger", "workspace"), ("orchestrator", "workspace")]


def test_worse_means_fewer_passing_or_more_errors_at_the_same_pass_count():
    """A change is undone if fewer tests pass, or as many pass but more files fail to import."""
    before = TestReport(passed=3, failed=20, errors=0)
    assert _why_worse(TestReport(passed=1, failed=22), before) == "passing tests fell from 3 to 1"
    assert _why_worse(TestReport(passed=3, failed=19, errors=1), before) == "errors rose from 0 to 1"
    assert _why_worse(TestReport(passed=3, failed=20), before) == ""
    assert _why_worse(TestReport(passed=4, failed=10, errors=9), before) == ""  # more passing wins


def test_worse_also_means_a_failing_test_now_hits_a_missing_name():
    """Run 4: a rewrite dropped `import argparse`; the CLI tests were failing already, so the counts
    stayed the same, but they now failed with NameError. That counts as worse; an old one does not."""
    def report(*messages):
        """Build a report with one failing test per message (passed fixed at 3)."""
        failures = [TestFailure(test=f"tests/test_cli.py::test_{i}", message=m) for i, m in enumerate(messages)]
        return TestReport(passed=3, failed=len(failures), failures=failures)

    assertion = "E       assert 'unknown command' in 'usage: ...'"
    missing = "E       NameError: name 'argparse' is not defined"
    assert _why_worse(report(assertion, assertion), report(assertion, assertion)) == ""
    assert _why_worse(report(missing, assertion), report(assertion, assertion)) == \
        "tests/test_cli.py::test_0 now fails with NameError"
    assert _why_worse(report(missing, "E   ModuleNotFoundError: No module named 'x'"),
                      report(assertion, assertion)) == "tests/test_cli.py::test_0 now fails with NameError (and 1 more)"
    assert _why_worse(report(missing, assertion), report(missing, assertion)) == ""  # it was there before
    better = TestReport(passed=4, failed=1, failures=[TestFailure(test="tests/test_cli.py::test_0", message=missing)])
    assert _why_worse(better, report(assertion, assertion)) == ""  # more passing still wins


def test_a_debugger_change_that_drops_an_import_is_undone(tmp_path, monkeypatch, output_dir):
    """The failing greet test keeps failing, now with NameError: the old file is written back."""
    drops_import = {"text": {"changed_files": [{"path": "demo/greet.py",
                                                "content": "def greet(name):\n    return string.capwords('hi ') + name\n"}],
                             "tests_pass": False}}
    _script(tmp_path, monkeypatch, debugger=[drops_import])
    messages = []
    result = run_pipeline("A demo app", REQS, on_progress=lambda s, m: messages.append(m), run_id="run8",
                          servers=STUBS, max_repair_rounds=1)
    assert [(r.passed, r.failed) for r in result.test_rounds] == [(1, 1), (1, 1)]
    assert (output_dir / "run8" / "demo" / "greet.py").read_text() == GREET["content"]
    assert "undid demo/greet.py: tests/test_greet.py::test_fr2_ac1_greet now fails with NameError" in messages


def test_debugger_also_gets_the_module_where_the_traceback_ends():
    """The real-run case: test_cli imports cli -> rules -> blocklist, and the NameError is in blocklist."""
    run = _Run("r", None, use_cache=True)
    run.result.plan = ArchitecturePlan.model_validate({"entry_point": "pkg/cli.py", "modules": [
        {"path": p, "purpose": "x", "functions": ["f() -> None"]}
        for p in ["pkg/cli.py", "pkg/rules.py", "pkg/blocklist.py"]]})
    run.test_to_module = {"tests/test_cli.py": "pkg/cli.py"}
    message = ("tests/test_cli.py:5: in <module>\n    from pkg.cli import main\n"
               "pkg/cli.py:7: in <module>\n    from pkg.rules import r\n"
               "pkg/rules.py:5: in <module>\n    from pkg.blocklist import load\n"
               "pkg/blocklist.py:3: in <module>\n    def load(p: str) -> Set[str]:\n"
               "E   NameError: name 'Set' is not defined\n/usr/lib/python3.13/ast.py:54: in parse")
    failures = [TestFailure(test="tests/test_cli.py", message=message)]
    assert _debug_files(run, "tests/test_cli.py", failures) == ["tests/test_cli.py", "pkg/cli.py", "pkg/blocklist.py"]
    # nothing extra when the traceback stays in the two files, and never more than MAX_DEBUG_FILES
    plain = [TestFailure(test="tests/test_cli.py::t", message="pkg/cli.py:3: AssertionError")]
    assert _debug_files(run, "tests/test_cli.py", plain) == ["tests/test_cli.py", "pkg/cli.py"]


def test_failures_without_a_generated_test_file_are_not_sent_to_the_debugger():
    """Timeouts and collection problems have no file to fix, so no debugger call is made for them."""
    run = _Run("r", None, use_cache=True)
    report = TestReport(errors=1, failures=[TestFailure(test="(timeout)", message="slow")])
    assert _failure_groups(run, report) == {}


def test_failed_module_is_recorded_and_the_run_continues(tmp_path, monkeypatch, output_dir):
    """A coder returning garbage for one module is an error entry; other modules and tests still run."""
    _script(tmp_path, monkeypatch, coder=[{"text": CALC}, "not json at all"])
    result = run_pipeline("A demo app", REQS, run_id="run3", servers=STUBS, max_repair_rounds=0)
    assert len(result.errors) == 1 and result.errors[0].startswith("coder:")
    assert "demo/calc.py" in result.files and "demo/greet.py" not in result.files
    assert result.usage_by_agent["coder"].calls == 1  # the failed call's usage never came back
    assert result.test_report.errors >= 1  # tests/test_greet.py cannot import demo.greet


def test_usage_of_an_agent_that_gives_up_is_still_counted():
    """An agent_error() carries the calls made before failing; the pipeline adds them to that agent."""
    class _FailingMCP:
        """MCP stand-in whose every call fails like an agent that gave up after its retry."""

        async def call(self, server, tool, args):
            """Fail with usage attached.

            Args:
                server: server short name.
                tool: tool name.
                args: tool arguments.

            Raises:
                MCPToolError: always.
            """
            raise MCPToolError(f"{server}.{tool}: no valid JSON", Usage(calls=2, prompt_tokens=40))

    run = _Run("r", None, use_cache=True)
    assert asyncio.run(run.agent(_FailingMCP(), "architect", "design", {})) is None
    assert run.usage.by_agent()["architect"] == Usage(calls=2, prompt_tokens=40)
    assert run.result.errors == ["architect: architect.design: no valid JSON"]


def test_failed_requirements_step_stops_early_but_still_reports(tmp_path, monkeypatch, output_dir):
    """If the spec step fails there is nothing to build; the run returns cleanly with the error."""
    _script(tmp_path, monkeypatch, requirements=["garbage"])
    stages = []
    result = run_pipeline("x", REQS, on_progress=lambda s, m: stages.append(s), run_id="run4", servers=STUBS,
                          app_args=["x"])
    assert result.spec is None and result.plan is None and result.files == [] and result.app_run is None
    assert result.errors and result.errors[0].startswith("requirements:")
    assert "architect" not in result.usage_by_agent and stages[-1] == "done"
    assert (output_dir / "run4" / "result.json").exists()


def test_select_requirements_keeps_preamble_chosen_frs_and_non_fr_sections():
    """Demo mode sends only the chosen FR sections, plus the intro and non-functional section."""
    reduced = select_requirements(REQS, ["fr2"])
    assert "Intro." in reduced and "## FR2 Greet" in reduced and "offline" in reduced
    assert "FR1" not in reduced and "add numbers" not in reduced


def test_select_requirements_rejects_unknown_ids_and_unstructured_text():
    """Unknown ids and documents without FR headings fail loudly instead of sending nothing."""
    with pytest.raises(ValueError, match="FR9"):
        select_requirements(REQS, ["FR9"])
    with pytest.raises(ValueError, match="headings"):
        select_requirements("just some text", ["FR1"])


def test_demo_mode_builds_only_the_chosen_features(tmp_path, monkeypatch, output_dir):
    """With fr_subset, features outside it are dropped even if the spec agent returns them."""
    one_module = {"entry_point": "demo/cli.py", "modules": [PLAN["modules"][0]]}
    _script(tmp_path, monkeypatch, architect=[{"text": one_module}])
    result = run_pipeline("A demo app", REQS, run_id="run5", servers=STUBS, fr_subset=["FR1"])
    assert result.fr_subset == ["FR1"] and [f.id for f in result.spec.features] == ["FR1"]
    assert result.test_report.passed == 1 and result.errors == []


def test_run_app_runs_the_generated_cli_on_copied_samples(tmp_path, monkeypatch, output_dir):
    """Samples are copied into the run and the entry point is run with the given arguments."""
    samples = tmp_path / "samples"
    samples.mkdir()
    (samples / "data.txt").write_text("hello world")
    cli = {"path": "demo/cli.py", "content": (
        "import sys\nfrom pathlib import Path\n\n"
        "def main():\n    print(len(Path(sys.argv[1]).read_text().split()), 'words')\n\n"
        "if __name__ == '__main__':\n    main()\n")}
    plan = {"entry_point": "demo/cli.py", "modules": [
        PLAN["modules"][0], {"path": "demo/cli.py", "purpose": "cli", "functions": ["main() -> None"], "features": []}]}
    _script(tmp_path, monkeypatch, architect=[{"text": plan}], coder=[{"text": CALC}, {"text": cli}],
            tester=[{"text": TEST_CALC}])
    result = run_pipeline("A demo app", REQS, run_id="run6", servers=STUBS, samples_dir=samples,
                          app_args=["inputs/samples/data.txt"])
    assert "inputs/samples/data.txt" in result.files
    assert result.app_args == ["inputs/samples/data.txt"]
    assert (result.app_run.exit_code, result.app_run.stdout) == (0, "2 words")


def test_cli_runs_the_pipeline_and_prints_a_summary(tmp_path, monkeypatch, output_dir, capsys):
    """`python -m orchestrator.pipeline` wires files and flags into run_pipeline."""
    _script(tmp_path, monkeypatch)
    import orchestrator.pipeline as pipeline
    monkeypatch.setattr(pipeline, "SERVER_MODULES", {**pipeline.SERVER_MODULES, **STUBS})
    (tmp_path / "d.md").write_text("A demo app")
    (tmp_path / "r.md").write_text(REQS)
    code = main(["--desc", str(tmp_path / "d.md"), "--req", str(tmp_path / "r.md"), "--samples", "", "--run", ""])
    out = capsys.readouterr().out
    assert code == 0
    assert "[requirements]" in out and "tests initial" in out and "TOTAL" in out


def test_run_ids_are_unique_and_valid():
    """Generated run ids are distinct and accepted as folder names."""
    from servers.paths import _RUN_ID
    ids = {new_run_id() for _ in range(20)}
    assert len(ids) == 20 and all(_RUN_ID.match(i) for i in ids)
