# Author: Yash Srivastava (90811621)
# File: orchestrator/pipeline.py — runs the agents over MCP: requirements -> architect -> code/tests -> repair -> app
"""The orchestrator (the hub of the orchestrator–worker pattern).

:func:`run_pipeline` starts every agent and tool server as its own stdio MCP process, then:

1. ``requirements.analyze``  -> Spec (demo mode sends only the chosen FR sections)
2. ``architect.design``      -> ArchitecturePlan
3. per module, CLI last: ``coder.write_module`` and ``tester.write_tests`` (the agents save files
   themselves through the workspace server). Each coder gets only its module's features plus the
   signatures of the modules before it (so imports cannot form a cycle); each tester gets only its
   module's acceptance criteria. Both get the plan's shared ``records`` in the module plan, so modules
   agree on the keys of the dicts they pass each other.
4. ``test_runner.run_pytest``
5. repair loop, at most ``pipeline.max_repair_rounds``: one ``debugger.fix`` per failing test file,
   given only that file's failures and the files involved (the test, its module, and the run module
   where the traceback ends, if that is another one). If a fix leaves fewer tests passing, more
   errors, or a failing test that now hits a missing name (``NameError``, ``ImportError``), its files
   are written back as they were. Then a full re-run; the report after every run is kept in
   ``RunResult.test_rounds``.
6. ``test_runner.run_app`` with a sample command, to show the generated code runs.
7. ``workspace.list_files`` and ``workspace.zip_project``.

Usage from every AgentResult is added up per agent, every MCP call lands in the trace, and
``usage.json``, ``trace.json`` and ``result.json`` are written into ``output/<run_id>/``.
A failing agent does not crash the run: the error is recorded in ``RunResult.errors`` and the run
continues where it can (a failed requirements or architect step ends it early).

CLI (defaults run the CyberDefender example)::

    python -m orchestrator.pipeline [--desc FILE] [--req FILE] [--fr FR6,FR7] [--no-cache]
                                    [--samples DIR] [--run "scan inputs/samples/auth.log"]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import re
import secrets
import shlex
import shutil
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from common.config import REPO_ROOT, load_config
from common.mcp_client import SERVER_MODULES, MCPClient, MCPToolError
from common.schemas import (
    AppRun,
    ArchitecturePlan,
    DebugResult,
    FileArtifact,
    RunResult,
    Spec,
    TestFailure,
    TestReport,
    Usage,
)
from common.trace import Trace
from common.usage import UsageTracker
from servers.paths import run_dir

ProgressFn = Callable[[str, str], None]

PIPELINE_SERVERS = ["workspace", "test_runner", "requirements", "architect", "coder", "tester", "debugger"]
SAMPLES_TARGET = "inputs/samples"  # where sample files are copied inside the run folder
MAX_DEBUG_FILES = 3  # test file + its module + one more run file named in the traceback

_FR_HEADING = re.compile(r"^#{1,6}\s*(FR\d+)\b", re.IGNORECASE)
_ANY_HEADING = re.compile(r"^#{1,6}\s")
_PY_PATH = re.compile(r"[\w./-]+\.py")
_MISSING_NAME = re.compile(r"^E\s+(NameError|UnboundLocalError|ImportError|ModuleNotFoundError)\b", re.MULTILINE)


def new_run_id() -> str:
    """Make a unique, sortable run id.

    Returns:
        e.g. ``20261121-153012-a1b2``.
    """
    return f"{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(2)}"


def select_requirements(requirements: str, fr_ids: list[str]) -> str:
    """Cut a requirements document down to some FR sections (demo mode).

    A section starts at a markdown heading beginning with an FR id (``## FR6 Password manager``) and
    runs to the next heading. Text before the first heading and non-FR sections (e.g. non-functional
    requirements) are kept.

    Args:
        requirements: full requirements markdown.
        fr_ids: ids to keep, e.g. ``["FR6", "FR7"]`` (case-insensitive).

    Returns:
        The reduced document.

    Raises:
        ValueError: if the document has no FR headings, or an id is not among them.
    """
    wanted = {i.strip().upper() for i in fr_ids if i.strip()}
    kept: list[str] = []
    found: set[str] = set()
    keep = True
    for line in requirements.splitlines(keepends=True):
        fr = _FR_HEADING.match(line)
        if fr:
            found.add(fr.group(1).upper())
            keep = fr.group(1).upper() in wanted
        elif _ANY_HEADING.match(line):
            keep = True
        if keep:
            kept.append(line)
    if not found:
        raise ValueError("the requirements have no '## FR<n>' headings, so an FR subset cannot be selected")
    missing = sorted(wanted - found)
    if missing:
        raise ValueError(f"unknown FR ids {missing}; the requirements define {sorted(found, key=lambda x: int(x[2:]))}")
    return "".join(kept)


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
        self.test_to_module: dict[str, str] = {}  # test file -> module it tests (from the tester stage)

    def progress(self, stage: str, message: str) -> None:
        """Report a step to the UI callback, if any.

        Args:
            stage: short stage name, e.g. ``coder``.
            message: human-readable detail.
        """
        if self.on_progress is not None:
            self.on_progress(stage, message)

    def _timed(self, stage: str, start: float) -> None:
        """Add the time since ``start`` to a stage's total.

        Args:
            stage: stage name.
            start: ``time.perf_counter()`` value when the step began.
        """
        seconds = time.perf_counter() - start
        self.result.stage_seconds[stage] = round(self.result.stage_seconds.get(stage, 0.0) + seconds, 2)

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
            if exc.usage is not None:  # calls the agent made before giving up still count
                self.usage.add(stage, exc.usage)
            self.result.errors.append(f"{stage}: {exc}")
            self.progress(stage, f"failed: {exc}")
            return None
        finally:
            self._timed(stage, start)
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
            self._timed(stage, start)

    async def run_tests(self, mcp: MCPClient, label: str) -> TestReport | None:
        """Run the full generated test suite and record the report as a new round.

        Args:
            mcp: the orchestrator's MCP client.
            label: progress label, e.g. ``initial`` or ``after repair round 1``.

        Returns:
            The report, or None if the test runner failed.
        """
        self.progress("tests", f"Running the generated tests ({label})")
        data = await self.tool(mcp, "tests", "test_runner", "run_pytest", {"run_id": self.result.run_id})
        if data is None:
            return None
        report = self.result.test_report = TestReport.model_validate(data)
        self.result.test_rounds.append(report)
        self.progress("tests", f"{report.passed} passed, {report.failed} failed, {report.errors} errors")
        return report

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


async def _plan_and_build(run: _Run, mcp: MCPClient, description: str, requirements: str) -> None:
    """Spec, plan, code and tests, then the first test run. Stops early if a planning step fails.

    Args:
        run: the run's state (``result.fr_subset`` limits the spec to those features).
        mcp: the orchestrator's MCP client with every server started.
        description: software description text.
        requirements: requirements text (already reduced to the FR subset, if any).
    """
    rid = run.result.run_id
    run.progress("requirements", "Turning the description and requirements into a spec")
    spec_data = await run.agent(mcp, "requirements", "analyze", {"description": description, "requirements": requirements})
    if spec_data is None:
        return
    spec = Spec.model_validate(spec_data)
    if run.result.fr_subset:  # the description may still mention other features; keep the chosen ones
        spec.features = [f for f in spec.features if f.id.upper() in run.result.fr_subset]
    run.result.spec = spec
    run.progress("requirements", f"{len(spec.features)} features: {', '.join(f.id for f in spec.features)}")

    run.progress("architect", "Planning modules and signatures")
    plan_data = await run.agent(mcp, "architect", "design", {"spec_json": spec.model_dump_json()})
    if plan_data is None:
        return
    plan = run.result.plan = ArchitecturePlan.model_validate(plan_data)
    run.progress("architect", f"{len(plan.modules)} modules planned, entry point {plan.entry_point}")

    # Build in the architect's order with the CLI last, and show each coder only the modules before it,
    # so a module can import only lower ones: no circular imports (the first real run had two cycles).
    plan.modules.sort(key=lambda m: m.path == plan.entry_point)
    for i, module in enumerate(plan.modules, start=1):
        interfaces = json.dumps([{"path": m.path, "functions": m.functions} for m in plan.modules[:i - 1]])
        features = _features_for(spec, module.features)
        criteria = [ac for f in features for ac in f["acceptance_criteria"]]
        # Shared records win over a module's own, so a dict passed between modules has one set of keys.
        module_json = module.model_copy(update={"records": {**module.records, **plan.records}}).model_dump_json()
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
            test_path = FileArtifact.model_validate(tests).path
            run.test_to_module[test_path] = module.path
            run.progress("tester", f"wrote {test_path}")

    await run.run_tests(mcp, "initial")


def _failure_groups(run: _Run, report: TestReport) -> dict[str, list[TestFailure]]:
    """Group failures by test file, keeping only files the debugger can act on.

    Args:
        run: the run's state (knows which module each test file tests).
        report: the latest test report.

    Returns:
        test file -> its failures, for test files written by the tester (timeouts and
        "no tests collected" have no file to fix and are left out).
    """
    groups: dict[str, list[TestFailure]] = {}
    for failure in report.failures:
        test_file = failure.test.split("::", 1)[0]
        if test_file in run.test_to_module:
            groups.setdefault(test_file, []).append(failure)
    return groups


def _debug_files(run: _Run, test_file: str, failures: list[TestFailure]) -> list[str]:
    """Choose the files the debugger may read and change for one failing test file.

    The test file and its module come first. If a traceback ends in another generated module (e.g.
    the test imports the CLI, which imports a module with a NameError), that module is added too,
    since the bug is there. Only files of this run are ever named.

    Args:
        run: the run's state (knows the plan's modules and the test files).
        test_file: the failing test file.
        failures: its failures (their messages hold the tracebacks).

    Returns:
        At most MAX_DEBUG_FILES run-relative paths.
    """
    files = [test_file, run.test_to_module[test_file]]
    known = set(run.test_to_module) | {m.path for m in (run.result.plan.modules if run.result.plan else [])}
    named = [p.removeprefix("./") for f in failures for p in _PY_PATH.findall(f.message)]
    for path in reversed(named):  # the deepest frame comes last in a traceback
        if len(files) >= MAX_DEBUG_FILES:
            break
        if path in known and path not in files:
            files.append(path)
    return files


def _why_worse(new: TestReport, old: TestReport) -> str:
    """Tell whether a test report is worse than an earlier one, and why.

    More passing tests always wins. At the same pass count, a change is worse if more tests error
    (e.g. a module no longer imports) or if a failing test now hits a missing name: run 4's debugger
    rewrote ``cli.py`` without ``import argparse``, and the CLI tests, failing already, went from
    assertion errors to ``NameError`` with the counts unchanged.

    Args:
        new: the report after a change.
        old: the report before it.

    Returns:
        The reason, e.g. ``"passing tests fell from 3 to 1"``, or ``""`` if the change is not worse.
    """
    if new.passed != old.passed:
        return f"passing tests fell from {old.passed} to {new.passed}" if new.passed < old.passed else ""
    if new.errors > old.errors:
        return f"errors rose from {old.errors} to {new.errors}"
    had = {f.test for f in old.failures if _MISSING_NAME.search(f.message)}
    broken = [(f.test, m.group(1)) for f in new.failures
              if f.test not in had and (m := _MISSING_NAME.search(f.message))]
    if not broken:
        return ""
    more = f" (and {len(broken) - 1} more)" if len(broken) > 1 else ""
    return f"{broken[0][0]} now fails with {broken[0][1]}{more}"


async def _snapshot(run: _Run, mcp: MCPClient, paths: list[str]) -> dict[str, str]:
    """Read the files a debugger call may change, so the change can be undone.

    Args:
        run: the run's state.
        mcp: the orchestrator's MCP client.
        paths: the files the debugger is given.

    Returns:
        path -> current content, for the files that exist (a module the coder failed to write is
        left out; there is nothing to restore for it).
    """
    saved = {}
    for path in paths:
        try:
            data = await mcp.call("workspace", "read_file", {"run_id": run.result.run_id, "path": path})
        except MCPToolError:
            continue
        saved[path] = FileArtifact.model_validate(data).content
    return saved


async def _keep_if_not_worse(run: _Run, mcp: MCPClient, best: TestReport, saved: dict[str, str],
                             changed: list[str]) -> TestReport:
    """Re-run the tests after a debugger change and undo the change if the result got worse.

    The real runs saw the debugger turn 3 passing tests into 0, and drop imports from files whose
    tests were already failing; :func:`_why_worse` catches both.

    Args:
        run: the run's state.
        mcp: the orchestrator's MCP client.
        best: the best report so far in this round (the state before the change).
        saved: file contents from before the change (see :func:`_snapshot`).
        changed: files the debugger changed.

    Returns:
        The report for the files as they are now: the new one if the change is kept, else ``best``.
    """
    data = await run.tool(mcp, "tests", "test_runner", "run_pytest", {"run_id": run.result.run_id})
    if data is None:
        return best
    check = TestReport.model_validate(data)
    reason = _why_worse(check, best)
    if not reason:
        return check
    restored = [path for path in changed if path in saved]
    for path in restored:
        await run.tool(mcp, "debugger", "workspace", "write_file",
                       {"run_id": run.result.run_id, "path": path, "content": saved[path]})
    run.progress("debugger", f"undid {', '.join(restored)}: {reason}")
    return best


async def _repair(run: _Run, mcp: MCPClient, max_rounds: int) -> None:
    """Debug failing tests for up to ``max_rounds`` rounds, re-running the full suite after each.

    Args:
        run: the run's state.
        mcp: the orchestrator's MCP client.
        max_rounds: repair round limit (0 disables repairs).
    """
    for round_no in range(1, max_rounds + 1):
        report = run.result.test_rounds[-1] if run.result.test_rounds else None
        if report is None or (report.failed == 0 and report.errors == 0):
            return
        groups = _failure_groups(run, report)
        if not groups:
            run.progress("debugger", "Remaining failures point at no generated test file; nothing to repair")
            return
        best = report
        for test_file, failures in groups.items():
            files = _debug_files(run, test_file, failures)
            saved = await _snapshot(run, mcp, files)
            run.progress("debugger", f"Round {round_no}/{max_rounds}: fixing {len(failures)} failure(s) in {test_file}")
            fixed = await run.agent(mcp, "debugger", "fix", {
                "run_id": run.result.run_id,
                "failures_json": json.dumps([f.model_dump() for f in failures]),
                "file_paths_json": json.dumps(files)})
            if fixed is not None:
                changed = [f.path for f in DebugResult.model_validate(fixed).changed_files]
                run.progress("debugger", f"changed {', '.join(changed) or 'nothing'}")
                if changed:
                    best = await _keep_if_not_worse(run, mcp, best, saved, changed)
        if await run.run_tests(mcp, f"after repair round {round_no}") is None:
            return


async def _run_app(run: _Run, mcp: MCPClient, app_args: list[str]) -> None:
    """Run the generated CLI once with sample arguments.

    Args:
        run: the run's state (needs a plan whose entry point was written).
        mcp: the orchestrator's MCP client.
        app_args: CLI arguments, e.g. ``["scan", "inputs/samples/auth.log"]``.
    """
    plan = run.result.plan
    if plan is None:
        return
    run.result.app_args = app_args
    run.progress("app", f"Running {plan.entry_point} {' '.join(app_args)}")
    data = await run.tool(mcp, "app", "test_runner", "run_app",
                          {"run_id": run.result.run_id, "entry_point": plan.entry_point, "args": app_args})
    if data is not None:
        app = run.result.app_run = AppRun.model_validate(data)
        run.progress("app", f"exit code {app.exit_code}")


def _copy_samples(run_id: str, samples_dir: str | Path) -> None:
    """Copy sample input files into ``<run>/inputs/samples`` so the generated app can read them.

    Args:
        run_id: the run folder.
        samples_dir: folder of sample files (relative paths are relative to the repo root).
    """
    source = Path(samples_dir)
    source = source if source.is_absolute() else REPO_ROOT / source
    if not source.is_dir():
        raise ValueError(f"samples folder {source} does not exist")
    shutil.copytree(source, run_dir(run_id, create=True) / SAMPLES_TARGET, dirs_exist_ok=True)


async def run_pipeline_async(description: str, requirements: str, on_progress: ProgressFn | None = None,
                             use_cache: bool = True, run_id: str | None = None,
                             servers: dict[str, str] | None = None, fr_subset: list[str] | None = None,
                             app_args: list[str] | None = None, samples_dir: str | Path | None = None,
                             max_repair_rounds: int | None = None) -> RunResult:
    """Generate code and tests for a software description (async version of :func:`run_pipeline`).

    Args:
        description: software description text.
        requirements: requirements text.
        on_progress: callback ``(stage, message)`` called at each step, for live UI updates.
        use_cache: let agents serve repeated LLM requests from the cache.
        run_id: folder name under output/; a new one is made if omitted.
        servers: overrides of short server name -> module (tests point agents at stubs).
        fr_subset: FR ids to build (demo mode); None or empty builds everything.
        app_args: CLI arguments to run the generated app with afterwards; None skips that step.
        samples_dir: folder copied into the run as ``inputs/samples`` before generation.
        max_repair_rounds: debugger round limit; None uses ``pipeline.max_repair_rounds`` from config.

    Returns:
        The RunResult (also saved as ``output/<run_id>/result.json``).

    Raises:
        ValueError: for an FR subset the requirements do not define, or a missing samples folder.
    """
    run = _Run(run_id or new_run_id(), on_progress, use_cache)
    if fr_subset:
        requirements = select_requirements(requirements, fr_subset)
        run.result.fr_subset = [i.strip().upper() for i in fr_subset if i.strip()]
    if samples_dir is not None:
        _copy_samples(run.result.run_id, samples_dir)
    rounds = load_config().get("pipeline", {}).get("max_repair_rounds", 2) if max_repair_rounds is None else max_repair_rounds
    modules = {name: SERVER_MODULES[name] for name in PIPELINE_SERVERS} | (servers or {})
    subset = f" (demo mode: {', '.join(run.result.fr_subset)})" if run.result.fr_subset else ""
    run.progress("start", f"Run {run.result.run_id}{subset}: starting {len(modules)} MCP servers")
    async with MCPClient(modules, caller="orchestrator", trace=run.trace) as mcp:
        await _plan_and_build(run, mcp, description, requirements)
        await _repair(run, mcp, rounds)
        if app_args is not None:
            await _run_app(run, mcp, app_args)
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
                 servers: dict[str, str] | None = None, fr_subset: list[str] | None = None,
                 app_args: list[str] | None = None, samples_dir: str | Path | None = None,
                 max_repair_rounds: int | None = None) -> RunResult:
    """Generate code and tests for a software description (blocking; for the UI and CLI).

    Args:
        description: software description text.
        requirements: requirements text.
        on_progress: callback ``(stage, message)`` called at each step, for live UI updates.
        use_cache: let agents serve repeated LLM requests from the cache.
        run_id: folder name under output/; a new one is made if omitted.
        servers: overrides of short server name -> module (tests point agents at stubs).
        fr_subset: FR ids to build (demo mode); None or empty builds everything.
        app_args: CLI arguments to run the generated app with afterwards; None skips that step.
        samples_dir: folder copied into the run as ``inputs/samples`` before generation.
        max_repair_rounds: debugger round limit; None uses ``pipeline.max_repair_rounds`` from config.

    Returns:
        The RunResult (also saved as ``output/<run_id>/result.json``).
    """
    return asyncio.run(run_pipeline_async(description, requirements, on_progress, use_cache, run_id, servers,
                                          fr_subset, app_args, samples_dir, max_repair_rounds))


def _print_summary(result: RunResult) -> None:
    """Print a short run summary for the CLI.

    Args:
        result: the finished run.
    """
    print(f"\nRun {result.run_id}: output/{result.run_id}/")
    for i, report in enumerate(result.test_rounds):
        label = "initial" if i == 0 else f"after repair {i}"
        print(f"  tests {label:15} {report.passed} passed, {report.failed} failed, {report.errors} errors")
    if result.app_run is not None:
        print(f"  app '{' '.join(result.app_args)}' -> exit {result.app_run.exit_code}")
    print(f"  {'agent':13} {'calls':>5} {'prompt':>8} {'output':>8} {'cached':>6}")
    for agent, u in [*result.usage_by_agent.items(), ("TOTAL", result.totals)]:
        print(f"  {agent:13} {u.calls:5} {u.prompt_tokens:8} {u.completion_tokens:8} {u.cache_hits:6}")
    print(f"  MCP calls per server: {result.calls_by_server}")
    for error in result.errors:
        print(f"  ERROR {error}")


def main(argv: list[str] | None = None) -> int:
    """Run the pipeline from the command line.

    Args:
        argv: arguments (defaults to ``sys.argv[1:]``).

    Returns:
        0 if the run finished without agent errors, else 1.
    """
    parser = argparse.ArgumentParser(description="AI Coder: generate code and tests with MCP agents.")
    parser.add_argument("--desc", default="inputs/cyberdefender_description.md", help="software description file")
    parser.add_argument("--req", default="inputs/cyberdefender_requirements.md", help="requirements file")
    parser.add_argument("--fr", default="", help="demo mode: comma-separated FR ids, e.g. FR6,FR7")
    parser.add_argument("--no-cache", action="store_true", help="always call the model (for usage measurements)")
    parser.add_argument("--samples", default="inputs/samples", help="sample files copied into the run ('' for none)")
    parser.add_argument("--run", default="scan inputs/samples/auth.log",
                        help="CLI arguments to run the generated app with ('' to skip)")
    args = parser.parse_args(argv)
    result = run_pipeline(
        Path(args.desc).read_text(encoding="utf-8"), Path(args.req).read_text(encoding="utf-8"),
        on_progress=lambda stage, message: print(f"[{stage}] {message}", flush=True),
        use_cache=not args.no_cache,
        fr_subset=[i for i in args.fr.split(",") if i.strip()] or None,
        app_args=shlex.split(args.run) if args.run else None,
        samples_dir=args.samples or None,
    )
    _print_summary(result)
    return 1 if result.errors else 0


if __name__ == "__main__":
    sys.exit(main())
