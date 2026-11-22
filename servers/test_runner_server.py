# Author: Yash Srivastava (90811621)
# File: servers/test_runner_server.py — MCP tool server that runs generated tests and the generated CLI
"""Test-runner MCP server.

Run with ``python -m servers.test_runner_server`` (stdio). Both tools run generated (untrusted)
code in a subprocess with the run folder as working directory, no shell, and a timeout. Results
are trimmed so they stay cheap when fed back to the debugger's LLM.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from common.schemas import AppRun, TestFailure, TestReport
from servers.paths import PathRejected, run_dir, safe_path

server = MCPServer("test_runner", instructions="Run the tests and the CLI of one AI Coder run.",
                   log_level="WARNING")

MAX_FAILURES_PER_FILE = 3  # the debugger works one test file at a time; 3 examples are enough
MAX_MESSAGE_CHARS = 800
MAX_OUTPUT_CHARS = 4000
TIMEOUT_EXIT_CODE = 124

# Makes generated tests import their own package and stops pytest from finding the repo's pytest.ini.
RUN_PYTEST_INI = "[pytest]\npythonpath = .\naddopts = -p no:cacheprovider\n"


def _tail(text: str, limit: int) -> str:
    """Keep the end of a text (where tracebacks put the assertion), marking any cut.

    Args:
        text: text to trim.
        limit: maximum length of the result.

    Returns:
        The text, or ``…`` plus its last ``limit - 1`` characters.
    """
    text = text.strip()
    return text if len(text) <= limit else "…" + text[-(limit - 1):]


def _child_env() -> dict[str, str]:
    """Environment for generated code: ours minus AI Coder settings, without .pyc clutter.

    Returns:
        The environment mapping for the subprocess.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith("AI_CODER_")}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _node_id(root: Path, classname: str, name: str) -> str:
    """Rebuild a pytest node id from a JUnit testcase.

    Args:
        root: run folder (used to find which dotted prefix is the test file).
        classname: JUnit classname, e.g. ``tests.test_vault`` or ``tests.test_vault.TestAdd``.
        name: JUnit name, e.g. ``test_fr6_ac1_add``; for collection errors, the dotted module.

    Returns:
        A node id like ``tests/test_vault.py::TestAdd::test_fr6_ac1_add``.
    """
    if not classname:  # collection error: name is the dotted module path
        return name.replace(".", "/") + ".py"
    parts = classname.split(".")
    for cut in range(len(parts), 0, -1):
        candidate = "/".join(parts[:cut]) + ".py"
        if (root / candidate).is_file():
            return "::".join([candidate, *parts[cut:], name])
    return f"{classname}::{name}"


_FRAME_HEADER = re.compile(r"^(\S.*?):\d+: in \S+$")
# Parts of a failure text that change on every run: pytest's numbered temp folder
# (/var/folders/.../pytest-of-<user>/pytest-49/) and object addresses (<... object at 0x10b521d10>).
_PYTEST_TMP = re.compile(r"[^\s'\"(]*/pytest-of-[^/\s]+/pytest-\d+/")
_ADDRESS = re.compile(r" at 0x[0-9a-fA-F]+")


def _clean_traceback(text: str, root: Path) -> str:
    """Drop traceback frames from outside the run (pytest, importlib, the stdlib) and shorten paths.

    A collection error is mostly pytest's own import machinery; only the run's frames and the
    ``E`` lines help the debugger. Frames are pytest's ``path:line: in name`` header plus the
    indented lines under it.

    Args:
        text: a pytest failure or error text.
        root: run folder (its absolute path is replaced by nothing, so paths read ``pkg/mod.py``).

    Returns:
        The text without library frames, with a note saying how many were hidden. pytest's temp
        folder reads ``<tmp>/`` and object addresses are dropped, so the same failure gives the same
        text on every run (and the debugger's cached answer can be reused).
    """
    text = text.replace(f"{root.resolve()}/", "").replace(f"{root}/", "")
    text = _ADDRESS.sub("", _PYTEST_TMP.sub("<tmp>/", text))
    kept: list[str] = []
    hidden = 0
    skipping = False
    for line in text.splitlines():
        header = _FRAME_HEADER.match(line)
        if header:
            path = header.group(1)
            skipping = path.startswith(("/", "..", "<")) or "site-packages/" in path
            hidden += skipping
        elif not line.startswith((" ", "\t")) or line.startswith("E "):
            skipping = False
        if not skipping:
            kept.append(line)
    note = [f"({hidden} library frames hidden)"] if hidden else []
    return "\n".join(note + kept)


