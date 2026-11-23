# Author: Praharsha Nelaturi (94725656)
# File: agents/architect_agent.py — MCP agent that turns a Spec into a module plan with exact signatures
"""Architect agent (``python -m agents.architect_agent``, stdio MCP server).

Tool ``design(spec_json, use_cache)`` returns an ``AgentResult`` with an ``ArchitecturePlan``: at most
12 Python modules, each with a purpose, exact public signatures (without ``def``) and the FR ids it
implements, plus the CLI entry point, which is itself one of the modules so the coder writes it and
``run_app`` can run it as ``python -m <package>.cli``.

One LLM call in JSON mode. The prompt names the real package (``cyberdefender/``). The plan also
names the **shared records**: every dict passed between modules, with its exact keys taken from the
acceptance criteria; the pipeline gives them to every coder and tester so modules agree on keys. The
reply is cleaned, its entry point is repaired in code (see :func:`repair_entry_point`), and it is
checked with plan rules (module count, paths, every feature covered, records present when signatures
pass dicts); a plan that still breaks a rule is retried once with the list of problems. The agent calls no tool servers (pure reasoning).
"""
from __future__ import annotations

import re
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from agents.llm_json import ReplyInvalid, ask_json
from common.schemas import AgentResult, ArchitecturePlan, ModulePlan, Spec, Usage

AGENT = "architect"
MAX_MODULES = 12  # 11 CyberDefender FRs plus a CLI; 8 made the real model drop FR9-FR11
_DICT_TYPE = re.compile(r"\b(dict|Dict|Mapping)\b")
server = MCPServer(AGENT, instructions="Plan the Python modules and signatures for a spec.", log_level="WARNING")

# <pkg> is replaced with the real package name. A neutral "<module>" placeholder keeps the model from
# copying an example file name (with "pkg/name.py" the real model named its modules exactly that).
SYSTEM_TEMPLATE = (
    "You are a software architect. Plan a small Python 3.11 package named <pkg> for the spec. Reply with "
    'JSON only: {"modules": [{"path": "<pkg>/<module>.py", "purpose": str, "functions": [str], '
    '"features": ["FR1"]}], "entry_point": "<pkg>/cli.py", "records": {"<record>": "dict: <key> (<type>), ..."}}. '
    "Rules: at most 12 modules, group closely "
    "related features, every path inside <pkg>/ with a descriptive module name; no test files. functions: exact public signatures with type "
    "hints and no 'def', e.g. \"add(vault_path: str, master: str) -> None\"; classes as "
    '"ClassName(field: type, ...)". features: the FR ids the module implements; every FR belongs to at '
    "least one module. The entry point <pkg>/cli.py is also listed in modules, implements the CLI with "
    'argparse and has "main(argv: list[str] | None = None) -> int". Use only the standard library, '
    "scikit-learn, numpy and cryptography. Name functions so each acceptance criterion can be tested directly. "
    "records: every dict one module returns and another reads (e.g. a parsed event, an alert), with its exact "
    "keys and value types, using the field names and values the acceptance criteria give, e.g. "
    '"dict: order_id (int), status (str: \'open\' | \'paid\'), total (float)". Signatures that pass '
    "such a dict use dict or list[dict]."
)


def package_name(spec: Spec) -> str:
    """Turn the app name into the generated package's name.

    Args:
        spec: the spec (its ``app_name``).

    Returns:
        A snake_case identifier, e.g. ``cyberdefender``; ``app`` if the name has no usable characters.
    """
    name = re.sub(r"\W+", "_", spec.app_name.strip().lower()).strip("_")
    return name if name and not name[0].isdigit() else "app"


def system_prompt(pkg: str) -> str:
    """Fill the package name into the system prompt.

    Args:
        pkg: package name from :func:`package_name`.

    Returns:
        The system prompt.
    """
    return SYSTEM_TEMPLATE.replace("<pkg>", pkg)


def _spec_prompt(spec: Spec) -> str:
    """Write the spec as compact text for the prompt (smaller than its JSON).

    Args:
        spec: the requirements agent's spec.

    Returns:
        App name, summary, constraints, then each feature with its criteria.
    """
    lines = [f"App: {spec.app_name}", f"Summary: {spec.summary}"]
    if spec.constraints:
        lines.append("Constraints: " + "; ".join(spec.constraints))
    for feature in spec.features:
        lines.append(f"\n{feature.id} {feature.name}: {feature.description}".rstrip(": "))
        lines += [f"- {ac.id}: {ac.text}" for ac in feature.acceptance_criteria]
    return "\n".join(lines)


def _clean_signature(signature: str) -> str:
    """Normalise one signature: no leading ``def``/``async def``, no trailing colon.

    Args:
        signature: signature as the model wrote it.

    Returns:
        The cleaned signature.
    """
    text = signature.strip()
    for prefix in ("async def ", "def "):
        if text.startswith(prefix):
            text = text[len(prefix):]
    return text.rstrip(":").strip()


def _clean_path(path: str) -> str:
    """Normalise a module path to a relative POSIX path.

    Args:
        path: path as the model wrote it.

    Returns:
        The path without a leading ``./`` and with forward slashes.
    """
    text = path.strip().replace("\\", "/")
    return text[2:] if text.startswith("./") else text


