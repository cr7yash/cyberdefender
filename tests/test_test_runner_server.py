# Author: Yash Srivastava (90811621)
# File: tests/test_test_runner_server.py — tests for running generated tests and the generated CLI
"""Tests for servers/test_runner_server.py. Builds a tiny fake generated project per test."""
import asyncio

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from common.mcp_client import MCPClient
from servers import test_runner_server as tr
from servers.paths import run_dir

APP = '''
import sys

def add(a, b):
    """Add two numbers."""
    return a + b

def main():
    """Print the sum of two CLI args."""
    print("sum", add(int(sys.argv[1]), int(sys.argv[2])))
    return 0

if __name__ == "__main__":
    sys.exit(main())
'''

TESTS = '''
from demo.calc import add

def test_fr1_ac1_adds():
    assert add(2, 2) == 4

def test_fr1_ac2_wrong():
    assert add(2, 2) == 5, "expected five"

class TestGroup:
    def test_in_class(self):
        assert add(1, 1) == 2
'''


def _project(run_id="r1", tests=TESTS, extra=None):
    """Write a small generated-looking project into a run folder.

    Args:
        run_id: run folder name.
        tests: content of tests/test_calc.py.
        extra: optional dict of extra relative path -> content.

    Returns:
        The run folder.
    """
    root = run_dir(run_id, create=True)
    files = {"demo/__init__.py": "", "demo/calc.py": APP, "tests/test_calc.py": tests, **(extra or {})}
    for rel, content in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(content)
    return root


def test_counts_failures_and_node_ids():
    """Passing, failing and class-based tests are counted; failures carry node id and assertion."""
    root = _project()
    report = tr.run_pytest("r1")
    assert (report.passed, report.failed, report.errors) == (2, 1, 0)
    (failure,) = report.failures
    assert failure.test == "tests/test_calc.py::test_fr1_ac2_wrong"
    assert "expected five" in failure.message
    assert (root / "pytest.ini").read_text() == tr.RUN_PYTEST_INI


def test_runs_only_the_requested_tests():
    """test_ids limits the run (the repair loop re-runs only failing tests)."""
    _project()
    report = tr.run_pytest("r1", test_ids=["tests/test_calc.py::test_fr1_ac1_adds"])
    assert (report.passed, report.failed) == (1, 0)


def test_import_error_counts_as_error_with_module_node_id():
    """A test file that cannot import is a collection error pointing at that file."""
    _project(extra={"tests/test_broken.py": "from demo.missing import nothing\n"})
    report = tr.run_pytest("r1")
    assert report.errors == 1
    broken = [f for f in report.failures if f.test == "tests/test_broken.py"]
    assert broken and "missing" in broken[0].message


def test_a_broken_test_file_does_not_hide_the_other_files_results():
    """pytest stops at a collection error by default; the runner must still run and count the rest."""
    _project(extra={"tests/test_broken.py": "from demo.missing import nothing\n"})
    report = tr.run_pytest("r1")
    assert (report.passed, report.failed, report.errors) == (2, 1, 1)


def test_collection_errors_keep_only_run_frames_and_relative_paths():
    """Library frames (pytest, importlib) are hidden; the run's frames, the E lines and short paths stay."""
    # The undefined name is in the module body, not an annotation: Python 3.14 no longer evaluates
    # annotations at import (PEP 649), so only a body statement fails on every version.
    root = _project(extra={"demo/bad.py": "BLOCK = Set()\n\ndef f():\n    return set()\n",
                           "tests/test_syntax.py": "x = 'unterminated\n",
                           "tests/test_name.py": "from demo.bad import f\n\ndef test_f():\n    assert f()\n"})
    by_test = {f.test: f.message for f in tr.run_pytest("r1").failures}
    syntax, name = by_test["tests/test_syntax.py"], by_test["tests/test_name.py"]
    assert syntax.startswith("(") and "library frames hidden" in syntax
    assert "SyntaxError" in syntax and 'File "tests/test_syntax.py"' in syntax
    assert "site-packages" not in syntax and "importlib" not in syntax and str(root) not in syntax
    assert "demo/bad.py:1: in <module>" in name and "NameError" in name and "hidden" not in name


