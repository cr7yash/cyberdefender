# Author: Praharsha Nelaturi (94725656)
# File: tests/test_tester_agent.py — tests for the tester agent (AC naming, checks, save through workspace)
"""Tests for agents/tester_agent.py with FakeLLM and the real workspace server. No Ollama needed."""
import asyncio
import json

import pytest

from agents.codegen import HEADER, missing_docstrings
from agents.tester_agent import _test_checks, ac_prefix, build_prompt, path_for_tests
from common.llm_client import FAKE_ENV
from common.mcp_client import MCPClient, MCPToolError
from common.schemas import AcceptanceCriterion, FileArtifact, ModulePlan

MODULE = ModulePlan(path="demo/calc.py", purpose="math helpers", functions=["add(a: int, b: int) -> int"])
CRITERIA = [AcceptanceCriterion(id="FR1-AC1", text="add(2, 2) returns 4."),
            AcceptanceCriterion(id="FR1-AC2", text='add("a", 1) raises TypeError.')]
GOOD = '''import pytest
from demo.calc import add


def test_fr1_ac1_adds():
    assert add(2, 2) == 4


def test_fr1_ac2_rejects_strings():
    with pytest.raises(TypeError):
        add("a", 1)
'''


def _run_tool(tmp_path, monkeypatch, replies, criteria_json=None):
    """Start the tester MCP server with scripted replies and call write_tests once.

    Args:
        tmp_path: pytest temp folder.
        monkeypatch: pytest env patcher.
        replies: FakeLLM replies for the tester.
        criteria_json: override for acceptance_criteria_json.

    Returns:
        The tool's result data.
    """
    script = tmp_path / "script.json"
    script.write_text(json.dumps({"tester": replies}))
    monkeypatch.setenv(FAKE_ENV, str(script))
    if criteria_json is None:
        criteria_json = json.dumps([c.model_dump() for c in CRITERIA])

    async def call():
        """Call write_tests over MCP.

        Returns:
            The tool's result data.
        """
        async with MCPClient(["tester"], caller="orchestrator") as mcp:
            return await mcp.call("tester", "write_tests", {
                "run_id": "run1", "module_plan_json": MODULE.model_dump_json(),
                "acceptance_criteria_json": criteria_json, "use_cache": False})
    return asyncio.run(call())


def test_names_and_paths():
    """AC ids map to test-name prefixes, and modules map to tests/test_<name>.py."""
    assert ac_prefix("FR6-AC2") == "test_fr6_ac2"
    assert path_for_tests("cyberdefender/vault.py") == "tests/test_vault.py"


def test_prompt_has_signatures_and_criteria_but_no_code():
    """The tester sees the interface and criteria only."""
    prompt = build_prompt(MODULE, CRITERIA)
    assert "import as demo.calc" in prompt and "- add(a: int, b: int) -> int" in prompt
    assert '- FR1-AC2: add("a", 1) raises TypeError.' in prompt
    assert "def " not in prompt and "return a + b" not in prompt


@pytest.mark.parametrize("code, problem", [
    (GOOD, None),
    (GOOD.replace("test_fr1_ac2_rejects_strings", "test_strings"), "no test named after ['FR1-AC2']"),
    (GOOD.replace("from demo.calc import add", "from other import add"), "do not import demo.calc"),
    ("import demo.calc\n", "no test functions"),
])
def test_checks_find_untested_criteria_and_missing_imports(code, problem):
    """The check accepts a complete file and names what an incomplete one misses."""
    problems = _test_checks(MODULE, CRITERIA)(code)
    assert problems == [] if problem is None else any(problem in p for p in problems)


def test_package_level_import_counts():
    """`from demo import calc` is an import of demo.calc too."""
    code = GOOD.replace("from demo.calc import add", "from demo import calc\nadd = calc.add")
    assert _test_checks(MODULE, CRITERIA)(code) == []


def test_write_tests_saves_the_file_with_header_and_docstrings(tmp_path, monkeypatch, output_dir):
    """The test file lands at tests/test_calc.py with the header and a docstring on every test."""
    data = _run_tool(tmp_path, monkeypatch, [f"```python\n{GOOD}```"])
    artifact = FileArtifact.model_validate(data["result"])
    assert artifact.path == "tests/test_calc.py"
    saved = (output_dir / "run1" / "tests" / "test_calc.py").read_text()
    assert saved == artifact.content and saved.startswith(HEADER)
    assert missing_docstrings(saved) == []
    assert data["usage"]["calls"] == 1
    assert [(e["caller"], e["tool"]) for e in data["trace"]] == [("tester", "write_file")]


def test_missing_criterion_test_is_retried(tmp_path, monkeypatch, output_dir):
    """A file without a test for FR1-AC2 is sent back once; the complete one is saved."""
    partial = GOOD.split("\n\ndef test_fr1_ac2")[0] + "\n"
    data = _run_tool(tmp_path, monkeypatch, [partial, GOOD])
    assert data["usage"]["calls"] == 2
    assert "test_fr1_ac2_rejects_strings" in (output_dir / "run1" / "tests" / "test_calc.py").read_text()


def test_invalid_criteria_json_is_reported(tmp_path, monkeypatch):
    """Criteria that are not a JSON list of {id, text} give a readable tool error."""
    with pytest.raises(MCPToolError, match="tester: invalid arguments"):
        _run_tool(tmp_path, monkeypatch, [GOOD], criteria_json='[{"id": "FR1-AC1"}]')


def test_tests_without_import_pytest_are_rejected():
    """Using pytest.raises without `import pytest` is reported as an undefined name."""
    problems = _test_checks(MODULE, CRITERIA)(GOOD.replace("import pytest\n", ""))
    assert any("undefined names ['pytest']" in p for p in problems)


def test_prompt_asks_for_one_short_test_per_criterion():
    """The system prompt limits the tester to one short test per criterion (long files got cut off)."""
    from agents.tester_agent import SYSTEM
    assert "exactly one short test" in SYSTEM and "no long fixtures" in SYSTEM


def test_prompt_shows_the_shared_records():
    """The tester builds its test data with the same keys the coder was given."""
    event = "dict: type (str), user (str), src_ip (str), timestamp (datetime)"
    prompt = build_prompt(MODULE.model_copy(update={"records": {"event": event}}), CRITERIA)
    assert f"- event: {event}" in prompt
    assert prompt.index("Shared records") < prompt.index("Acceptance criteria")
    assert "Shared records" not in build_prompt(MODULE, CRITERIA)
