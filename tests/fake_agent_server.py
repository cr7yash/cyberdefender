# Author: Yash Srivastava (90811621)
# File: tests/fake_agent_server.py — tiny MCP server that behaves like an agent, for client tests
"""Stand-in agent server used by tests/test_mcp_client.py (``python -m tests.fake_agent_server``)."""
import os

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from common.mcp_client import agent_error
from common.schemas import AgentResult, TraceEvent, Usage

server = MCPServer("fake", log_level="WARNING")


@server.tool()
def answer(x: int) -> AgentResult:
    """Return an AgentResult carrying usage and one nested trace event, like a real agent.

    Args:
        x: number to double.

    Returns:
        AgentResult with result {"doubled": 2x}.
    """
    nested = TraceEvent(caller="fake", server="workspace", tool="write_file", arg_bytes=10)
    return AgentResult(result={"doubled": 2 * x}, usage=Usage(calls=1, prompt_tokens=5, completion_tokens=2),
                       trace=[nested])


@server.tool()
def plain() -> list[str]:
    """Return a non-model value, which MCP wraps as {"result": ...}.

    Returns:
        A fixed list.
    """
    return ["a", "b"]


@server.tool()
def env_value(name: str) -> str:
    """Report an environment variable as the server process sees it.

    Args:
        name: variable name.

    Returns:
        Its value, or "" if unset.
    """
    return os.environ.get(name, "")


@server.tool()
def fail(reason: str) -> str:
    """Always fail with a message the caller should see.

    Args:
        reason: text to put in the error.

    Returns:
        Never returns.
    """
    raise ToolError(f"failed because {reason}")


@server.tool()
def give_up() -> AgentResult:
    """Fail like an agent whose retry was also invalid, reporting the usage it spent.

    Returns:
        Never returns.
    """
    raise agent_error("fake: no valid reply after 2 attempts", Usage(calls=2, prompt_tokens=30, completion_tokens=12))


if __name__ == "__main__":
    server.run()
