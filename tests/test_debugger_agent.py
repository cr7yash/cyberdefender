# Author: Praharsha Nelaturi (94725656)
# File: tests/test_debugger_agent.py — tests for the debugger's tool loop with scripted tool calls
"""Tests for agents/debugger_agent.py: FakeLLM scripts the tool calls, the tool servers are real."""
import asyncio
import json

import pytest

from agents.codegen import HEADER
from agents.debugger_agent import keep_header, repair, text_tool_calls
from common.llm_client import FAKE_ENV
from common.mcp_client import MCPClient
from common.schemas import DebugResult, TestFailure

MODULE = "demo/greet.py"
TEST = "tests/test_greet.py"
BUGGY = f"{HEADER}\n# File: {MODULE} — greeting\ndef greet(name):\n    \"\"\"Greet.\"\"\"\n    return 'Hello ' + name\n"
FIXED_BODY = "def greet(name):\n    \"\"\"Greet someone.\"\"\"\n    return 'Hi ' + name\n"
TEST_CODE = (f"{HEADER}\n# File: {TEST} — tests\nfrom demo.greet import greet\n\n\n"
             "def test_fr2_ac1_greet():\n    \"\"\"FR2-AC1: greet('Ann') returns 'Hi Ann'.\"\"\"\n"
             "    assert greet('Ann') == 'Hi Ann'\n")
FAILURES = [TestFailure(test=f"{TEST}::test_fr2_ac1_greet", message="AssertionError: 'Hello Ann' == 'Hi Ann'")]


def _call(name, **arguments):
    """Build one scripted tool-call reply.

    Args:
        name: tool name.
        **arguments: tool arguments.

    Returns:
        A FakeLLM reply dict.
    """
    return {"tool_calls": [{"name": name, "arguments": arguments}]}


@pytest.fixture
def run_folder(output_dir):
    """Create a run with a buggy module and its (correct) test.

    Args:
        output_dir: the temp output root from conftest.

    Returns:
        The run folder.
    """
    root = output_dir / "run1"
    (root / "demo").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / MODULE).write_text(BUGGY)
    (root / TEST).write_text(TEST_CODE)
    return root


def _repair(**kwargs):
    """Run one repair round on run1 for the greet failure.

    Args:
        **kwargs: extra arguments for repair().

    Returns:
        (DebugResult, usage, trace).
    """
    return asyncio.run(repair("run1", FAILURES, [TEST, MODULE], use_cache=False, **kwargs))


def test_fixes_the_module_then_stops_when_tests_pass(fake_llm, run_folder):
    """write_file then run_pytest: the module is fixed, tests pass, and the loop stops."""
    fake = fake_llm({"debugger": [_call("write_file", path=MODULE, content=FIXED_BODY), _call("run_pytest"),
                                  "should not be reached"]})
    result, usage, trace = _repair()
    assert result.tests_pass is True
    assert [f.path for f in result.changed_files] == [MODULE]
    saved = (run_folder / MODULE).read_text()
    assert saved.startswith(f"{HEADER}\n# File: {MODULE} — greeting\n") and "'Hi ' + name" in saved
    assert usage.calls == 2 and len(fake.requests) == 2
    assert [(e.server, e.tool) for e in trace] == [
        ("workspace", "read_file"), ("workspace", "read_file"), ("workspace", "write_file"),
        ("test_runner", "run_pytest")]
    assert all(e.caller == "debugger" for e in trace)
    first_prompt = fake.requests[0]["messages"][1]["content"]
    assert "'Hello Ann' == 'Hi Ann'" in first_prompt and "return 'Hello ' + name" in first_prompt
    assert fake.requests[0]["tools"] and fake.requests[0]["agent_name"] == "debugger"


