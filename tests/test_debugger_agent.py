# Author: Praharsha Nelaturi (94725656)
# File: tests/test_debugger_agent.py — tests for the debugger's tool loop with scripted tool calls
"""Tests for agents/debugger_agent.py: FakeLLM scripts the tool calls, the tool servers are real."""
import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agents.codegen import HEADER
import agents.debugger_agent as debugger
from agents.debugger_agent import (CUT_OFF_HINT, json_problem, keep_header, repair, text_tool_calls,
                                    was_cut_off)
from common.llm_client import FAKE_ENV, LLMError
from common.mcp_client import MCPClient, _split_usage
from common.schemas import DebugResult, TestFailure, Usage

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


CUT_OFF_CALL = ('{"name": "write_file", "parameters": {"path": "demo/greet.py", "content": '
                '"def greet(name):\\n    \\"\\"\\"Greet someone.\\"\\"\\"\\n    return \'Hi')


def test_replace_in_file_makes_a_small_fix(fake_llm, run_folder):
    """A one-line edit fixes the module, keeps the rest of the file, and the tests pass."""
    fake_llm({"debugger": [_call("replace_in_file", path=MODULE, old="'Hello ' + name", new="'Hi ' + name"),
                           _call("run_pytest")]})
    result, usage, trace = _repair()
    assert result.tests_pass is True and usage.calls == 2
    saved = (run_folder / MODULE).read_text()
    assert saved == BUGGY.replace("'Hello ' + name", "'Hi ' + name")
    assert ("workspace", "write_file") in [(e.server, e.tool) for e in trace]


def test_replace_in_file_refuses_missing_or_repeated_text(fake_llm, run_folder):
    """Text that is not in the file, or appears twice, is refused with a reason; nothing is written."""
    fake = fake_llm({"debugger": [_call("replace_in_file", path=MODULE, old="return 'Bye'", new="x"),
                                  _call("replace_in_file", path=TEST, old="greet", new="hello"), "done"]})
    result, _, _ = _repair()
    assert result.changed_files == [] and (run_folder / MODULE).read_text() == BUGGY
    replies = [m["content"] for m in fake.requests[2]["messages"] if m["role"] == "tool"]
    assert replies[0].startswith("error: not changed, the old text was not found")
    assert f"appears {TEST_CODE.count('greet')} times" in replies[1]


@pytest.fixture
def tiny_cap(monkeypatch):
    """Make the debugger's token cap so small that FakeLLM's CUT_OFF_CALL reaches it."""
    monkeypatch.setattr(debugger, "max_tokens_for", lambda agent: 10)


def test_cut_off_tool_call_gets_a_hint_and_the_loop_goes_on(fake_llm, run_folder, tiny_cap):
    """Yash's case: a whole-file call cut off at the cap is answered with a hint, and the next edit lands."""
    fake = fake_llm({"debugger": [CUT_OFF_CALL,
                                  _call("replace_in_file", path=MODULE, old="'Hello '", new="'Hi '"),
                                  _call("run_pytest")]})
    result, usage, _ = _repair()
    assert result.tests_pass is True and usage.calls == 3
    second = fake.requests[1]["messages"]
    assert second[-1] == {"role": "user", "content": CUT_OFF_HINT}
    assert second[-2]["content"].endswith("…(cut off)") and len(second[-2]["content"]) < 320


def test_repeated_cut_off_calls_stop_at_the_limit(fake_llm, run_folder, tiny_cap):
    """A model that keeps sending cut-off calls is stopped after max_tool_calls, every step counted."""
    fake_llm({"debugger": [CUT_OFF_CALL]})
    result, usage, _ = _repair(max_tool_calls=3)
    assert result.tests_pass is False and result.changed_files == [] and usage.calls == 3


def test_a_third_file_from_the_traceback_can_be_fixed(fake_llm, run_folder):
    """When the pipeline passes the module where the traceback ends, the debugger may edit it too."""
    (run_folder / "demo" / "words.py").write_text("WORD = 'Hello '\n")
    (run_folder / MODULE).write_text(BUGGY.replace("'Hello ' + name", "WORD + name").replace(
        "def greet", "from demo.words import WORD\n\n\ndef greet"))
    fake_llm({"debugger": [_call("replace_in_file", path="demo/words.py", old="'Hello '", new="'Hi '"),
                           _call("run_pytest")]})
    result, _, _ = asyncio.run(repair("run1", FAILURES, [TEST, MODULE, "demo/words.py"], use_cache=False))
    assert result.tests_pass is True and [f.path for f in result.changed_files] == ["demo/words.py"]


# Run 3: llama3.1:8b wrote a correct whole-file fix but escaped ' as \' (invalid in JSON).
ESCAPED_QUOTE_CALL = ('{"name": "write_file", "parameters": {"path": "demo/greet.py", "content": '
                      '"def greet(name):\\n    \\"\\"\\"Greet someone.\\"\\"\\"\\n    return \\\'Hi \\\' + name\\n"}}')


