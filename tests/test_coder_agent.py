# Author: Praharsha Nelaturi (94725656)
# File: tests/test_coder_agent.py — tests for the coder agent (prompt slice, file rules, save through workspace)
"""Tests for agents/coder_agent.py with FakeLLM and the real workspace server. No Ollama needed."""
import asyncio
import json

import pytest

from agents.codegen import HEADER, missing_docstrings
from agents.coder_agent import build_prompt, module_import
from common.llm_client import FAKE_ENV
from common.mcp_client import MCPClient, MCPToolError
from common.schemas import Feature, FileArtifact, ModulePlan

MODULE = ModulePlan(path="demo/calc.py", purpose="math helpers", functions=["add(a: int, b: int) -> int"],
                    features=["FR1"])
FEATURES = [Feature.model_validate({"id": "FR1", "name": "Add", "description": "Adds numbers.",
                                    "acceptance_criteria": [{"id": "FR1-AC1", "text": "add(2, 2) returns 4."}]})]
INTERFACES = [{"path": "demo/calc.py", "functions": ["add(a: int, b: int) -> int"]},
              {"path": "demo/greet.py", "functions": ["greet(name: str) -> str"]}]
GOOD = "def add(a, b):\n    return a + b\n"


def _run_tool(tmp_path, monkeypatch, replies, module=MODULE):
    """Start the coder MCP server with scripted replies and call write_module once.

    Args:
        tmp_path: pytest temp folder.
        monkeypatch: pytest env patcher.
        replies: FakeLLM replies for the coder.
        module: the module plan to send.

    Returns:
        The tool's result data.
    """
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"coder": replies}))
    monkeypatch.setenv(FAKE_ENV, str(script))

    async def call():
        """Call write_module over MCP.

        Returns:
            The tool's result data.
        """
        async with MCPClient(["coder"], caller="orchestrator") as mcp:
            return await mcp.call("coder", "write_module", {
                "run_id": "run1", "module_plan_json": module.model_dump_json(),
                "spec_slice_json": json.dumps([f.model_dump() for f in FEATURES]),
                "interfaces_json": json.dumps(INTERFACES), "use_cache": False})
    return asyncio.run(call())


def test_prompt_has_the_plan_criteria_and_only_other_signatures():
    """The prompt carries this module's plan and criteria, plus other modules' signatures only."""
    prompt = build_prompt(MODULE, FEATURES, INTERFACES, entry_point=False)
    assert "Module: demo/calc.py (import as demo.calc)" in prompt
    assert "- add(a: int, b: int) -> int" in prompt
    assert "FR1-AC1: add(2, 2) returns 4." in prompt
    assert "demo.greet: greet(name: str) -> str" in prompt
    assert "demo.calc:" not in prompt
    assert "CLI entry point" not in prompt
    assert module_import("pkg/sub/cli.py") == "pkg.sub.cli"


def test_write_module_saves_a_file_that_follows_the_rules(tmp_path, monkeypatch, output_dir):
    """The fenced reply is cleaned, gets the header and docstrings, and is saved through workspace."""
    data = _run_tool(tmp_path, monkeypatch, [f"Sure!\n```python\n{GOOD}```"])
    artifact = FileArtifact.model_validate(data["result"])
    saved = (output_dir / "run1" / "demo" / "calc.py").read_text()
    assert saved == artifact.content
    assert saved.startswith(f"{HEADER}\n# File: demo/calc.py — math helpers\n")
    assert missing_docstrings(saved) == [] and "return a + b" in saved
    assert data["usage"]["calls"] == 1
    assert [(e["caller"], e["server"], e["tool"]) for e in data["trace"]] == [("coder", "workspace", "write_file")]


def test_missing_planned_function_is_retried(tmp_path, monkeypatch, output_dir):
    """A file without the planned add() is sent back once; the second reply is saved."""
    data = _run_tool(tmp_path, monkeypatch, ["def plus(a, b):\n    return a + b\n", GOOD])
    assert data["usage"]["calls"] == 2
    assert "def add(a, b):" in (output_dir / "run1" / "demo" / "calc.py").read_text()


def test_invalid_arguments_are_reported(tmp_path, monkeypatch):
    """A module plan that is not valid JSON reaches the orchestrator as a readable tool error."""
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"coder": [GOOD]}))
    monkeypatch.setenv(FAKE_ENV, str(script))

    async def call():
        """Call write_module with a broken module plan.

        Returns:
            Never; the call raises.
        """
        async with MCPClient(["coder"], caller="orchestrator") as mcp:
            return await mcp.call("coder", "write_module", {
                "run_id": "run1", "module_plan_json": "{", "spec_slice_json": "[]", "interfaces_json": "[]"})

    with pytest.raises(MCPToolError, match="coder: invalid arguments"):
        asyncio.run(call())


def test_path_outside_the_run_is_rejected(tmp_path, monkeypatch):
    """The workspace refuses '..' paths, and the coder passes that refusal on."""
    evil = MODULE.model_copy(update={"path": "../evil.py"})
    with pytest.raises(MCPToolError, match="could not save ../evil.py"):
        _run_tool(tmp_path, monkeypatch, [GOOD], module=evil)


def test_undefined_names_are_retried(tmp_path, monkeypatch, output_dir):
    """A module that uses Path without importing it is sent back once with the names."""
    no_import = "def add(a, b):\n    return Path(a)\n"
    data = _run_tool(tmp_path, monkeypatch, [no_import, GOOD])
    assert data["usage"]["calls"] == 2
    saved = (output_dir / "run1" / "demo" / "calc.py").read_text()
    assert "return a + b" in saved and "from __future__ import annotations" in saved


EVENT = "dict: type (str), user (str), src_ip (str), timestamp (datetime)"


def test_prompt_shows_the_shared_records_only_when_there_are_some():
    """Run 3's key mismatch: the coder is told the exact keys of every shared dict."""
    with_records = MODULE.model_copy(update={"records": {"event": EVENT}})
    prompt = build_prompt(with_records, FEATURES, INTERFACES, entry_point=False)
    assert "Shared records (dicts passed between modules), use exactly these keys:" in prompt
    assert f"- event: {EVENT}" in prompt
    assert "Shared records" not in build_prompt(MODULE, FEATURES, INTERFACES, entry_point=False)