def _parse_junit(xml_path: Path, root: Path) -> TestReport:
    """Turn a pytest JUnit XML report into a TestReport.

    Args:
        xml_path: the ``--junitxml`` file.
        root: run folder.

    Returns:
        Counts plus up to MAX_FAILURES_PER_FILE trimmed failure messages per test file.
    """
    tree = ET.parse(xml_path)
    suites = [tree.getroot()] if tree.getroot().tag == "testsuite" else list(tree.getroot())
    total = sum(int(s.get("tests", 0)) for s in suites)
    failed = sum(int(s.get("failures", 0)) for s in suites)
    errors = sum(int(s.get("errors", 0)) for s in suites)
    skipped = sum(int(s.get("skipped", 0)) for s in suites)
    failures, per_file = [], Counter()
    for case in tree.iter("testcase"):
        problem = case.find("failure")
        if problem is None:
            problem = case.find("error")
        if problem is None:
            continue
        test = _node_id(root, case.get("classname", ""), case.get("name", ""))
        test_file = test.split("::", 1)[0]
        per_file[test_file] += 1
        if per_file[test_file] > MAX_FAILURES_PER_FILE:
            continue
        message = _clean_traceback((problem.text or "") or problem.get("message", ""), root)
        failures.append(TestFailure(test=test, message=_tail(message, MAX_MESSAGE_CHARS)))
    return TestReport(passed=max(total - failed - errors - skipped, 0), failed=failed, errors=errors,
                      failures=failures)


def _check_test_ids(run_id: str, test_ids: list[str]) -> None:
    """Make sure requested test ids are node ids inside the run, not pytest options.

    Args:
        run_id: the run the tests belong to.
        test_ids: node ids like ``tests/test_vault.py::test_x``.

    Raises:
        ToolError: for options (``-x``) or files outside the run.
    """
    for test_id in test_ids:
        if test_id.startswith("-"):
            raise ToolError(f"test id {test_id!r} looks like a pytest option")
        try:
            safe_path(run_id, test_id.split("::", 1)[0])
        except PathRejected as exc:
            raise ToolError(str(exc)) from exc


@server.tool()
def run_pytest(run_id: str, test_ids: list[str] | None = None, timeout_s: int = 60) -> TestReport:
    """Run the generated tests of a run with pytest.

    Args:
        run_id: the run whose tests to run.
        test_ids: optional node ids (e.g. only the failing tests); all tests when empty.
        timeout_s: seconds before pytest is stopped.

    Returns:
        A TestReport. A timeout, a crash or "no tests collected" counts as one error.
    """
    try:
        root = run_dir(run_id)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc
    _check_test_ids(run_id, test_ids or [])
    ini = root / "pytest.ini"
    if not ini.exists():
        ini.write_text(RUN_PYTEST_INI, encoding="utf-8")
    with tempfile.TemporaryDirectory() as tmp:
        xml_path = Path(tmp) / "report.xml"
        # --continue-on-collection-errors: one test file that cannot import must not hide the others' results
        cmd = [sys.executable, "-m", "pytest", "-q", "--continue-on-collection-errors", f"--junitxml={xml_path}",
               *(test_ids or [])]
        try:
            proc = subprocess.run(cmd, cwd=root, env=_child_env(), capture_output=True, text=True,
                                  timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return TestReport(errors=1, failures=[TestFailure(
                test="(timeout)", message=f"pytest did not finish within {timeout_s}s")])
        if proc.returncode == 5:  # pytest: no tests were collected
            return TestReport(errors=1, failures=[TestFailure(test="(collection)", message="no tests were collected")])
        if not xml_path.exists():
            return TestReport(errors=1, failures=[TestFailure(
                test="(pytest)", message=_tail(proc.stdout + proc.stderr, MAX_MESSAGE_CHARS))])
        return _parse_junit(xml_path, root)


@server.tool()
def run_app(run_id: str, entry_point: str, args: list[str], timeout_s: int = 30) -> AppRun:
    """Run the generated CLI once, e.g. ``scan inputs/samples/auth.log``.

    Args:
        run_id: the run whose app to run.
        entry_point: CLI module path from the ArchitecturePlan, e.g. ``cyberdefender/cli.py``;
            it is run as ``python -m cyberdefender.cli`` from the run folder.
        args: command-line arguments (no shell is involved).
        timeout_s: seconds before the app is stopped.

    Returns:
        Exit code plus trimmed stdout and stderr (exit code 124 on timeout).
    """
    try:
        entry = safe_path(run_id, entry_point)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc
    if entry.suffix != ".py" or not entry.is_file():
        raise ToolError(f"entry point {entry_point!r} is not a .py file in run {run_id!r}")
    root = run_dir(run_id)
    module = entry.relative_to(root).with_suffix("").as_posix().replace("/", ".")
    try:
        proc = subprocess.run([sys.executable, "-m", module, *args], cwd=root, env=_child_env(),
                              capture_output=True, text=True, timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        out = exc.stdout.decode(errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        return AppRun(exit_code=TIMEOUT_EXIT_CODE, stdout=_tail(out, MAX_OUTPUT_CHARS),
                      stderr=f"timed out after {timeout_s}s")
    return AppRun(exit_code=proc.returncode, stdout=_tail(proc.stdout, MAX_OUTPUT_CHARS),
                  stderr=_tail(proc.stderr, MAX_OUTPUT_CHARS))


if __name__ == "__main__":
    server.run()
