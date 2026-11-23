# Author: Praharsha Nelaturi (94725656)
# File: tests/test_architect_agent.py — tests for the architect agent (plan rules, cleanup, retry, MCP tool)
"""Tests for agents/architect_agent.py with FakeLLM. No Ollama needed."""
import asyncio
import json

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agents.architect_agent import _spec_prompt, build_plan, package_name
from common.llm_client import FAKE_ENV
from common.mcp_client import MCPClient, MCPToolError
from common.schemas import ArchitecturePlan, Spec

SPEC = Spec.model_validate({"app_name": "Demo", "summary": "Adds and greets.", "constraints": ["offline"],
                            "features": [
                                {"id": "FR1", "name": "Add", "acceptance_criteria": [
                                    {"id": "FR1-AC1", "text": "add(2, 2) returns 4."}]},
                                {"id": "FR2", "name": "Greet", "description": "Says hi.", "acceptance_criteria": [
                                    {"id": "FR2-AC1", "text": 'greet("Ann") returns "Hi Ann".'}]}]})
PLAN = {"entry_point": "demo/cli.py", "modules": [
    {"path": "demo/calc.py", "purpose": "math", "functions": ["add(a: int, b: int) -> int"], "features": ["FR1"]},
    {"path": "demo/greet.py", "purpose": "greeting", "functions": ["greet(name: str) -> str"], "features": ["FR2"]},
    {"path": "demo/cli.py", "purpose": "CLI", "functions": ["main(argv: list[str] | None = None) -> int"],
     "features": ["FR1", "FR2"]}]}


def _with(**changes):
    """Copy PLAN with some top-level keys replaced.

    Args:
        **changes: keys to replace.

    Returns:
        A new plan dict.
    """
    return {**json.loads(json.dumps(PLAN)), **changes}


def test_valid_plan_takes_one_call(fake_llm):
    """A plan that follows every rule comes back as is, from one call."""
    fake = fake_llm({"architect": [{"text": PLAN}]})
    plan, usage = build_plan(SPEC)
    assert plan == ArchitecturePlan.model_validate(PLAN)
    assert usage.calls == 1
    assert fake.requests[0]["json_mode"] is True


def test_prompt_is_compact_text_with_every_criterion(fake_llm):
    """The user prompt lists each feature and criterion as text, not the spec's JSON."""
    prompt = _spec_prompt(SPEC)
    assert "FR1-AC1: add(2, 2) returns 4." in prompt and "FR2 Greet: Says hi." in prompt
    assert "{" not in prompt


def test_signatures_and_paths_are_cleaned(fake_llm):
    """`def` prefixes, trailing colons, `./` paths and lowercase feature ids are normalised."""
    messy = _with(entry_point="./demo/cli.py")
    messy["modules"][0]["functions"] = ["def add(a: int, b: int) -> int:"]
    messy["modules"][0]["path"] = "./demo/calc.py"
    messy["modules"][1]["features"] = ["fr2"]
    fake_llm({"architect": [{"text": messy}]})
    plan, _ = build_plan(SPEC)
    assert plan.entry_point == "demo/cli.py"
    assert plan.modules[0].path == "demo/calc.py"
    assert plan.modules[0].functions == ["add(a: int, b: int) -> int"]
    assert plan.modules[1].features == ["FR2"]


