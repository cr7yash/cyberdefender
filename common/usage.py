# Author: Yash Srivastava (90811621)
# File: common/usage.py — adds up LLM usage per agent for one run and writes usage.json
"""Per-run LLM usage tracking.

The orchestrator calls :meth:`UsageTracker.add` with the ``usage`` of every AgentResult it gets
back, then :meth:`UsageTracker.write` puts ``usage.json`` in the run folder for the UI.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from common.schemas import Usage


class UsageTracker:
    """Accumulates :class:`~common.schemas.Usage` per agent."""

    def __init__(self) -> None:
        """Start with no usage recorded."""
        self._by_agent: dict[str, Usage] = {}

    def add(self, agent: str, usage: Usage) -> None:
        """Add one usage record to an agent's running total.

        Args:
            agent: agent name, e.g. ``coder``.
            usage: usage to add (from an AgentResult).
        """
        self._by_agent[agent] = self._by_agent.get(agent, Usage()) + usage

    def by_agent(self) -> dict[str, Usage]:
        """Return each agent's total, in the order agents were first seen.

        Returns:
            A copy of the agent -> Usage mapping.
        """
        return dict(self._by_agent)

    def totals(self) -> Usage:
        """Return the sum over all agents.

        Returns:
            Total Usage for the run.
        """
        return sum(self._by_agent.values(), Usage())

    def to_dict(self) -> dict[str, Any]:
        """Return the report as JSON-ready data.

        Returns:
            ``{"by_agent": {agent: usage}, "totals": usage}``, each usage including ``total_tokens``.
        """
        return {
            "by_agent": {agent: usage.model_dump() for agent, usage in self._by_agent.items()},
            "totals": self.totals().model_dump(),
        }

    def write(self, path: str | Path) -> Path:
        """Write the report as JSON.

        Args:
            path: target file, usually ``output/<run_id>/usage.json``.

        Returns:
            The path written.
        """
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(self.to_dict(), indent=2), encoding="utf-8")
        return target
