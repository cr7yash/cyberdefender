# Author: Praharsha Nelaturi (94725656)
# File: tests/test_requirements_agent.py — tests for the requirements agent (splitting, per-FR calls, MCP tool)
"""Tests for agents/requirements_agent.py with FakeLLM. No Ollama needed."""
import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agents.requirements_agent import build_spec, split_requirements
from common.config import REPO_ROOT
from common.llm_client import FAKE_ENV
from common.mcp_client import MCPClient, _split_usage
from common.schemas import Spec

REQS = """<!-- Author: someone -->
# Demo requirements

Severities: LOW, HIGH.

## FR1 Add
Adds numbers.
- **FR1-AC1:** add(2, 2) returns 4.
- **FR1-AC2:** add("a", 1) raises TypeError.

## FR2 Greet
- **FR2-AC1:** greet("Ann") returns "Hi Ann", like FR1-AC1 returns a value.

## Non-functional requirements
- **NFR1-AC1:** runs offline.
"""

OVERVIEW = {"app_name": "Demo", "summary": "Adds and greets.", "constraints": ["NFR1-AC1: runs offline."]}
FR1 = {"id": "FR1", "name": "Add", "description": "Adds numbers.", "acceptance_criteria": [
    {"id": "FR1-AC1", "text": "add(2, 2) returns 4."},
    {"id": "FR1-AC2", "text": 'add("a", 1) raises TypeError.'}]}
FR2 = {"id": "FR2", "name": "Greet", "description": "", "acceptance_criteria": [
    {"id": "FR2-AC1", "text": 'greet("Ann") returns "Hi Ann", like FR1-AC1 returns a value.'}]}


def _user_messages(fake):
    """Return the user message of every request the fake received.

    Args:
        fake: the installed FakeLLM.

    Returns:
        The last message content of each request, in order.
    """
    return [r["messages"][-1]["content"] for r in fake.requests]


def test_split_finds_fr_sections_and_keeps_the_rest_general():
    """FR headings become sections; intro and NFRs stay general; HTML comments are dropped."""
    sections = split_requirements(REQS)
    assert list(sections.features) == ["FR1", "FR2"]
    assert sections.features["FR1"].startswith("## FR1 Add") and "FR1-AC2" in sections.features["FR1"]
    assert "FR1" not in sections.features["FR2"].split("\n")[0]
    assert "Non-functional" in sections.general and "NFR1-AC1" in sections.general
    assert "Author" not in sections.general


def test_split_on_the_real_cyberdefender_requirements():
    """The project's own requirements file splits into FR1-FR11."""
    text = (REPO_ROOT / "inputs" / "cyberdefender_requirements.md").read_text(encoding="utf-8")
    sections = split_requirements(text)
    assert list(sections.features) == [f"FR{i}" for i in range(1, 12)]


def test_one_overview_call_plus_one_call_per_fr(fake_llm):
    """The spec is built from 3 calls (overview, FR1, FR2) and keeps criteria word for word."""
    fake = fake_llm({"requirements": [{"text": OVERVIEW}, {"text": FR1}, {"text": FR2}]})
    spec, usage = build_spec("A demo app.", REQS)
    assert usage.calls == 3
    assert spec.app_name == "Demo" and spec.constraints == ["NFR1-AC1: runs offline."]
    assert [f.id for f in spec.features] == ["FR1", "FR2"]
    assert spec.features[0].acceptance_criteria[1].text == 'add("a", 1) raises TypeError.'
    overview, fr1, fr2 = _user_messages(fake)
    assert "A demo app." in overview and "Non-functional" in overview
    assert "## FR1 Add" in fr1 and "Greet" not in fr1
    assert "## FR2 Greet" in fr2 and "Adds numbers" not in fr2
    assert "Severities: LOW, HIGH." in fr2  # shared notes go with every feature


def test_missing_criterion_is_retried(fake_llm):
    """A feature reply that drops FR1-AC2 is rejected once, and the retry's usage counts."""
    short = {**FR1, "acceptance_criteria": FR1["acceptance_criteria"][:1]}
    fake = fake_llm({"requirements": [{"text": OVERVIEW}, {"text": short}, {"text": FR1}, {"text": FR2}]})
    spec, usage = build_spec("A demo app.", REQS)
    assert usage.calls == 4
    assert len(spec.features[0].acceptance_criteria) == 2
    assert "FR1-AC2" in _user_messages(fake)[2]


