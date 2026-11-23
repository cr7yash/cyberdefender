# Author: Praharsha Nelaturi (94725656)
# File: agents/tester_agent.py — MCP agent that writes pytest tests for one module from its acceptance criteria
"""Tester agent (``python -m agents.tester_agent``, stdio MCP server).

Tool ``write_tests(run_id, module_plan_json, acceptance_criteria_json, use_cache)`` writes
``tests/test_<module>.py`` for one planned module and returns an ``AgentResult`` with a
``FileArtifact``. The returned path is relative to the run folder, exactly as pytest reports it, so
the orchestrator can map failing tests back to their module for the debugger.

The tester sees only the module's interface (signatures) and its acceptance criteria, not the code,
so the tests check the requirements rather than the implementation. Each test name holds its AC id
(``test_fr6_ac2_...``). A file that does not parse, misses an AC, or does not import the module is
retried once. The file is saved with ``workspace.write_file``, and that call is in the trace.
"""
from __future__ import annotations

import ast
import json

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from agents.codegen import finish_file, generate_python, save_file, undefined_names
from agents.coder_agent import module_import, records_lines
from common.schemas import AcceptanceCriterion, AgentResult, FileArtifact, ModulePlan

AGENT = "tester"
server = MCPServer(AGENT, instructions="Write pytest tests for one planned module.", log_level="WARNING")

SYSTEM = (
    "You write pytest tests for one module of a Python 3.11 package, from its signatures and acceptance "
    "criteria only. Reply with the complete test file in one ```python block and nothing else. Import "
    "the module by its full path and call only the listed signatures. For each criterion write exactly "
    "one short test (about 15 lines at most) named test_<criterion id in lowercase, dash as underscore>_<what>, "
    "e.g. test_fr6_ac2_vault_has_no_plaintext, whose docstring quotes the criterion. Build test data "
    "inline with the fewest items that show the behaviour; no long fixtures. Use the exact numbers, defaults and examples from the "
    "criteria. Use tmp_path for every file, monkeypatch for environment variables, pytest.raises for "
    "errors, capsys for printed output. No network, no sleeping longer than 1 second, no input(). "
    "Every function gets a docstring."
)


def ac_prefix(ac_id: str) -> str:
    """Turn an acceptance-criterion id into the prefix its test names start with.

    Args:
        ac_id: e.g. ``FR6-AC2``.

    Returns:
        e.g. ``test_fr6_ac2``.
    """
    return "test_" + ac_id.strip().lower().replace("-", "_")


def path_for_tests(module_path: str) -> str:
    """Choose the test file path for a module.

    Args:
        module_path: e.g. ``cyberdefender/vault.py``.

    Returns:
        e.g. ``tests/test_vault.py`` (relative to the run folder, as pytest reports it).
    """
    name = module_path.rsplit("/", 1)[-1].removesuffix(".py")
    return f"tests/test_{name}.py"



def build_prompt(module: ModulePlan, criteria: list[AcceptanceCriterion]) -> str:
    """Write the user prompt for one module's tests.

    Args:
        module: the module's plan (path, purpose, signatures, shared records).
        criteria: its acceptance criteria.

    Returns:
        The prompt text.
    """
    lines = [f"Module under test: {module.path} (import as {module_import(module.path)})",
             f"Purpose: {module.purpose}", "Signatures:"]
    lines += [f"- {sig}" for sig in module.functions]
    lines += records_lines(module.records)
    lines.append("\nAcceptance criteria:")
    lines += [f"- {ac.id}: {ac.text}" for ac in criteria]
    return "\n".join(lines)


def _test_checks(module: ModulePlan, criteria: list[AcceptanceCriterion]):
    """Build the check for one test file: every AC has a test, and the module is imported.

    Args:
        module: the module under test.
        criteria: the acceptance criteria that need tests.

    Returns:
        A function ``check(code) -> list[str]`` for :func:`generate_python`.
    """
    prefixes = {ac.id: ac_prefix(ac.id) for ac in criteria}
    dotted = module_import(module.path)

    def check(code: str) -> list[str]:
        """List what the test file is missing.

        Args:
            code: test source that parses.

        Returns:
            Problems: criteria without a test, no tests at all, no import of the module, or
            names used without an import.
        """
        tree = ast.parse(code)
        names = [n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                 and n.name.startswith("test")]
        problems = []
        if not names:
            problems.append("no test functions")
        untested = [ac for ac, prefix in prefixes.items() if not any(n.startswith(prefix) for n in names)]
        if untested:
            problems.append(f"no test named after {untested} (e.g. {prefixes[untested[0]]}_...)")
        package, _, leaf = dotted.rpartition(".")
        imported = any(
            isinstance(n, ast.ImportFrom) and ((n.module or "").startswith(dotted)
                                               or (n.module == package and any(a.name == leaf for a in n.names)))
            or isinstance(n, ast.Import) and any(a.name.startswith(dotted) for a in n.names)
            for n in ast.walk(tree))
        if not imported:
            problems.append(f"the tests do not import {dotted}")
        undefined = undefined_names(code)
        if undefined:
            problems.append(f"undefined names {undefined} (import them, e.g. import pytest)")
        return problems
    return check


def _parse_inputs(module_plan_json: str, acceptance_criteria_json: str):
    """Parse and validate the tool's JSON arguments.

    Args:
        module_plan_json: the ModulePlan as JSON.
        acceptance_criteria_json: list of ``{"id", "text"}`` as JSON.

    Returns:
        (module plan, criteria).

    Raises:
        ToolError: if an argument is not valid JSON of the expected shape.
    """
    try:
        module = ModulePlan.model_validate_json(module_plan_json)
        criteria = [AcceptanceCriterion.model_validate(c) for c in json.loads(acceptance_criteria_json or "[]")]
    except (ValidationError, ValueError, TypeError) as exc:
        raise ToolError(f"tester: invalid arguments ({' '.join(str(exc).split())[:200]})") from exc
    return module, criteria


@server.tool()
async def write_tests(run_id: str, module_plan_json: str, acceptance_criteria_json: str,
                      use_cache: bool = True) -> AgentResult:
    """Write pytest tests for one planned module and save them to the run folder.

    Args:
        run_id: the run folder to save into.
        module_plan_json: the module's ModulePlan as JSON.
        acceptance_criteria_json: the criteria to test, as a JSON list of ``{"id", "text"}``.
        use_cache: let repeated LLM requests come from the cache (0 calls, 0 tokens).

    Returns:
        AgentResult with the saved FileArtifact (path ``tests/test_<module>.py``), the usage of every
        LLM call (retry included) and the trace of the ``workspace.write_file`` call.

    Raises:
        ToolError: for invalid arguments, an unreachable LLM, an empty reply, or a rejected path.
    """
    module, criteria = _parse_inputs(module_plan_json, acceptance_criteria_json)
    prompt = build_prompt(module, criteria)
    check = _test_checks(module, criteria)
    code, usage = await anyio.to_thread.run_sync(
        lambda: generate_python(SYSTEM, prompt, AGENT, check, use_cache))
    path = path_for_tests(module.path)
    artifact = FileArtifact(path=path, content=finish_file(code, path, f"tests for {module.path}"))
    trace = await save_file(AGENT, run_id, artifact, usage)
    return AgentResult(result=artifact.model_dump(), usage=usage, trace=trace)


if __name__ == "__main__":
    server.run()
