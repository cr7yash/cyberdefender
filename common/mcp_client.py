# Author: Yash Srivastava (90811621)
# File: common/mcp_client.py — starts MCP servers over stdio, calls their tools, records the trace
"""The one MCP client used by the orchestrator and by tool-using agents.

Example (inside an async function)::

    async with MCPClient(["workspace", "test_runner"], caller="debugger") as mcp:
        artifact = await mcp.call("workspace", "read_file", {"run_id": rid, "path": "a.py"})
        report = await mcp.call("test_runner", "run_pytest", {"run_id": rid})
    # mcp.trace now holds both calls; an agent returns mcp.trace.events in AgentResult.trace

Each server runs as its own process (``python -m <module>``, started from the repo root) and talks
MCP over stdin/stdout. Every call becomes a :class:`~common.schemas.TraceEvent`. When a tool
returns an AgentResult, its usage is copied onto the event and the agent's own trace is merged in.

This uses the mcp 2.x SDK: servers are ``mcp.server.mcpserver.MCPServer`` (FastMCP's new name),
and a tool reports an error the caller should see by raising ``ToolError``.
"""
from __future__ import annotations

import json
import os
import sys
import time
from contextlib import AsyncExitStack
from typing import Any

from mcp import Client
from mcp.client.stdio import StdioServerParameters

from common.config import REPO_ROOT
from common.schemas import TraceEvent, Usage
from common.trace import Trace

# Short server name -> module run with `python -m`. Short names are the rule (AGENTS.md).
SERVER_MODULES: dict[str, str] = {
    "workspace": "servers.workspace_server",
    "test_runner": "servers.test_runner_server",
    "requirements": "agents.requirements_agent",
    "architect": "agents.architect_agent",
    "coder": "agents.coder_agent",
    "tester": "agents.tester_agent",
    "debugger": "agents.debugger_agent",
}

ENV_PREFIX = "AI_CODER_"


class MCPToolError(RuntimeError):
    """Raised when an MCP tool call returns an error result."""


def _server_env() -> dict[str, str]:
    """Collect env vars to pass to server processes.

    The SDK only passes a safe allowlist (HOME, PATH, ...) to servers, so our own settings,
    e.g. ``AI_CODER_FAKE_LLM`` and ``AI_CODER_CACHE_DIR``, are forwarded explicitly.

    Returns:
        Every ``AI_CODER_*`` variable of this process.
    """
    return {k: v for k, v in os.environ.items() if k.startswith(ENV_PREFIX)}


def _unwrap(result: Any) -> Any:
    """Turn a CallToolResult into plain JSON data.

    Args:
        result: the SDK's CallToolResult.

    Returns:
        The structured content (a pydantic return arrives as a dict; other return types arrive
        wrapped as ``{"result": value}`` and are unwrapped), else the JSON-decoded text content,
        else the raw text.
    """
    data = result.structured_content
    if data is not None:
        return data["result"] if isinstance(data, dict) and set(data) == {"result"} else data
    text = "".join(getattr(block, "text", "") for block in result.content)
    try:
        return json.loads(text)
    except ValueError:
        return text


class MCPClient:
    """Async context manager holding one stdio MCP session per server."""

    def __init__(self, servers: list[str] | dict[str, str], caller: str, trace: Trace | None = None):
        """Prepare (but do not start) the sessions.

        Args:
            servers: short server names from SERVER_MODULES, or a name -> module dict.
            caller: who is calling, recorded on every trace event (``orchestrator`` or an agent name).
            trace: trace to record into; a new one is made if omitted.
        """
        self.modules = servers if isinstance(servers, dict) else {name: SERVER_MODULES[name] for name in servers}
        self.caller = caller
        self.trace = trace if trace is not None else Trace()
        self._clients: dict[str, Client] = {}
        self._stack: AsyncExitStack | None = None

    async def __aenter__(self) -> MCPClient:
        """Start every server process and open its MCP session.

        Returns:
            This client, ready for :meth:`call`.
        """
        self._stack = AsyncExitStack()
        try:
            env = _server_env()
            for name, module in self.modules.items():
                params = StdioServerParameters(command=sys.executable, args=["-m", module],
                                               cwd=str(REPO_ROOT), env=env)
                self._clients[name] = await self._stack.enter_async_context(Client(params))
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        """Close every session and stop the server processes.

        Args:
            *exc_info: exception details from the ``async with`` block, if any.
        """
        if self._stack is not None:
            await self._stack.aclose()
        self._clients.clear()

    async def call(self, server: str, tool: str, args: dict[str, Any] | None = None) -> Any:
        """Call one tool and record it in the trace.

        Args:
            server: short name of a started server, e.g. ``workspace``.
            tool: tool name, e.g. ``write_file``.
            args: tool arguments (JSON-serialisable).

        Returns:
            The tool's result as plain JSON data (an AgentResult arrives as a dict).

        Raises:
            KeyError: if the server was not started by this client.
            MCPToolError: if the tool returned an error.
        """
        args = args or {}
        client = self._clients[server]
        arg_bytes = len(json.dumps(args, default=str).encode())
        start = time.perf_counter()
        result = await client.call_tool(tool, args)
        latency_ms = round((time.perf_counter() - start) * 1000, 1)
        event = TraceEvent(caller=self.caller, server=server, tool=tool, arg_bytes=arg_bytes, latency_ms=latency_ms)
        if result.is_error:
            message = "".join(getattr(block, "text", "") for block in result.content) or "tool error"
            event.error = message
            self.trace.add(event)
            raise MCPToolError(f"{server}.{tool}: {message}")
        data = _unwrap(result)
        if isinstance(data, dict) and isinstance(data.get("usage"), dict):
            event.usage = Usage.model_validate(data["usage"])
            self.trace.extend([TraceEvent.model_validate(e) for e in data.get("trace") or []])
        self.trace.add(event)
        return data