def plan_problems(plan: ArchitecturePlan, spec: Spec) -> list[str]:
    """List every way a plan breaks the plan rules.

    Args:
        plan: the cleaned plan.
        spec: the spec it was made for.

    Returns:
        Human-readable problems; empty when the plan is acceptable.
    """
    problems: list[str] = []
    paths = [m.path for m in plan.modules]
    if not 1 <= len(paths) <= MAX_MODULES:
        problems.append(f"plan has {len(paths)} modules; use 1 to {MAX_MODULES}")
    if len(set(paths)) != len(paths):
        problems.append("module paths repeat")
    for module in plan.modules:
        name = module.path.rsplit("/", 1)[-1]
        if (not module.path.endswith(".py") or module.path.startswith("/") or ".." in module.path.split("/")
                or "/" not in module.path):
            problems.append(f"{module.path}: use a relative path inside the package folder, ending in .py")
        if module.path.startswith("tests/") or name.startswith("test_"):
            problems.append(f"{module.path}: do not plan test files")
        if not module.functions:
            problems.append(f"{module.path}: list its public functions")
    known = {f.id for f in spec.features}
    claimed = {fid for m in plan.modules for fid in m.features}
    if unknown := sorted(claimed - known):
        problems.append(f"unknown feature ids {unknown}; the spec has {sorted(known)}")
    if missing := sorted(known - claimed):
        problems.append(f"features {missing} are not assigned to any module")
    entry = next((m for m in plan.modules if m.path == plan.entry_point), None)
    if entry is None:
        problems.append(f"entry_point {plan.entry_point} must also be one of the modules")
    elif not any(f.startswith("main(") for f in entry.functions):
        problems.append(f"{plan.entry_point} needs main(argv: list[str] | None = None) -> int")
    if not plan.records and any(_DICT_TYPE.search(f) for m in plan.modules for f in m.functions):
        problems.append("signatures pass dicts but records is empty; list each shared dict's exact keys and "
                        "value types in records")
    return problems


MAIN_SIGNATURE = "main(argv: list[str] | None = None) -> int"


def repair_entry_point(plan: ArchitecturePlan, pkg: str) -> None:
    """Make the entry point a planned module with ``main``, fixing it in code instead of retrying.

    The real model often names an entry point it did not plan, or forgets the CLI module. In order:
    the module that has a ``main(`` signature becomes the entry point (``cli.py`` preferred); else an
    existing ``<pkg>/cli.py`` gets ``main``; else a ``<pkg>/cli.py`` module with ``main`` is added.

    Args:
        plan: the cleaned plan (changed in place).
        pkg: the package name, e.g. ``cyberdefender``.
    """
    with_main = [m for m in plan.modules if any(f.startswith("main(") for f in m.functions)]
    if with_main:
        chosen = next((m for m in with_main if m.path == plan.entry_point), None) \
            or next((m for m in with_main if m.path.endswith("/cli.py")), with_main[0])
        plan.entry_point = chosen.path
        return
    cli_path = f"{pkg}/cli.py"
    cli = next((m for m in plan.modules if m.path == cli_path), None)
    if cli is None:
        cli = ModulePlan(path=cli_path, purpose="argparse CLI", functions=[], features=[])
        plan.modules.append(cli)
    cli.functions.append(MAIN_SIGNATURE)
    plan.entry_point = cli_path


def _check_plan(spec: Spec) -> Any:
    """Build the validator for one design reply.

    Args:
        spec: the spec the plan must cover.

    Returns:
        A function that turns parsed JSON into a clean ArchitecturePlan or raises ``ValueError``.
    """
    def validate(data: Any) -> ArchitecturePlan:
        """Clean and check one plan reply.

        Args:
            data: parsed JSON from the model.

        Returns:
            The cleaned plan.

        Raises:
            ReplyInvalid: listing every rule the plan breaks.
        """
        if isinstance(data, dict):
            data.setdefault("entry_point", "")  # repaired below, so a missing one is not an error
        plan = ArchitecturePlan.model_validate(data)
        plan.entry_point = _clean_path(plan.entry_point)
        for module in plan.modules:
            module.path = _clean_path(module.path)
            module.functions = [s for s in (_clean_signature(f) for f in module.functions) if s]
            module.features = [f.strip().upper() for f in module.features]
        plan.records = {name.strip(): shape.strip() for name, shape in plan.records.items()
                         if name.strip() and shape.strip()}
        repair_entry_point(plan, package_name(spec))
        problems = plan_problems(plan, spec)
        if problems:
            raise ReplyInvalid("; ".join(problems))
        return plan
    return validate


def build_plan(spec: Spec, use_cache: bool = True) -> tuple[ArchitecturePlan, Usage]:
    """Plan the modules for a spec (the work behind the ``design`` tool).

    Args:
        spec: the requirements agent's spec.
        use_cache: let repeated LLM requests come from the cache.

    Returns:
        (plan, usage of every LLM call made, the retry included).

    Raises:
        ToolError: if the spec has no features, or the plan stays invalid after its retry.
    """
    if not spec.features:
        raise ToolError("architect: the spec has no features to plan")
    return ask_json(system_prompt(package_name(spec)), _spec_prompt(spec), AGENT, _check_plan(spec), use_cache)


@server.tool()
def design(spec_json: str, use_cache: bool = True) -> AgentResult:
    """Plan the Python modules, signatures and CLI entry point for a spec.

    Args:
        spec_json: the Spec as JSON (from the requirements agent).
        use_cache: let repeated LLM requests come from the cache (0 calls, 0 tokens).

    Returns:
        AgentResult whose ``result`` is an ArchitecturePlan and whose ``usage`` covers every LLM
        call, the retry included. No tool servers are called, so the trace is empty.

    Raises:
        ToolError: if ``spec_json`` is not a valid Spec, or no valid plan was produced.
    """
    try:
        spec = Spec.model_validate_json(spec_json)
    except ValidationError as exc:
        raise ToolError(f"architect: spec_json is not a valid Spec ({exc.error_count()} errors)") from exc
    plan, usage = build_plan(spec, use_cache)
    return AgentResult(result=plan.model_dump(), usage=usage)


if __name__ == "__main__":
    server.run()