def test_a_single_quote_escaped_with_a_backslash_is_accepted(fake_llm, run_folder):
    """Run 3's whole-file fix with \\' in it is parsed and written, and the tests pass."""
    assert "\\'" in ESCAPED_QUOTE_CALL
    fake_llm({"debugger": [ESCAPED_QUOTE_CALL, _call("run_pytest")]})
    result, _, _ = _repair()
    assert result.tests_pass is True
    assert "return 'Hi ' + name" in (run_folder / MODULE).read_text()


def test_broken_json_under_the_cap_is_not_called_cut_off(fake_llm, run_folder):
    """A finished but malformed call gets the parser's error, not the "cut off, no whole files" hint."""
    broken = '{"name": "replace_in_file", "parameters": {"path": "demo/greet.py" "old": "x", "new": "y"}}'
    fake = fake_llm({"debugger": [broken, _call("replace_in_file", path=MODULE, old="'Hello '", new="'Hi '"),
                                  _call("run_pytest")]})
    result, usage, _ = _repair()
    assert result.tests_pass is True and usage.calls == 3
    hint = fake.requests[1]["messages"][-1]["content"]
    assert hint != CUT_OFF_HINT and hint.startswith("Your tool call was not valid JSON (Expecting ',' delimiter")


def test_a_write_that_drops_a_function_is_refused(fake_llm, run_folder):
    """Run 3: a "fix" that kept only one function parsed and was accepted; now it is refused."""
    two = BUGGY + "\n\ndef wave(name):\n    \"\"\"Wave.\"\"\"\n    return 'o/ ' + name\n"
    (run_folder / MODULE).write_text(two)
    fake = fake_llm({"debugger": [_call("write_file", path=MODULE, content=FIXED_BODY), "done"]})
    result, _, _ = _repair()
    assert result.changed_files == [] and (run_folder / MODULE).read_text() == two
    reply = [m["content"] for m in fake.requests[1]["messages"] if m["role"] == "tool"][0]
    assert reply.startswith("error: not written, it removes wave from demo/greet.py")


def test_lenient_json_and_cut_off_helpers():
    """Python escapes and raw newlines parse; the cut-off check uses tokens, or the text on a cache hit."""
    calls = text_tool_calls('{"name": "write_file", "arguments": {"path": "a.py", "content": "r\\d+ it\\\'s\nok"}}')
    assert calls == [{"name": "write_file", "arguments": {"path": "a.py", "content": "r\\d+ it's\nok"}}]
    assert text_tool_calls('{"name": "run_pytest", "arguments": "{}"}') == [{"name": "run_pytest", "arguments": {}}]
    assert json_problem('{"a": 1}') == "" and json_problem("{'a': 1}").startswith("Expecting property name")
    assert was_cut_off('{"name": "w', Usage(calls=1, completion_tokens=2048)) is True
    assert was_cut_off('{"name": "w', Usage(calls=1, completion_tokens=535)) is False
    assert was_cut_off('{"name": "w', Usage(cache_hits=1)) is True
    assert was_cut_off('{"name": "w"}', Usage(cache_hits=1)) is False


def test_an_unreachable_llm_mid_loop_keeps_the_usage_of_earlier_steps(fake_llm, run_folder, monkeypatch):
    """If the LLM fails on step 2, the ToolError still carries step 1's usage (agent_error)."""
    fake_llm({"debugger": [_call("read_file", path=MODULE)]})
    real_chat, steps = debugger.chat, []

    def flaky_chat(*args, **kwargs):
        """Answer the first step, then fail like a stopped Ollama."""
        steps.append(1)
        if len(steps) > 1:
            raise LLMError("connection refused")
        return real_chat(*args, **kwargs)
    monkeypatch.setattr(debugger, "chat", flaky_chat)
    with pytest.raises(ToolError) as caught:
        _repair()
    message, usage = _split_usage(str(caught.value))
    assert message == "debugger: connection refused" and usage.calls == 1


def test_a_write_that_drops_a_used_import_gets_it_back(fake_llm, run_folder):
    """ISSUES.md reproduction (run 4): the fix is written, with the dropped `import re` put back."""
    with_re = BUGGY.replace("def greet", "import re\n\n\ndef greet").replace(
        "return 'Hello ' + name", "return re.sub('^', 'Hello ', name)")
    (run_folder / MODULE).write_text(with_re)
    fixed = "def greet(name):\n    \"\"\"Greet someone.\"\"\"\n    return re.sub('^', 'Hi ', name)\n"
    fake = fake_llm({"debugger": [_call("write_file", path=MODULE, content=fixed), _call("run_pytest")]})
    result, _, _ = _repair()
    assert result.tests_pass is True
    assert "import re\n" in (run_folder / MODULE).read_text()
    reply = [m["content"] for m in fake.requests[1]["messages"] if m["role"] == "tool"][0]
    assert reply.endswith("; put back the imports of re that the edit dropped")