@pytest.mark.parametrize("bad, reason", [
    (_with(modules=[PLAN["modules"][0], {**PLAN["modules"][2], "features": ["FR1"]}]), "['FR2'] are not assigned"),
    (_with(modules=PLAN["modules"] + [{"path": "tests/test_calc.py", "purpose": "t", "functions": ["x() -> None"]}]),
     "do not plan test files"),
    (_with(modules=PLAN["modules"] + [{"path": f"demo/m{i}.py", "purpose": "p", "functions": ["f() -> None"]}
                                      for i in range(10)]), "use 1 to 12"),
    (_with(modules=PLAN["modules"] + [{"path": "../evil.py", "purpose": "p", "functions": ["f() -> None"]}]),
     "relative path inside the package"),
    (_with(modules=PLAN["modules"] + [{"path": "demo/x.py", "purpose": "p", "functions": ["f() -> None"],
                                       "features": ["FR9"]}]), "unknown feature ids ['FR9']"),
])
def test_rule_breaking_plan_is_retried_with_the_reason(fake_llm, bad, reason):
    """A plan that breaks a rule is sent back once with the reason; the fixed plan is used."""
    fake = fake_llm({"architect": [{"text": bad}, {"text": PLAN}]})
    plan, usage = build_plan(SPEC)
    assert usage.calls == 2
    assert plan.entry_point == "demo/cli.py"
    assert reason in fake.requests[1]["messages"][-1]["content"]


def test_plan_that_stays_broken_raises_tool_error(fake_llm):
    """Two broken plans end the tool with a ToolError that names the rule."""
    fake_llm({"architect": [{"text": _with(modules=[PLAN["modules"][0], {**PLAN["modules"][2], "features": []}])}]})
    with pytest.raises(ToolError, match=r"features \['FR2'\] are not assigned"):
        build_plan(SPEC)


def test_spec_without_features_is_rejected_without_a_call(fake_llm):
    """There is nothing to plan for an empty spec, so no LLM call is made."""
    fake = fake_llm({"architect": [{"text": PLAN}]})
    with pytest.raises(ToolError, match="no features"):
        build_plan(Spec(app_name="Empty"))
    assert fake.requests == []


def _call_design(tmp_path, monkeypatch, spec_json):
    """Start the architect MCP server with a scripted LLM and call design once.

    Args:
        tmp_path: pytest temp folder.
        monkeypatch: pytest env patcher.
        spec_json: argument for the tool.

    Returns:
        The tool's result data.
    """
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"architect": [{"text": PLAN}]}))
    monkeypatch.setenv(FAKE_ENV, str(script))

    async def call():
        """Call design over MCP.

        Returns:
            The tool's result data.
        """
        async with MCPClient(["architect"], caller="orchestrator") as mcp:
            return await mcp.call("architect", "design", {"spec_json": spec_json, "use_cache": False})
    return asyncio.run(call())


def test_design_tool_over_mcp(tmp_path, monkeypatch):
    """The real MCP server returns an AgentResult with the plan and one call of usage."""
    data = _call_design(tmp_path, monkeypatch, SPEC.model_dump_json())
    assert ArchitecturePlan.model_validate(data["result"]).entry_point == "demo/cli.py"
    assert data["usage"]["calls"] == 1 and data["trace"] == []


def test_design_tool_reports_bad_spec_json(tmp_path, monkeypatch):
    """Invalid spec_json reaches the orchestrator as a tool error with a readable message."""
    with pytest.raises(MCPToolError, match="not a valid Spec"):
        _call_design(tmp_path, monkeypatch, '{"features": "nope"}')


def test_prompt_uses_the_real_package_name_and_no_placeholder_file(fake_llm):
    """The system prompt names the real package and has no example file name the model could copy."""
    fake = fake_llm({"architect": [{"text": PLAN}]})
    build_plan(SPEC)
    system = fake.requests[0]["messages"][0]["content"]
    assert "package named demo" in system and '"demo/<module>.py"' in system and '"demo/cli.py"' in system
    assert "pkg/" not in system and "name.py" not in system
    assert package_name(Spec(app_name="Cyber Defender!")) == "cyber_defender"
    assert package_name(Spec(app_name="2fast")) == "app"


