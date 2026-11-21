# Author: Yash Srivastava (90811621)
# File: tests/test_schemas.py — tests for the shared pydantic models
"""Tests for common/schemas.py."""
from common.schemas import (
    AgentResult,
    ArchitecturePlan,
    Spec,
    TestReport,
    TraceEvent,
    Usage,
)


def test_usage_add_sums_every_field_and_keeps_operands():
    """Usage + Usage sums all four counters and total_tokens follows."""
    a = Usage(calls=1, prompt_tokens=10, completion_tokens=5)
    b = Usage(calls=2, prompt_tokens=3, completion_tokens=4, cache_hits=1)
    s = a + b
    assert (s.calls, s.prompt_tokens, s.completion_tokens, s.cache_hits) == (3, 13, 9, 1)
    assert s.total_tokens == 22
    assert a.calls == 1 and b.calls == 2


def test_usage_sum_starts_from_empty():
    """sum() works with an empty Usage as the start value."""
    total = sum([Usage(calls=1), Usage(calls=2)], Usage())
    assert total.calls == 3


def test_usage_dump_includes_total_and_reloads():
    """total_tokens is in the JSON and is ignored on reload."""
    data = Usage(prompt_tokens=2, completion_tokens=3).model_dump()
    assert data["total_tokens"] == 5
    assert Usage.model_validate(data) == Usage(prompt_tokens=2, completion_tokens=3)


def test_spec_and_plan_parse_llm_style_json():
    """A Spec and an ArchitecturePlan load from plain dicts like an LLM returns."""
    spec = Spec.model_validate({
        "app_name": "CyberDefender",
        "features": [{"id": "FR7", "name": "Password strength",
                      "acceptance_criteria": [{"id": "FR7-AC1", "text": "weak passwords score < 2"}]}],
        "constraints": ["runs offline"],
    })
    assert spec.features[0].acceptance_criteria[0].id == "FR7-AC1"
    plan = ArchitecturePlan.model_validate({
        "modules": [{"path": "cyberdefender/passwords.py", "purpose": "strength checks",
                     "functions": ["def score(pw: str) -> int"], "features": ["FR7"]}],
        "entry_point": "cyberdefender/cli.py",
    })
    assert plan.modules[0].imports == []


def test_agent_result_round_trips_through_json():
    """AgentResult survives model_dump_json / model_validate_json (the MCP wire format)."""
    original = AgentResult(
        result=TestReport(passed=3, failed=1).model_dump(),
        usage=Usage(calls=1, prompt_tokens=7),
        trace=[TraceEvent(caller="debugger", server="workspace", tool="read_file", arg_bytes=40)],
    )
    restored = AgentResult.model_validate_json(original.model_dump_json())
    assert restored == original
    assert TestReport.model_validate(restored.result).failed == 1
