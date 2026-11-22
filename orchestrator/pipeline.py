# Author: Yash Srivastava (90811621)
# File: orchestrator/pipeline.py — runs the agents over MCP: requirements -> architect -> code/tests -> pytest
"""The orchestrator (the hub of the orchestrator–worker pattern).

:func:`run_pipeline` starts every agent and tool server as its own stdio MCP process, then:

1. ``requirements.analyze``  -> Spec
2. ``architect.design``      -> ArchitecturePlan
3. per module: ``coder.write_module`` and ``tester.write_tests`` (the agents save files themselves
   through the workspace server). Each coder gets only its module's features plus every module's
   signatures; each tester gets only its module's acceptance criteria.
4. ``test_runner.run_pytest``, then ``workspace.list_files`` and ``workspace.zip_project``.

Usage from every AgentResult is added up per agent, every MCP call lands in the trace, and
``usage.json``, ``trace.json`` and ``result.json`` are written into ``output/<run_id>/``.
A failing agent does not crash the run: the error is recorded in ``RunResult.errors`` and the run
continues where it can (a failed requirements or architect step ends it early).
"""
from __future__ import annotations

import asyncio
import json
import secrets
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

from common.mcp_client import SERVER_MODULES, MCPClient, MCPToolError
from common.schemas import ArchitecturePlan, FileArtifact, RunResult, Spec, TestReport, Usage
from common.trace import Trace
from common.usage import UsageTracker
from servers.paths import run_dir

ProgressFn = Callable[[str, str], None]

PIPELINE_SERVERS = ["workspace", "test_runner", "requirements", "architect", "coder", "tester"]


def new_run_id() -> str:
    """Make a unique, sortable run id.

    Returns:
        e.g. ``20261121-153012-a1b2``.
    """
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def _features_for(spec: Spec, feature_ids: list[str]) -> list[dict[str, Any]]:
    """Slice the spec down to the features one module implements.

    Args:
        spec: the full spec.
        feature_ids: the module's ``features``; empty means the architect did not say, so all are sent.

    Returns:
        The selected features as dicts (with their acceptance criteria).
    """
    chosen = [f for f in spec.features if not feature_ids or f.id in feature_ids]
    return [f.model_dump() for f in chosen]


class _Run:
    """State of one pipeline run (kept together so each step stays small)."""

    def __init__(self, run_id: str, on_progress: ProgressFn | None, use_cache: bool):
        """Start empty bookkeeping for a run.

        Args:
            run_id: folder name under output/.
            on_progress: callback ``(stage, message)`` for live UI updates, or None.
            use_cache: passed to every agent tool.
        """
        self.result = RunResult(run_id=run_id)
        self.trace = Trace()
        self.usage = UsageTracker()
        self.on_progress = on_progress
        self.use_cache = use_cache

    def progress(self, stage: str, message: str) -> None:
        """Report a step to the UI callback, if any.

        Args:
            stage: short stage name, e.g. ``coder``.
            message: human-readable detail.
        """
        if self.on_progress is not None:
            self.on_progress(stage, message)

    async def agent(self, mcp: MCPClient, stage: str, tool: str, args: dict[str, Any]) -> Any:
        """Call one agent tool, time it, and record its usage.

        Args:
            mcp: the orchestrator's MCP client.
            stage: agent short name (also the server name and usage key).
            tool: tool to call.
            args: tool arguments (``use_cache`` is added).

        Returns:
            The AgentResult's ``result`` payload, or None if the agent failed (error recorded).
        """
        start = time.perf_counter()
        try:
            data = await mcp.call(stage, tool, {**args, "use_cache": self.use_cache})
        except MCPToolError as exc:
            self.result.errors.append(f"{stage}: {exc}")
            self.progress(stage, f"failed: {exc}")
            return None
        finally:
            seconds = time.perf_counter() - start
            self.result.stage_seconds[stage] = round(self.result.stage_seconds.get(stage, 0.0) + seconds, 2)
        self.usage.add(stage, Usage.model_validate(data.get("usage") or {}))
        return data.get("result")

    async def tool(self, mcp: MCPClient, stage: str, server: str, tool: str, args: dict[str, Any]) -> Any:
        """Call a tool server (no LLM usage), timing it under ``stage``.

        Args:
            mcp: the orchestrator's MCP client.
            stage: stage name for timing, e.g. ``tests``.
            server: tool server short name.
            tool: tool to call.
            args: tool arguments.

        Returns:
            The tool's result, or None if it failed (error recorded).
        """
        start = time.perf_counter()
        try:
            return await mcp.call(server, tool, args)
        except MCPToolError as exc:
            self.result.errors.append(f"{server}: {exc}")
            self.progress(stage, f"failed: {exc}")
            return None
        finally:
            seconds = time.perf_counter() - start
            self.result.stage_seconds[stage] = round(self.result.stage_seconds.get(stage, 0.0) + seconds, 2)

    def finish(self) -> RunResult:
        """Fill in usage and trace, and write usage.json, trace.json and result.json.

        Returns:
            The completed RunResult.
        """
        r = self.result
        r.usage_by_agent = self.usage.by_agent()
        r.totals = self.usage.totals()
        r.trace = list(self.trace.events)
        r.calls_by_server = self.trace.calls_by_server()
        folder = run_dir(r.run_id, create=True)
        self.usage.write(folder / "usage.json")
        self.trace.write(folder / "trace.json")
        (folder / "result.json").write_text(r.model_dump_json(indent=2), encoding="utf-8")
        return r