def test_failure_messages_are_the_same_on_every_run():
    """pytest's numbered temp folder and object addresses change per run; they are replaced so the
    debugger's prompt (and so its cache key) is the same when the same failure comes back."""
    flaky = ("def test_tmp(tmp_path):\n    assert (tmp_path / 'x.txt').exists()\n\n"
             "def test_obj(capsys):\n    assert capsys is None\n")
    _project(tests=flaky)
    first = [f.message for f in tr.run_pytest("r1").failures]
    second = [f.message for f in tr.run_pytest("r1").failures]
    assert first == second
    text = "\n".join(first)
    assert "pytest-of-" not in text and " at 0x" not in text
    assert "PosixPath('<tmp>/test_tmp0')" in text


def test_no_tests_and_timeout_are_single_errors():
    """No collected tests and a hung test each give one error with a clear message."""
    _project(tests="", run_id="empty")
    assert tr.run_pytest("empty").failures[0].message == "no tests were collected"
    _project(run_id="slow", tests="import time\n\ndef test_hang():\n    time.sleep(30)\n")
    report = tr.run_pytest("slow", timeout_s=2)
    assert report.errors == 1 and "within 2s" in report.failures[0].message


def test_failures_are_capped_per_file_and_trimmed():
    """Each test file sends at most MAX_FAILURES_PER_FILE failures, so one noisy file cannot hide
    the others (run 3 lost all of test_rules.py behind a global cap); each message is trimmed."""
    many = "\n".join(f"def test_{i}():\n    assert False, 'x' * 2000\n" for i in range(15))
    _project(tests=many, extra={"tests/test_later.py": "def test_a():\n    assert False\n"})
    report = tr.run_pytest("r1")
    assert report.failed == 16
    files = [f.test.split("::")[0] for f in report.failures]
    assert files.count("tests/test_calc.py") == tr.MAX_FAILURES_PER_FILE
    assert files.count("tests/test_later.py") == 1
    assert all(len(f.message) <= tr.MAX_MESSAGE_CHARS for f in report.failures)


@pytest.mark.parametrize("bad", ["--collect-only", "../other/test_x.py"])
def test_rejects_options_and_outside_test_ids(bad):
    """Test ids cannot smuggle pytest options or point outside the run."""
    _project()
    with pytest.raises(ToolError):
        tr.run_pytest("r1", test_ids=[bad])


def test_run_app_runs_entry_point_as_module_and_times_out():
    """run_app executes the CLI with args; a hung app returns exit code 124."""
    _project(extra={"demo/hang.py": "import time\ntime.sleep(30)\n"})
    run = tr.run_app("r1", "demo/calc.py", ["2", "3"])
    assert (run.exit_code, run.stdout) == (0, "sum 5")
    hung = tr.run_app("r1", "demo/hang.py", [], timeout_s=1)
    assert hung.exit_code == tr.TIMEOUT_EXIT_CODE and "timed out" in hung.stderr
    with pytest.raises(ToolError):
        tr.run_app("r1", "../calc.py", [])


def test_test_runner_over_mcp():
    """Both tools work through the real stdio server and return their models as dicts."""
    _project()

    async def scenario():
        """Call run_pytest and run_app over MCP."""
        async with MCPClient(["test_runner"], caller="orchestrator") as mcp:
            return (await mcp.call("test_runner", "run_pytest", {"run_id": "r1"}),
                    await mcp.call("test_runner", "run_app",
                                   {"run_id": "r1", "entry_point": "demo/calc.py", "args": ["1", "1"]}))

    report, app = asyncio.run(scenario())
    assert (report["passed"], report["failed"]) == (2, 1)
    assert app == {"exit_code": 0, "stdout": "sum 2", "stderr": ""}
