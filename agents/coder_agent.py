# Author: Praharsha Nelaturi (94725656)
# File: agents/coder_agent.py — MCP agent that writes one planned module and saves it through the workspace
"""Coder agent (``python -m agents.coder_agent``, stdio MCP server).

Tool ``write_module(run_id, module_plan_json, spec_slice_json, interfaces_json, use_cache)`` writes the
source of one module from the architect's plan and returns an ``AgentResult`` with a ``FileArtifact``.

The prompt holds only this module's plan, the features it implements (with their acceptance
criteria), and the *signatures* of the other planned modules, never their code. The reply is plain
Python (fences stripped); a file that does not parse or misses a planned function is retried once.
The saved file starts with the AI Coder header and has a docstring on every function. The agent is
also an MCP client: it saves the file itself with ``workspace.write_file``, and that call is returned
in ``AgentResult.trace``.
"""
from __future__ import annotations

import json

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from agents.codegen import (
    defined_names,
    finish_file,
    generate_python,
    save_file,
    signature_name,
    undefined_names,
)
from common.schemas import AgentResult, Feature, FileArtifact, ModulePlan

AGENT = "coder"
server = MCPServer(AGENT, instructions="Write the Python source of one planned module.", log_level="WARNING")

SYSTEM = (
    "You write one module of a Python 3.11 package. Reply with the complete file in one ```python block "
    "and nothing else. Implement every listed signature exactly (same names, parameters, defaults and "
    "return types) so the acceptance criteria hold; keep every number, default and message they give. "
    "Every module, class, function and method gets a docstring with Args and Returns. Import other "
    "modules of the package by full path (from pkg.alerts import Alert) and use only their listed "
    "signatures. Use only the standard library, numpy, scikit-learn and cryptography; no network, no "
    "input() prompts, no print outside the CLI. Raise clear exceptions (ValueError, KeyError) instead "
    "of exiting. If the module is the CLI, use argparse, give it main(argv: list[str] | None = None) -> int "
    'that returns the exit code, and end with: if __name__ == "__main__": raise SystemExit(main())'
)


def module_import(path: str) -> str:
    """Turn a module path into its dotted import name.

    Args:
        path: e.g. ``cyberdefender/vault.py``.

    Returns:
        e.g. ``cyberdefender.vault``.
    """
    return path.removesuffix(".py").replace("/", ".")


def records_lines(records: dict[str, str]) -> list[str]:
    """Write the plan's shared records as prompt lines, so every module uses the same dict keys.

    Run 3: one module wrote ``type`` and another read ``event_type``, and a coder wrote ``alert_level``
    while its tester read ``severity``. The architect now names each shared dict's keys once.

    Args:
        records: record name -> shape, e.g. ``{"event": "dict: type (str), user (str)"}``.

    Returns:
        A heading and one line per record; empty when there are none.
    """
    if not records:
        return []
    return ["\nShared records (dicts passed between modules), use exactly these keys:",
            *(f"- {name}: {shape}" for name, shape in records.items())]


def build_prompt(module: ModulePlan, features: list[Feature], interfaces: list[dict], entry_point: bool) -> str:
    """Write the user prompt for one module.

    Args:
        module: this module's plan.
        features: the features it implements, with acceptance criteria.
        interfaces: every planned module's ``{"path", "functions"}`` (this one is left out).
        entry_point: whether this module is the CLI (it then gets the CLI rule repeated).

    Returns:
        The prompt text.
    """
    lines = [f"Module: {module.path} (import as {module_import(module.path)})", f"Purpose: {module.purpose}",
             "Signatures to implement:"]
    lines += [f"- {sig}" for sig in module.functions]
    if entry_point:
        lines.append("This module is the CLI entry point.")
    lines += records_lines(module.records)
    for feature in features:
        lines.append(f"\n{feature.id} {feature.name}: {feature.description}".rstrip(": "))
        lines += [f"- {ac.id}: {ac.text}" for ac in feature.acceptance_criteria]
    others = [i for i in interfaces if i.get("path") != module.path]
    if others:
        lines.append("\nOther modules you may import (signatures only):")
        for other in others:
            lines.append(f"{module_import(other['path'])}: " + "; ".join(other.get("functions", [])))
    return "\n".join(lines)


