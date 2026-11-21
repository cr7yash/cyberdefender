# Author: Yash Srivastava (90811621)
# File: tests/test_pipeline.py — end-to-end pipeline tests with stub agents and FakeLLM
"""Tests for orchestrator/pipeline.py: real MCP processes, scripted LLM replies, no Ollama."""
import json

from common.llm_client import FAKE_ENV
from common.schemas import RunResult
from orchestrator.pipeline import new_run_id, run_pipeline

STUBS = {name: "tests.stub_agents" for name in ["requirements", "architect", "coder", "tester"]}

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
TEST_CALC = {"path": "tests/test_calc.py",
             "content": "from demo.calc import add\n\ndef test_fr1_ac1_add():\n    assert add(2, 2) == 4\n"}
TEST_GREET = {"path": "tests/test_greet.py",
              "content": "from demo.greet import greet\n\ndef test_fr2_ac1_greet():\n    assert greet('Ann') == 'Hi Ann'\n"}


def _script(tmp_path, monkeypatch, **overrides):
    """Write a FakeLLM script for all stub agents and point every process at it.

    Args:
        tmp_path: pytest temp folder.
        monkeypatch: pytest env patcher.
        **overrides: agent name -> replacement reply list.
    """
    script = {"requirements": [{"text": SPEC}], "architect": [{"text": PLAN}],
              "coder": [{"text": CALC}, {"text": GREET}], "tester": [{"text": TEST_CALC}, {"text": TEST_GREET}]}
    script.update(overrides)
    path = tmp_path / "script.json"
    path.write_text(json.dumps(script))
    monkeypatch.setenv(FAKE_ENV, str(path))


def test_full_run_generates_files_runs_tests_and_reports_usage(tmp_path, monkeypatch, output_dir):
    """Happy path: two modules + tests written by agents, pytest run, usage/trace/zip/result saved."""
    _script(tmp_path, monkeypatch)
    stages = []
    result = run_pipeline("A demo app", "FR1, FR2", on_progress=lambda s, m: stages.append(s),
                          run_id="run1", servers=STUBS)

    assert result.errors == []
    assert result.spec.app_name == "Demo" and len(result.plan.modules) == 2
    assert {"demo/calc.py", "demo/greet.py", "tests/test_calc.py", "tests/test_greet.py"} <= set(result.files)
    assert (result.test_report.passed, result.test_report.failed) == (1, 1)
    assert result.test_report.failures[0].test == "tests/test_greet.py::test_fr2_ac1_greet"

    calls = {agent: u.calls for agent, u in result.usage_by_agent.items()}
    assert calls == {"requirements": 1, "architect": 1, "coder": 2, "tester": 2}
    assert result.totals.calls == 6 and result.totals.total_tokens > 0

    # agents' own workspace writes are merged into the run trace, attributed to them
    writes = [(e.caller, e.server, e.tool) for e in result.trace if e.tool == "write_file"]
    assert writes == [("coder", "workspace", "write_file"), ("tester", "workspace", "write_file")] * 2
    assert result.calls_by_server["coder"] == 2 and result.calls_by_server["test_runner"] == 1

    assert stages[0] == "start" and stages[-1] == "done"
    assert {"requirements", "architect", "coder", "tester", "tests", "package"} <= set(stages)
    run = output_dir / "run1"
    assert json.loads((run / "usage.json").read_text())["totals"]["calls"] == 6
    assert len(json.loads((run / "trace.json").read_text())["events"]) == len(result.trace)
    assert RunResult.model_validate_json((run / "result.json").read_text()).run_id == "run1"
    assert result.zip_path.endswith("run1.zip")
    assert set(result.stage_seconds) >= {"requirements", "architect", "coder", "tester", "tests"}


class _RecordingMCP:
    """In-process stand-in for MCPClient that records calls and returns canned agent results."""

    def __init__(self):
        """Start with no recorded calls."""
        self.calls = []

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
        canned = {"analyze": SPEC, "design": PLAN, "write_module": CALC, "write_tests": TEST_CALC}
        if tool in canned:
            return {"result": canned[tool], "usage": {"calls": 1}}
        return {"passed": 1}


def test_each_coder_and_tester_gets_only_its_slice_and_every_signature():
    """Per-module context (token-efficiency rule): own features/criteria only, all signatures."""
    import asyncio
    from orchestrator.pipeline import _Run, _steps

    mcp = _RecordingMCP()
    asyncio.run(_steps(_Run("r", None, use_cache=False), mcp, "d", "r"))
    coder_args = [a for s, t, a in mcp.calls if t == "write_module"]
    tester_args = [a for s, t, a in mcp.calls if t == "write_tests"]
    assert [[f["id"] for f in json.loads(a["spec_slice_json"])] for a in coder_args] == [["FR1"], ["FR2"]]
    assert [[c["id"] for c in json.loads(a["acceptance_criteria_json"])] for a in tester_args] == [["FR1-AC1"], ["FR2-AC1"]]
    every = [{"path": m["path"], "functions": m["functions"]} for m in PLAN["modules"]]
    assert all(json.loads(a["interfaces_json"]) == every for a in coder_args)
    assert all(a["use_cache"] is False for s, t, a in mcp.calls if s in STUBS)


def test_failed_module_is_recorded_and_the_run_continues(tmp_path, monkeypatch, output_dir):
    """A coder returning garbage for one module is an error entry; other modules and tests still run."""
    _script(tmp_path, monkeypatch, coder=[{"text": CALC}, "not json at all"])
    result = run_pipeline("A demo app", "FR1, FR2", run_id="run3", servers=STUBS)
    assert len(result.errors) == 1 and result.errors[0].startswith("coder:")
    assert "demo/calc.py" in result.files and "demo/greet.py" not in result.files
    assert result.usage_by_agent["coder"].calls == 1  # the failed call's usage never came back
    assert result.test_report.errors >= 1  # tests/test_greet.py cannot import demo.greet


def test_failed_requirements_step_stops_early_but_still_reports(tmp_path, monkeypatch, output_dir):
    """If the spec step fails there is nothing to build; the run returns cleanly with the error."""
    _script(tmp_path, monkeypatch, requirements=["garbage"])
    stages = []
    result = run_pipeline("x", "y", on_progress=lambda s, m: stages.append(s), run_id="run4", servers=STUBS)
    assert result.spec is None and result.plan is None and result.files == []
    assert result.errors and result.errors[0].startswith("requirements:")
    assert "architect" not in result.usage_by_agent and stages[-1] == "done"
    assert (output_dir / "run4" / "result.json").exists()


def test_run_ids_are_unique_and_valid():
    """Generated run ids are distinct and accepted as folder names."""
    from servers.paths import _RUN_ID
    ids = {new_run_id() for _ in range(20)}
    assert len(ids) == 20 and all(_RUN_ID.match(i) for i in ids)