def test_reference_to_another_frs_criterion_is_not_required(fake_llm):
    """FR2 mentions FR1-AC1, but only FR2's own criteria are required in FR2's reply."""
    fake_llm({"requirements": [{"text": OVERVIEW}, {"text": FR1}, {"text": FR2}]})
    spec, usage = build_spec("A demo app.", REQS)
    assert usage.calls == 3
    assert [ac.id for ac in spec.features[1].acceptance_criteria] == ["FR2-AC1"]


def test_feature_id_comes_from_the_section_heading(fake_llm):
    """If the model renames the feature id, the section's id wins."""
    fake_llm({"requirements": [{"text": OVERVIEW}, {"text": {**FR1, "id": "F1"}}, {"text": FR2}]})
    spec, _ = build_spec("A demo app.", REQS)
    assert spec.features[0].id == "FR1"


def test_feature_that_stays_invalid_raises_tool_error(fake_llm):
    """Two replies without criteria end the tool with a ToolError naming the problem."""
    empty = {**FR1, "acceptance_criteria": []}
    fake_llm({"requirements": [{"text": OVERVIEW}, {"text": empty}]})
    with pytest.raises(ToolError, match="acceptance_criteria is empty"):
        build_spec("A demo app.", REQS)


def test_free_text_requirements_use_one_whole_spec_call(fake_llm):
    """Requirements without FR headings (typed in the UI) are turned into a spec in one call."""
    whole = {**OVERVIEW, "features": [FR1]}
    fake = fake_llm({"requirements": [{"text": whole}]})
    spec, usage = build_spec("A demo app.", "It must add numbers and reject strings.")
    assert usage.calls == 1 and spec.features[0].id == "FR1"
    assert "reject strings" in _user_messages(fake)[0]


def test_analyze_tool_over_mcp(tmp_path, monkeypatch):
    """The real MCP server returns an AgentResult with the Spec and the summed usage."""
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"requirements": [{"text": OVERVIEW}, {"text": FR1}, {"text": FR2}]}))
    monkeypatch.setenv(FAKE_ENV, str(script))

    async def call():
        """Start the agent server and call analyze once.

        Returns:
            The tool's result data.
        """
        async with MCPClient(["requirements"], caller="orchestrator") as mcp:
            return await mcp.call("requirements", "analyze",
                                  {"description": "A demo app.", "requirements": REQS, "use_cache": False})

    data = asyncio.run(call())
    spec = Spec.model_validate(data["result"])
    assert [f.id for f in spec.features] == ["FR1", "FR2"]
    assert data["usage"]["calls"] == 3
    assert data["trace"] == []


def test_criterion_ids_are_upper_cased(fake_llm):
    """A reply with lowercase ids (fr1-ac1) is accepted and stored as FR1-AC1."""
    lower = {**FR1, "acceptance_criteria": [{**ac, "id": ac["id"].lower()} for ac in FR1["acceptance_criteria"]]}
    fake_llm({"requirements": [{"text": OVERVIEW}, {"text": lower}, {"text": FR2}]})
    spec, usage = build_spec("A demo app.", REQS)
    assert [ac.id for ac in spec.features[0].acceptance_criteria] == ["FR1-AC1", "FR1-AC2"]
    assert usage.calls == 3


def test_repeated_criterion_id_is_retried(fake_llm):
    """A reply that uses FR1-AC1 twice is sent back once with the reason."""
    twice = {**FR1, "acceptance_criteria": FR1["acceptance_criteria"] + [FR1["acceptance_criteria"][0]]}
    fake = fake_llm({"requirements": [{"text": OVERVIEW}, {"text": twice}, {"text": FR1}, {"text": FR2}]})
    spec, usage = build_spec("A demo app.", REQS)
    assert usage.calls == 4 and len(spec.features[0].acceptance_criteria) == 2
    assert "['FR1-AC1'] appear more than once" in _user_messages(fake)[2]


def test_a_failed_feature_call_carries_all_usage_so_far(fake_llm):
    """The ToolError carries the overview call and both attempts of the failing FR (agent_error)."""
    empty = {**FR1, "acceptance_criteria": []}
    fake_llm({"requirements": [{"text": OVERVIEW}, {"text": empty}]})
    with pytest.raises(ToolError) as caught:
        build_spec("A demo app.", REQS)
    message, usage = _split_usage(str(caught.value))
    assert usage is not None and usage.calls == 3 and "[usage" not in message