def test_can_fix_the_test_instead(fake_llm, run_folder):
    """When the test is the wrong one, the model may rewrite the test file."""
    relaxed = TEST_CODE.replace("== 'Hi Ann'", "== 'Hello Ann'")
    fake_llm({"debugger": [_call("write_file", path=TEST, content=relaxed), _call("run_pytest")]})
    result, _, _ = _repair()
    assert result.tests_pass is True and [f.path for f in result.changed_files] == [TEST]
    assert (run_folder / MODULE).read_text() == BUGGY


def test_stops_after_the_tool_call_limit(fake_llm, run_folder):
    """A model that only keeps reading is stopped after max_tool_calls; every step counts."""
    fake = fake_llm({"debugger": [_call("read_file", path=MODULE)]})
    result, usage, trace = _repair(max_tool_calls=3)
    assert result.tests_pass is False and result.changed_files == []
    assert usage.calls == 3 and len(fake.requests) == 3
    assert sum(e.tool == "read_file" for e in trace) == 2 + 3  # 2 preloads + 3 model calls


def test_other_paths_and_broken_code_are_refused(fake_llm, run_folder):
    """Files outside the pair and code that does not parse are refused, and nothing is written."""
    fake = fake_llm({"debugger": [_call("write_file", path="setup.py", content="x = 1"),
                                  _call("write_file", path=MODULE, content="def greet(:\n"), "done"]})
    result, _, _ = _repair()
    assert result.changed_files == [] and (run_folder / MODULE).read_text() == BUGGY
    tool_replies = [m["content"] for m in fake.requests[2]["messages"] if m["role"] == "tool"]
    assert tool_replies[0].startswith("error: only these files")
    assert tool_replies[1].startswith("error: not written, SyntaxError")


def test_runs_the_tests_itself_after_a_write_without_a_run(fake_llm, run_folder):
    """If the model writes and then stops, the agent re-runs the tests to report the result."""
    fake_llm({"debugger": [_call("write_file", path=MODULE, content=FIXED_BODY), "I fixed it."]})
    result, usage, trace = _repair()
    assert result.tests_pass is True and usage.calls == 2
    assert trace[-1].tool == "run_pytest"


def test_tool_call_written_as_text_is_understood(fake_llm, run_folder):
    """A model that writes the call as JSON text (no tool_calls) still gets its tool run."""
    fake_llm({"debugger": [_call("write_file", path=MODULE, content=FIXED_BODY),
                           'Calling: {"name": "run_pytest", "arguments": {}}']})
    result, usage, _ = _repair()
    assert result.tests_pass is True and usage.calls == 2


def test_helpers():
    """Text tool calls are parsed, and rewritten files keep their header without doubling it."""
    assert text_tool_calls('{"name": "read_file", "parameters": {"path": "a.py"}}') == [
        {"name": "read_file", "arguments": {"path": "a.py"}}]
    assert text_tool_calls('{"name": "rm_rf"}') == [] and text_tool_calls("no json") == []
    kept = keep_header(f"{HEADER}\n{FIXED_BODY}", BUGGY)
    assert kept.count(HEADER) == 1 and kept.splitlines()[1] == f"# File: {MODULE} — greeting"


def test_fix_tool_over_mcp(tmp_path, monkeypatch, run_folder):
    """The real MCP server returns a DebugResult with usage and the debugger's own trace."""
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"debugger": [_call("write_file", path=MODULE, content=FIXED_BODY),
                                               _call("run_pytest")]}))
    monkeypatch.setenv(FAKE_ENV, str(script))

    async def call():
        """Call fix over MCP.

        Returns:
            The tool's result data.
        """
        async with MCPClient(["debugger"], caller="orchestrator") as mcp:
            return await mcp.call("debugger", "fix", {
                "run_id": "run1", "failures_json": json.dumps([f.model_dump() for f in FAILURES]),
                "file_paths_json": json.dumps([TEST, MODULE]), "use_cache": False})

    data = asyncio.run(call())
    result = DebugResult.model_validate(data["result"])
    assert result.tests_pass is True and data["usage"]["calls"] == 2
    assert {(e["caller"], e["tool"]) for e in data["trace"]} >= {("debugger", "write_file"), ("debugger", "run_pytest")}
