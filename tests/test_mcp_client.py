# Author: Yash Srivastava (90811621)
# File: tests/test_mcp_client.py — tests for the stdio MCP client and the trace
"""Tests for common/mcp_client.py and common/trace.py, against a real stdio server process."""
import asyncio
import json

import pytest

from common.mcp_client import MCPClient, MCPToolError
from common.schemas import TraceEvent, Usage
from common.trace import Trace

FAKE = {"fake": "tests.fake_agent_server"}


def test_agent_result_usage_and_nested_trace_are_recorded():
    """An AgentResult comes back as a dict; its usage lands on the event and its trace is merged."""
    async def scenario():
        """Call the fake agent once and return the client."""
        async with MCPClient(FAKE, caller="orchestrator") as mcp:
            data = await mcp.call("fake", "answer", {"x": 21})
        return mcp, data

    mcp, data = asyncio.run(scenario())
    assert data["result"] == {"doubled": 42}
    nested, outer = mcp.trace.events
    assert (nested.caller, nested.server, nested.tool) == ("fake", "workspace", "write_file")
    assert (outer.caller, outer.server, outer.tool) == ("orchestrator", "fake", "answer")
    assert outer.usage == Usage(calls=1, prompt_tokens=5, completion_tokens=2)
    assert outer.arg_bytes == len(json.dumps({"x": 21})) and outer.latency_ms >= 0


def test_plain_results_are_unwrapped_and_env_is_forwarded(monkeypatch):
    """Non-model returns arrive unwrapped; AI_CODER_* vars reach the server, others do not."""
    monkeypatch.setenv("AI_CODER_PROBE", "forwarded")
    monkeypatch.setenv("UNRELATED_PROBE", "secret")

    async def scenario():
        """Call the plain and env tools."""
        async with MCPClient(FAKE, caller="tester") as mcp:
            return (await mcp.call("fake", "plain"),
                    await mcp.call("fake", "env_value", {"name": "AI_CODER_PROBE"}),
                    await mcp.call("fake", "env_value", {"name": "UNRELATED_PROBE"}))

    assert asyncio.run(scenario()) == (["a", "b"], "forwarded", "")


def test_tool_error_raises_and_is_traced():
    """A ToolError becomes MCPToolError with the server's message, and the event records it."""
    async def scenario():
        """Call the failing tool; return the client and the raised error."""
        async with MCPClient(FAKE, caller="debugger") as mcp:
            with pytest.raises(MCPToolError) as err:
                await mcp.call("fake", "fail", {"reason": "bad path"})
        return mcp, err.value

    mcp, error = asyncio.run(scenario())
    assert "failed because bad path" in str(error)
    assert mcp.trace.events[0].error and "bad path" in mcp.trace.events[0].error


def test_agent_error_usage_is_counted_and_stripped_from_the_message():
    """Usage sent with agent_error() reaches the caller and the trace; the message stays readable."""
    async def scenario():
        """Call the giving-up tool; return the client and the raised error."""
        async with MCPClient(FAKE, caller="orchestrator") as mcp:
            with pytest.raises(MCPToolError) as err:
                await mcp.call("fake", "give_up", {})
        return mcp, err.value

    mcp, error = asyncio.run(scenario())
    assert str(error).endswith("fake: no valid reply after 2 attempts")  # SDK adds "Error executing tool ..."
    assert error.usage == Usage(calls=2, prompt_tokens=30, completion_tokens=12)
    (event,) = mcp.trace.events
    assert event.usage == error.usage and "[usage" not in event.error


def test_trace_counts_calls_per_server_and_writes_json(tmp_path):
    """calls_by_server counts events; write() stores events and counts."""
    trace = Trace()
    trace.add(TraceEvent(caller="orchestrator", server="coder", tool="write_module"))
    trace.extend([TraceEvent(caller="coder", server="workspace", tool="write_file")] * 2)
    assert trace.calls_by_server() == {"coder": 1, "workspace": 2}
    data = json.loads(trace.write(tmp_path / "trace.json").read_text())
    assert len(data["events"]) == 3 and data["calls_by_server"]["workspace"] == 2
