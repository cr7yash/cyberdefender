# Author: Praharsha Nelaturi (94725656)
# File: ui/helpers.py — Streamlit-free helpers for the UI (inputs, past runs, tables), so they can be unit-tested
"""Helpers behind ``ui/app.py``.

Nothing here imports Streamlit, so every function can be tested with plain pytest.
"""
from __future__ import annotations

import ast
import asyncio
import io
import re
import threading
import time
import zipfile
from pathlib import Path

from common.config import REPO_ROOT
from common.mcp_client import MCPClient
from common.schemas import AppRun, RunResult, TestReport, Usage
from servers.paths import PathRejected, output_root, safe_path

EXAMPLE_DESCRIPTION = REPO_ROOT / "inputs" / "cyberdefender_description.md"
EXAMPLE_REQUIREMENTS = REPO_ROOT / "inputs" / "cyberdefender_requirements.md"
SAMPLES_DIR = "inputs/samples"
FULL_APP_COMMAND = "scan inputs/samples/auth.log"

_FR_HEADING = re.compile(r"^#{1,6}\s*(FR\d+)\b", re.IGNORECASE | re.MULTILINE)
_HTML_COMMENT = re.compile(r"<!--.*?-->\s*", re.DOTALL)
_AC_IN_TEST = re.compile(r"^test_((?:n?fr)\d+)_ac(\d+)", re.IGNORECASE)


def _read_input(path: Path) -> str:
    """Read an input file without its HTML header comment.

    Args:
        path: a markdown file in ``inputs/``.

    Returns:
        The text, ending with one newline.
    """
    return _HTML_COMMENT.sub("", path.read_text(encoding="utf-8")).strip() + "\n"


def load_example() -> tuple[str, str]:
    """Read the CyberDefender example inputs.

    Returns:
        (description, requirements), with the files' HTML header comments removed.
    """
    return _read_input(EXAMPLE_DESCRIPTION), _read_input(EXAMPLE_REQUIREMENTS)


def fr_ids(requirements: str) -> list[str]:
    """List the FR ids that have a section heading in the requirements (the demo-mode choices).

    Args:
        requirements: requirements markdown.

    Returns:
        Ids in order of first appearance, e.g. ``["FR1", "FR2"]``.
    """
    seen: list[str] = []
    for match in _FR_HEADING.finditer(requirements):
        fr = match.group(1).upper()
        if fr not in seen:
            seen.append(fr)
    return seen


def default_app_command(fr_subset: list[str]) -> str:
    """Pick the CLI command the generated app is run with after the tests.

    ``scan`` needs log ingestion, detection and the CLI (FR1, FR2, FR9). A demo subset without them
    has no ``scan`` command, so ``--help`` is used instead: argparse always has it and exits with 0.

    Args:
        fr_subset: the chosen FR ids (empty means all).

    Returns:
        The command line, e.g. ``scan inputs/samples/auth.log`` or ``--help``.
    """
    if not fr_subset or {"FR1", "FR2", "FR9"} <= set(fr_subset):
        return FULL_APP_COMMAND
    return "--help"


def list_runs() -> list[str]:
    """List finished runs that can be reopened, newest first.

    Returns:
        Run ids under ``output/`` that have a ``result.json``.
    """
    root = output_root()
    if not root.is_dir():
        return []
    return sorted((p.parent.name for p in root.glob("*/result.json")), reverse=True)


def load_run(run_id: str) -> RunResult:
    """Load a finished run from its ``result.json``.

    Args:
        run_id: the run folder name.

    Returns:
        The saved RunResult.
    """
    return RunResult.model_validate_json((output_root() / run_id / "result.json").read_text(encoding="utf-8"))


def run_folder(run_id: str) -> Path:
    """Return a run's folder.

    Args:
        run_id: the run folder name.

    Returns:
        ``output/<run_id>``.
    """
    return output_root() / run_id


def describe_error(exc: BaseException) -> str:
    """Describe a pipeline failure, looking inside anyio's exception groups for the real cause.

    Args:
        exc: the exception the pipeline raised.

    Returns:
        ``"<Type>: <message>"`` of the innermost first exception, plus a hint when an MCP server
        could not start (for example an agent module that is not there yet).
    """
    while isinstance(exc, BaseExceptionGroup) and exc.exceptions:
        exc = exc.exceptions[0]
    text = f"{type(exc).__name__}: {exc}"
    if "Connection closed" in text:
        text += " (an MCP server exited at start; run `python -m agents.<name>` to see why)"
    return text