async def _steps(run: _Run, mcp: MCPClient, description: str, requirements: str) -> None:
    """Run the pipeline steps, stopping early when a planning step fails.

    Args:
        run: the run's state.
        mcp: the orchestrator's MCP client with every server started.
        description: software description text.
        requirements: requirements text.
    """
    rid = run.result.run_id
    run.progress("requirements", "Turning the description and requirements into a spec")
    spec_data = await run.agent(mcp, "requirements", "analyze", {"description": description, "requirements": requirements})
    if spec_data is None:
        return
    spec = run.result.spec = Spec.model_validate(spec_data)
    run.progress("requirements", f"{len(spec.features)} features found")

    run.progress("architect", "Planning modules and signatures")
    plan_data = await run.agent(mcp, "architect", "design", {"spec_json": spec.model_dump_json()})
    if plan_data is None:
        return
    plan = run.result.plan = ArchitecturePlan.model_validate(plan_data)
    run.progress("architect", f"{len(plan.modules)} modules planned, entry point {plan.entry_point}")

    interfaces = json.dumps([{"path": m.path, "functions": m.functions} for m in plan.modules])
    for i, module in enumerate(plan.modules, start=1):
        features = _features_for(spec, module.features)
        criteria = [ac for f in features for ac in f["acceptance_criteria"]]
        module_json = module.model_dump_json()
        run.progress("coder", f"[{i}/{len(plan.modules)}] writing {module.path}")
        source = await run.agent(mcp, "coder", "write_module", {
            "run_id": rid, "module_plan_json": module_json,
            "spec_slice_json": json.dumps(features), "interfaces_json": interfaces})
        if source is not None:
            run.progress("coder", f"wrote {FileArtifact.model_validate(source).path}")
        run.progress("tester", f"[{i}/{len(plan.modules)}] writing tests for {module.path}")
        tests = await run.agent(mcp, "tester", "write_tests", {
            "run_id": rid, "module_plan_json": module_json, "acceptance_criteria_json": json.dumps(criteria)})
        if tests is not None:
            run.progress("tester", f"wrote {FileArtifact.model_validate(tests).path}")

    run.progress("tests", "Running the generated tests")
    report = await run.tool(mcp, "tests", "test_runner", "run_pytest", {"run_id": rid})
    if report is not None:
        run.result.test_report = TestReport.model_validate(report)
        r = run.result.test_report
        run.progress("tests", f"{r.passed} passed, {r.failed} failed, {r.errors} errors")


async def run_pipeline_async(description: str, requirements: str, on_progress: ProgressFn | None = None,
                             use_cache: bool = True, run_id: str | None = None,
                             servers: dict[str, str] | None = None) -> RunResult:
    """Generate code and tests for a software description (async version of :func:`run_pipeline`).

    Args:
        description: software description text.
        requirements: requirements text.
        on_progress: callback ``(stage, message)`` called at each step, for live UI updates.
        use_cache: let agents serve repeated LLM requests from the cache.
        run_id: folder name under output/; a new one is made if omitted.
        servers: overrides of short server name -> module (tests point agents at stubs).

    Returns:
        The RunResult (also saved as ``output/<run_id>/result.json``).
    """
    run = _Run(run_id or new_run_id(), on_progress, use_cache)
    modules = {name: SERVER_MODULES[name] for name in PIPELINE_SERVERS} | (servers or {})
    run.progress("start", f"Run {run.result.run_id}: starting {len(modules)} MCP servers")
    async with MCPClient(modules, caller="orchestrator", trace=run.trace) as mcp:
        await _steps(run, mcp, description, requirements)
        rid = run.result.run_id
        run.progress("package", "Listing files and building the zip")
        try:
            run_dir(rid)
        except ValueError:
            pass  # nothing was written; no files to list or zip
        else:
            run.result.files = await run.tool(mcp, "package", "workspace", "list_files", {"run_id": rid}) or []
            run.result.zip_path = await run.tool(mcp, "package", "workspace", "zip_project", {"run_id": rid}) or ""
    result = run.finish()
    run.progress("done", f"{result.totals.calls} LLM calls, {result.totals.total_tokens} tokens, "
                         f"{len(result.errors)} errors")
    return result


def run_pipeline(description: str, requirements: str, on_progress: ProgressFn | None = None,
                 use_cache: bool = True, run_id: str | None = None,
                 servers: dict[str, str] | None = None) -> RunResult:
    """Generate code and tests for a software description (blocking; for the UI and CLI).

    Args:
        description: software description text.
        requirements: requirements text.
        on_progress: callback ``(stage, message)`` called at each step, for live UI updates.
        use_cache: let agents serve repeated LLM requests from the cache.
        run_id: folder name under output/; a new one is made if omitted.
        servers: overrides of short server name -> module (tests point agents at stubs).

    Returns:
        The RunResult (also saved as ``output/<run_id>/result.json``).
    """
    return asyncio.run(run_pipeline_async(description, requirements, on_progress, use_cache, run_id, servers))