def test_an_eleven_module_plan_is_accepted(fake_llm):
    """A plan with one module per FR plus a CLI (as the real model makes for CyberDefender) is valid."""
    features = [{"id": f"FR{i}", "name": f"F{i}", "acceptance_criteria": [{"id": f"FR{i}-AC1", "text": "x"}]}
                for i in range(1, 11)]
    spec = Spec.model_validate({"app_name": "Demo", "features": features})
    modules = [{"path": f"demo/m{i}.py", "purpose": "p", "functions": ["f() -> None"], "features": [f"FR{i}"]}
               for i in range(1, 11)]
    modules.append({"path": "demo/cli.py", "purpose": "CLI", "functions": ["main(argv: list[str] | None = None) -> int"]})
    fake_llm({"architect": [{"text": {"entry_point": "demo/cli.py", "modules": modules}}]})
    plan, usage = build_plan(spec)
    assert len(plan.modules) == 11 and usage.calls == 1


@pytest.mark.parametrize("reply, entry, cli_functions", [
    # entry point names a file that is not planned, but the CLI module with main() is there
    (_with(entry_point="pkg/cli.py"), "demo/cli.py", ["main(argv: list[str] | None = None) -> int"]),
    # entry point missing altogether
    ({"modules": PLAN["modules"]}, "demo/cli.py", ["main(argv: list[str] | None = None) -> int"]),
    # no module has main(): a demo/cli.py module is added
    (_with(entry_point="demo/main.py", modules=PLAN["modules"][:2]), "demo/cli.py",
     ["main(argv: list[str] | None = None) -> int"]),
    # demo/cli.py is planned without main(): main() is added to it
    (_with(modules=PLAN["modules"][:2] + [{**PLAN["modules"][2], "functions": ["run() -> None"]}]), "demo/cli.py",
     ["run() -> None", "main(argv: list[str] | None = None) -> int"]),
])
def test_entry_point_is_repaired_without_a_retry(fake_llm, reply, entry, cli_functions):
    """Entry-point mistakes the real model makes are fixed in code, so one call is enough."""
    fake_llm({"architect": [{"text": reply}]})
    plan, usage = build_plan(SPEC)
    assert usage.calls == 1 and plan.entry_point == entry
    cli = next(m for m in plan.modules if m.path == entry)
    assert cli.functions == cli_functions


def test_module_with_main_becomes_the_entry_point(fake_llm):
    """If main() lives in another module (not cli.py), that module is the entry point."""
    modules = [PLAN["modules"][0], {**PLAN["modules"][1], "functions": [
        "greet(name: str) -> str", "main(argv: list[str] | None = None) -> int"], "features": ["FR2"]}]
    fake_llm({"architect": [{"text": {"entry_point": "demo/cli.py", "modules": modules}}]})
    plan, _ = build_plan(SPEC)
    assert plan.entry_point == "demo/greet.py" and len(plan.modules) == 2


DICT_PLAN_MODULES = [
    {"path": "demo/calc.py", "purpose": "math", "functions": ["add(a: int, b: int) -> int"], "features": ["FR1"]},
    {"path": "demo/greet.py", "purpose": "greeting", "functions": ["greet(person: dict) -> str"],
     "features": ["FR2"]},
    PLAN["modules"][2]]


def test_dict_signatures_without_records_are_retried(fake_llm):
    """A plan that passes dicts must name their keys; the retry says so, and the records are kept."""
    no_records = _with(modules=DICT_PLAN_MODULES)
    fixed = _with(modules=DICT_PLAN_MODULES, records={" person ": " dict: name (str) ", "": "x"})
    fake = fake_llm({"architect": [{"text": no_records}, {"text": fixed}]})
    plan, usage = build_plan(SPEC)
    assert usage.calls == 2 and plan.records == {"person": "dict: name (str)"}
    assert "signatures pass dicts but records is empty" in fake.requests[1]["messages"][-1]["content"]


def test_prompt_asks_for_records(fake_llm):
    """The system prompt shows the records field and says the keys come from the criteria."""
    fake = fake_llm({"architect": [{"text": PLAN}]})
    plan, _ = build_plan(SPEC)
    system = fake.requests[0]["messages"][0]["content"]
    assert '"records": {"<record>": "dict: <key> (<type>), ..."}' in system
    assert "field names and values the acceptance criteria give" in system
    assert plan.records == {}