class PipelineJob:
    """One pipeline run in a background thread.

    Streamlit re-runs the whole script whenever a widget changes, which would stop a pipeline running
    inside the script. The job runs in its own thread instead, keeps every progress message, and is kept
    in ``st.session_state``, so the page can redraw (and the user can click around) while it works.
    """

    def __init__(self, description: str, requirements: str, fr_subset: list[str], use_cache: bool,
                 app_args: list[str] | None):
        """Prepare a run (call :meth:`start` to begin).

        Args:
            description: software description text.
            requirements: requirements text.
            fr_subset: demo-mode FR ids (empty means all).
            use_cache: let agents serve repeated LLM requests from the cache.
            app_args: CLI arguments for the app run after the tests (None skips it).
        """
        self.args = {"description": description, "requirements": requirements, "fr_subset": fr_subset or None,
                     "use_cache": use_cache, "app_args": app_args, "samples_dir": SAMPLES_DIR}
        self.events: list[tuple[float, str, str]] = []
        self.result: RunResult | None = None
        self.error = ""
        self.started = 0.0
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="ai-coder-pipeline", daemon=True)

    def start(self) -> PipelineJob:
        """Start the run in the background.

        Returns:
            This job.
        """
        self.started = time.monotonic()
        self._thread.start()
        return self

    @property
    def running(self) -> bool:
        """Tell whether the pipeline is still working.

        Returns:
            True until the thread has finished.
        """
        return self._thread.is_alive()

    def progress(self, stage: str, message: str) -> None:
        """Record one progress message (the pipeline's ``on_progress`` callback).

        Args:
            stage: short stage name, e.g. ``coder``.
            message: what happened.
        """
        with self._lock:
            self.events.append((round(time.monotonic() - self.started, 1), stage, message))

    def snapshot(self) -> list[tuple[float, str, str]]:
        """Copy the progress messages so far (safe while the thread is writing).

        Returns:
            (seconds since start, stage, message) tuples in order.
        """
        with self._lock:
            return list(self.events)

    def _run(self) -> None:
        """Run the pipeline and keep its result or error (thread target)."""
        from orchestrator.pipeline import run_pipeline  # imported here so the page loads fast

        try:
            self.result = run_pipeline(on_progress=self.progress, **self.args)
        except Exception as exc:  # shown on the page instead of killing the thread silently
            self.error = describe_error(exc)
            self.progress("error", self.error)


def read_run_file(run_id: str, path: str) -> str:
    """Read one file of a run (paths are kept inside the run folder).

    Args:
        run_id: the run folder name.
        path: relative path, as listed in ``RunResult.files``.

    Returns:
        The file's text, or "" if it is missing.
    """
    try:
        target = safe_path(run_id, path)
    except PathRejected:
        return ""
    return target.read_text(encoding="utf-8", errors="replace") if target.is_file() else ""


def split_files(result: RunResult) -> tuple[list[str], list[str]]:
    """Split a run's Python files into source files and test files.

    Args:
        result: the run.

    Returns:
        (source paths, test paths), each sorted.
    """
    python = [f for f in result.files if f.endswith(".py")]
    tests = sorted(f for f in python if f.startswith("tests/") or f.rsplit("/", 1)[-1].startswith("test_"))
    return sorted(f for f in python if f not in tests), tests


def _criteria_text(result: RunResult) -> dict[str, str]:
    """Map every acceptance-criterion id of the run's spec to its text.

    Args:
        result: the run.

    Returns:
        e.g. ``{"FR6-AC2": "The vault file contains ..."}``.
    """
    if result.spec is None:
        return {}
    return {ac.id.upper(): ac.text for f in result.spec.features for ac in f.acceptance_criteria}