def _missing_planned(module: ModulePlan):
    """Build a check that reports planned functions or classes the code does not define.

    Args:
        module: this module's plan.

    Returns:
        A function ``check(code) -> list[str]`` for :func:`generate_python`.
    """
    wanted = {signature_name(sig) for sig in module.functions} - {""}

    def check(code: str) -> list[str]:
        """List planned names missing from the code, and names it uses without defining.

        Args:
            code: Python source that parses.

        Returns:
            Problems naming the missing definitions and the undefined names, or nothing.
        """
        problems = []
        missing = sorted(wanted - defined_names(code))
        if missing:
            problems.append(f"missing planned definitions {missing}")
        undefined = undefined_names(code)
        if undefined:
            problems.append(f"undefined names {undefined} (import or define them)")
        return problems
    return check


def _parse_inputs(module_plan_json: str, spec_slice_json: str, interfaces_json: str):
    """Parse and validate the tool's JSON arguments.

    Args:
        module_plan_json: the ModulePlan as JSON.
        spec_slice_json: list of Feature dicts as JSON.
        interfaces_json: list of ``{"path", "functions"}`` as JSON.

    Returns:
        (module plan, features, interfaces).

    Raises:
        ToolError: if any argument is not valid JSON of the expected shape.
    """
    try:
        module = ModulePlan.model_validate_json(module_plan_json)
        features = [Feature.model_validate(f) for f in json.loads(spec_slice_json or "[]")]
        interfaces = json.loads(interfaces_json or "[]")
    except (ValidationError, ValueError, TypeError) as exc:
        raise ToolError(f"coder: invalid arguments ({' '.join(str(exc).split())[:200]})") from exc
    if not isinstance(interfaces, list):
        raise ToolError("coder: interfaces_json must be a JSON list")
    return module, features, [i for i in interfaces if isinstance(i, dict)]


@server.tool()
async def write_module(run_id: str, module_plan_json: str, spec_slice_json: str, interfaces_json: str,
                       use_cache: bool = True) -> AgentResult:
    """Write the source of one planned module and save it to the run folder.

    Args:
        run_id: the run folder to save into.
        module_plan_json: this module's ModulePlan as JSON.
        spec_slice_json: the features it implements (with acceptance criteria) as a JSON list.
        interfaces_json: every planned module's path and signatures as a JSON list.
        use_cache: let repeated LLM requests come from the cache (0 calls, 0 tokens).

    Returns:
        AgentResult with the saved FileArtifact, the usage of every LLM call (retry included) and
        the trace of the ``workspace.write_file`` call.

    Raises:
        ToolError: for invalid arguments, an unreachable LLM, an empty reply, or a rejected path.
    """
    module, features, interfaces = _parse_inputs(module_plan_json, spec_slice_json, interfaces_json)
    is_cli = module.path.endswith("/cli.py") or any(sig.startswith("main(") for sig in module.functions)
    prompt = build_prompt(module, features, interfaces, is_cli)
    code, usage = await _generate(prompt, module, use_cache)
    artifact = FileArtifact(path=module.path, content=finish_file(code, module.path, module.purpose))
    trace = await save_file(AGENT, run_id, artifact, usage)
    return AgentResult(result=artifact.model_dump(), usage=usage, trace=trace)


async def _generate(prompt: str, module: ModulePlan, use_cache: bool):
    """Run the blocking LLM calls in a worker thread so the MCP server stays responsive.

    Args:
        prompt: the user prompt.
        module: this module's plan (for the missing-definitions check).
        use_cache: passed to ``chat()``.

    Returns:
        (code, usage) from :func:`generate_python`.
    """
    return await anyio.to_thread.run_sync(
        lambda: generate_python(SYSTEM, prompt, AGENT, _missing_planned(module), use_cache))


if __name__ == "__main__":
    server.run()
