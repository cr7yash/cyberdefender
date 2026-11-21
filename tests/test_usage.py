# Author: Yash Srivastava (90811621)
# File: tests/test_usage.py — tests for the per-run usage tracker
"""Tests for common/usage.py."""
import json

from common.schemas import Usage
from common.usage import UsageTracker


def test_tracker_sums_per_agent_and_in_total():
    """Repeated adds for one agent accumulate; totals sum every agent."""
    tracker = UsageTracker()
    tracker.add("coder", Usage(calls=1, prompt_tokens=100, completion_tokens=50))
    tracker.add("coder", Usage(calls=1, prompt_tokens=80, completion_tokens=40))
    tracker.add("tester", Usage(cache_hits=1))
    assert tracker.by_agent()["coder"] == Usage(calls=2, prompt_tokens=180, completion_tokens=90)
    assert list(tracker.by_agent()) == ["coder", "tester"]
    assert tracker.totals() == Usage(calls=2, prompt_tokens=180, completion_tokens=90, cache_hits=1)


def test_tracker_writes_usage_json(tmp_path):
    """usage.json holds per-agent usage and totals, including total_tokens."""
    tracker = UsageTracker()
    tracker.add("requirements", Usage(calls=2, prompt_tokens=10, completion_tokens=5))
    path = tracker.write(tmp_path / "run1" / "usage.json")
    data = json.loads(path.read_text())
    assert data["by_agent"]["requirements"]["calls"] == 2
    assert data["totals"]["total_tokens"] == 15


def test_empty_tracker_reports_zero():
    """A run with no LLM calls reports zero totals."""
    assert UsageTracker().to_dict() == {"by_agent": {}, "totals": Usage().model_dump()}