_DEF_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test\w*)\s*\(", re.MULTILINE)


def _test_names(source: str) -> list[str]:
    """List the test functions in a test file, even one that does not parse.

    Args:
        source: the test file's text.

    Returns:
        Test function names. A file cut off mid-way (a syntax error) is read line by line instead.
    """
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return _DEF_TEST.findall(source)
    return [n.name for n in ast.walk(tree)
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name.startswith("test")]


def status_of_test(path: str, name: str, report: TestReport, ran: bool) -> str:
    """Work out one test's status from a test report.

    The test runner reports a file that cannot be imported or collected as a single failure whose id
    is the bare file path (no ``::``), and a run-wide problem (timeout, crash) as ``(timeout)`` etc.
    Both mean the file's tests did not run, so they get ``error``, never ``passed``.

    Args:
        path: the test file, e.g. ``tests/test_vault.py``.
        name: the test function's name.
        report: the test report to read.
        ran: whether the tests were run at all.

    Returns:
        ``not run``, ``error``, ``failed``, ``unknown`` (the report lists only the first failures and
        this test is not among them) or ``passed``.
    """
    if not ran:
        return "not run"
    ids = [f.test for f in report.failures]
    if path in ids or any(i.startswith("(") for i in ids):
        return "error"
    if any(i.startswith(f"{path}::") and i.endswith(f"::{name}") for i in ids):
        return "failed"
    if report.failed + report.errors > len(ids):
        return "unknown"
    return "passed"



def ac_coverage_rows(result: RunResult, report: TestReport | None = None) -> list[dict[str, str]]:
    """Build the "which test covers which acceptance criterion" table.

    Test names carry their AC id (``test_fr6_ac2_...``). Criteria with no test get a row too, so gaps
    are visible. Tests in a file that could not be imported are marked ``error``.

    Args:
        result: the run.
        report: the report to show (e.g. from "Re-run tests"); defaults to the run's last report.

    Returns:
        Rows with ``AC``, ``test``, ``file``, ``status`` and ``criterion``.
    """
    ran = report is not None or bool(result.test_rounds)
    report = report or result.test_report
    criteria = _criteria_text(result)
    rows, covered = [], set()
    for path in split_files(result)[1]:
        for name in _test_names(read_run_file(result.run_id, path)):
            match = _AC_IN_TEST.match(name)
            ac = f"{match.group(1)}-AC{match.group(2)}".upper() if match else ""
            covered.add(ac)
            rows.append({"AC": ac or "(none)", "test": name, "file": path,
                         "status": status_of_test(path, name, report, ran), "criterion": criteria.get(ac, "")})
    rows += [{"AC": ac, "test": "(no test)", "file": "", "status": "missing", "criterion": text}
             for ac, text in criteria.items() if ac not in covered]
    return sorted(rows, key=lambda r: (_ac_sort_key(r["AC"]), r["test"]))


def _ac_sort_key(ac: str) -> tuple[int, int, str]:
    """Sort AC ids numerically (FR2 before FR10).

    Args:
        ac: e.g. ``FR10-AC2``; anything else sorts last.

    Returns:
        A sort key.
    """
    match = re.match(r"FR(\d+)-AC(\d+)", ac)
    return (int(match.group(1)), int(match.group(2)), "") if match else (10**6, 0, ac)


def round_rows(result: RunResult) -> list[dict[str, object]]:
    """Summarise each test run: the first one, then one per repair round.

    Args:
        result: the run.

    Returns:
        Rows with ``round``, ``passed``, ``failed``, ``errors`` and ``pass rate %``.
    """
    rows = []
    for i, report in enumerate(result.test_rounds):
        total = report.passed + report.failed + report.errors
        rows.append({"round": "initial" if i == 0 else f"after repair {i}", "passed": report.passed,
                     "failed": report.failed, "errors": report.errors,
                     "pass rate %": round(100 * report.passed / total, 1) if total else 0.0})
    return rows


def _call_tool(server: str, tool: str, args: dict) -> object:
    """Call one tool server from the UI over MCP (recorded with caller ``ui``).

    Args:
        server: short server name, e.g. ``test_runner``.
        tool: tool name.
        args: tool arguments.

    Returns:
        The tool's result data.
    """
    async def call() -> object:
        """Start the server, call the tool, and stop the server.

        Returns:
            The tool's result data.
        """
        async with MCPClient([server], caller="ui") as mcp:
            return await mcp.call(server, tool, args)
    return asyncio.run(call())


def rerun_tests(run_id: str) -> TestReport:
    """Run a finished run's tests again through the test_runner MCP server.

    Args:
        run_id: the run folder name.

    Returns:
        The new TestReport.
    """
    return TestReport.model_validate(_call_tool("test_runner", "run_pytest", {"run_id": run_id}))


def run_app(run_id: str, entry_point: str, args: list[str]) -> AppRun:
    """Run a finished run's generated CLI once through the test_runner MCP server.

    Args:
        run_id: the run folder name.
        entry_point: the plan's CLI module, e.g. ``cyberdefender/cli.py``.
        args: command-line arguments.

    Returns:
        Exit code, stdout and stderr.
    """
    return AppRun.model_validate(_call_tool("test_runner", "run_app",
                                            {"run_id": run_id, "entry_point": entry_point, "args": args}))


def usage_rows(result: RunResult) -> list[dict[str, object]]:
    """Build the LLM usage table: one row per agent plus a TOTAL row.

    Args:
        result: the run.

    Returns:
        Rows with ``agent``, ``calls``, ``prompt tokens``, ``completion tokens``, ``total tokens``,
        ``cache hits`` and ``seconds`` (time spent in that agent's stage).
    """
    def row(name: str, usage: Usage, seconds: float | None) -> dict[str, object]:
        """Turn one Usage into a table row.

        Args:
            name: agent name or ``TOTAL``.
            usage: the usage.
            seconds: stage time, or None.

        Returns:
            The row.
        """
        return {"agent": name, "calls": usage.calls, "prompt tokens": usage.prompt_tokens,
                "completion tokens": usage.completion_tokens, "total tokens": usage.total_tokens,
                "cache hits": usage.cache_hits, "seconds": seconds}

    rows = [row(name, usage, result.stage_seconds.get(name)) for name, usage in result.usage_by_agent.items()]
    rows.append(row("TOTAL", result.totals, round(sum(result.stage_seconds.values()), 1) or None))
    return rows


def server_rows(result: RunResult) -> list[dict[str, object]]:
    """Count MCP tool calls per server (separate from LLM calls).

    Args:
        result: the run.

    Returns:
        Rows with ``server`` and ``MCP calls``, busiest first.
    """
    return [{"server": s, "MCP calls": n}
            for s, n in sorted(result.calls_by_server.items(), key=lambda item: (-item[1], item[0]))]


def trace_rows(result: RunResult) -> list[dict[str, object]]:
    """Build the agent trace table: every MCP call in the order it finished.

    Args:
        result: the run.

    Returns:
        Rows with ``#``, ``caller``, ``call`` (``server.tool``), ``arg bytes``, ``latency ms``,
        ``LLM calls``, ``tokens`` and ``error``.
    """
    return [{"#": i, "caller": e.caller, "call": f"{e.server}.{e.tool}", "arg bytes": e.arg_bytes,
             "latency ms": e.latency_ms, "LLM calls": e.usage.calls if e.usage else None,
             "tokens": e.usage.total_tokens if e.usage else None, "error": e.error or ""}
            for i, e in enumerate(result.trace, start=1)]


def call_graph_rows(result: RunResult) -> list[dict[str, object]]:
    """Count MCP calls per caller and server (who talks to whom).

    Args:
        result: the run.

    Returns:
        Rows with ``caller``, ``server`` and ``calls``.
    """
    counts: dict[tuple[str, str], int] = {}
    for event in result.trace:
        counts[(event.caller, event.server)] = counts.get((event.caller, event.server), 0) + 1
    return [{"caller": c, "server": s, "calls": n} for (c, s), n in sorted(counts.items())]


def zip_run_files(result: RunResult) -> bytes:
    """Zip a run's files in memory, for a run whose saved zip is missing.

    A committed run such as ``output/sample_run`` keeps its folder but not its zip, and its
    ``zip_path`` points to the machine that made it. The layout matches ``workspace.zip_project``.

    Args:
        result: the run (its ``run_id`` and ``files``).

    Returns:
        The zip's bytes; empty if none of the run's files exist.
    """
    buffer, written = io.BytesIO(), 0
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in result.files:
            try:
                path = safe_path(result.run_id, rel)
            except PathRejected:
                continue
            if path.is_file():
                zf.write(path, f"{result.run_id}/{rel}")
                written += 1
    return buffer.getvalue() if written else b""


def run_downloads(result: RunResult) -> list[tuple[str, str, bytes]]:
    """Collect the files a run offers for download.

    Args:
        result: the run.

    Returns:
        (label, file name, bytes) for the project zip and the run's JSON reports that exist.
    """
    files = []
    if result.zip_path and Path(result.zip_path).is_file():
        files.append(("Project zip (code + tests)", Path(result.zip_path).name, Path(result.zip_path).read_bytes()))
    elif archive := zip_run_files(result):
        files.append(("Project zip (code + tests)", f"{result.run_id}.zip", archive))
    for name in ("usage.json", "trace.json", "result.json"):
        path = run_folder(result.run_id) / name
        if path.is_file():
            files.append((name, f"{result.run_id}-{name}", path.read_bytes()))
    return files
