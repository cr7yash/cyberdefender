# Author: Yash Srivastava (90811621)
# File: common/trace.py — collects every MCP call of a run and writes trace.json
"""MCP call trace.

:class:`~common.mcp_client.MCPClient` adds one :class:`~common.schemas.TraceEvent` per tool call.
Agents return their own trace in ``AgentResult.trace``; the client that called the agent merges it
in, so the run's trace shows every MCP call in the order the calls finished.
"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from common.schemas import TraceEvent


class Trace:
    """An ordered list of MCP call events."""

    def __init__(self) -> None:
        """Start an empty trace."""
        self.events: list[TraceEvent] = []

    def add(self, event: TraceEvent) -> None:
        """Append one event.

        Args:
            event: the call to record.
        """
        self.events.append(event)

    def extend(self, events: list[TraceEvent]) -> None:
        """Append events recorded elsewhere (e.g. an agent's own tool calls).

        Args:
            events: events in the order they happened.
        """
        self.events.extend(events)

    def calls_by_server(self) -> dict[str, int]:
        """Count MCP tool calls per server.

        Returns:
            server name -> number of calls, in the order servers were first called.
        """
        return dict(Counter(event.server for event in self.events))

    def to_list(self) -> list[dict[str, Any]]:
        """Return the events as JSON-ready dicts.

        Returns:
            One dict per event.
        """
        return [event.model_dump() for event in self.events]

    def write(self, path: str | Path) -> Path:
        """Write the trace as JSON.

        Args:
            path: target file, usually ``output/<run_id>/trace.json``.

        Returns:
            The path written.
        """
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps({"events": self.to_list(), "calls_by_server": self.calls_by_server()},
                                     indent=2), encoding="utf-8")
        return target
