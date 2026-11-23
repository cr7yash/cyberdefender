# Author: Praharsha Nelaturi (94725656)
# File: tests/test_codegen.py — tests for the shared code-generation helpers
"""Tests for agents/codegen.py. No Ollama needed."""
import ast

import pytest
from mcp.server.mcpserver.exceptions import ToolError

from agents.codegen import (
    HEADER,
    add_missing_docstrings,
    defined_names,
    finish_file,
    generate_python,
    missing_docstrings,
    restore_imports,
    salvage_prefix,
    signature_name,
    strip_fences,
    syntax_problem,
    undefined_names,
)
from common.mcp_client import _split_usage

SOURCE = '''import os


class Vault:
    def add(self, name):
        return name


def helper(a,
           b):
    # keep this comment
    return a + b
'''


def test_strip_fences_takes_the_longest_block():
    """Text around fences is dropped and a short usage example loses to the real file."""
    reply = f"Here it is:\n```python\n{SOURCE}```\nExample:\n```python\nhelper(1, 2)\n```"
    assert strip_fences(reply) == SOURCE


def test_strip_fences_without_fences_and_with_an_unclosed_fence():
    """Plain code stays as is; an unclosed opening fence is removed."""
    assert strip_fences(SOURCE) == SOURCE
    assert strip_fences("```python\nx = 1\n") == "x = 1\n"


def test_syntax_problem_names_the_line():
    """Broken code is described with its line number; valid code gives ''."""
    assert syntax_problem(SOURCE) == ""
    assert syntax_problem("x = 1\ndef f(:\n").startswith("SyntaxError on line 2")


def test_missing_docstrings_are_added_without_breaking_code():
    """Every function, method and class gets a docstring; the code still parses and runs."""
    fixed = add_missing_docstrings(SOURCE)
    assert missing_docstrings(fixed) == []
    assert ast.get_docstring(ast.parse(fixed).body[2]) == "Helper."
    scope = {}
    exec(compile(fixed, "fixed.py", "exec"), scope)
    assert scope["helper"](2, 3) == 5 and scope["Vault"]().add("x") == "x"


def test_finish_file_puts_one_header_first():
    """The header and File line come first, and a header the model already wrote is not doubled."""
    done = finish_file(f"{HEADER}\n\n{SOURCE}", "pkg/vault.py", "encrypted vault")
    lines = done.splitlines()
    assert lines[0] == HEADER and lines[1] == "# File: pkg/vault.py — encrypted vault"
    assert done.count(HEADER) == 1
    assert missing_docstrings(done) == []


def test_names_from_code_and_signatures():
    """Top-level definitions and planned signature names line up."""
    assert defined_names(SOURCE) == {"Vault", "helper"}
    assert signature_name("helper(a: int, b: int) -> int") == "helper"
    assert signature_name("class Vault(path: str)") == "Vault"
    assert signature_name("def Vault.add(self, name: str) -> str") == "Vault"


def test_generate_python_retries_a_syntax_error(fake_llm):
    """A reply that does not parse is sent back once with the error; both calls count."""
    fake = fake_llm({"coder": ["```python\ndef f(:\n```", f"```python\n{SOURCE}```"]})
    code, usage = generate_python("sys", "write it", "coder", lambda code: [])
    assert code == SOURCE and usage.calls == 2
    assert "SyntaxError on line 1" in fake.requests[1]["messages"][-1]["content"]


def test_generate_python_returns_the_last_attempt_when_problems_remain(fake_llm):
    """After the retry the code is returned anyway, so tests and the debugger can work on it."""
    fake_llm({"coder": [f"```python\n{SOURCE}```"]})
    code, usage = generate_python("sys", "write it", "coder", lambda code: ["missing planned definitions"])
    assert code == SOURCE and usage.calls == 2


CUT_OFF = ("import pytest\n\n\ndef test_fr1_ac1_a():\n    assert 1 + 1 == 2\n\n\n"
           "def test_fr1_ac2_b():\n    events = [{'event_type': 'flow', 'src_ip': '1")


def test_salvage_keeps_finished_functions_of_a_cut_off_file():
    """Yash's case: a file that stops inside a string keeps every function before the cut."""
    kept = salvage_prefix(CUT_OFF)
    assert syntax_problem(kept) == "" and defined_names(kept) == {"test_fr1_ac1_a"}
    assert salvage_prefix("x = 'never closed") == ""  # nothing worth keeping


def test_cut_off_reply_is_retried_then_saved_in_a_runnable_form(fake_llm):
    """A cut-off reply asks for a shorter file; if the retry is cut off too, the parsing part is kept."""
    fake = fake_llm({"tester": [f"```python\n{CUT_OFF}"]})
    code, usage = generate_python("sys", "write tests", "tester", lambda code: [])
    assert usage.calls == 2 and syntax_problem(code) == "" and "def test_fr1_ac1_a" in code
    assert "the file was cut off" in fake.requests[1]["messages"][-1]["content"]


def test_undefined_names_catches_missing_imports_only():
    """Yash's case (Set, Path used without imports) is caught; correct code with many binding forms is not."""
    broken = "def load(path: str) -> Set[str]:\n    return set(Path(path).read_text().split())\n"
    assert undefined_names(broken) == ["Path", "Set"]
    fine = ("from pathlib import Path\nimport os.path, json as j\n\n\nclass A:\n"
            "    def f(self, *a, k=1, **kw):\n        try:\n            pass\n        except ValueError as e:\n"
            "            print(e, a, k, kw, Path, os, j, __name__, [y for y in range(3)], (z := 1), z)\n")
    assert undefined_names(fine) == []
    assert undefined_names("from os import *\nprint(anything)\n") == []  # cannot tell, so no complaint


def test_future_annotations_make_annotation_only_names_harmless():
    """The import goes after the module docstring, once, and annotation-only names no longer break import."""
    done = finish_file('"""Doc."""\nimport os\n\n\ndef f() -> Set[str]:\n    return set()\n', "pkg/a.py", "a")
    lines = done.splitlines()
    assert lines[2] == '"""Doc."""' and lines[3] == "from __future__ import annotations"
    assert finish_file(done, "pkg/a.py", "a").count("from __future__ import annotations") == 1
    scope = {}
    exec(compile(done, "a.py", "exec"), scope)
    assert scope["f"]() == set()


def test_no_code_at_all_raises_with_the_usage_spent(fake_llm):
    """An empty reply (it parses, so it is not retried) ends in a ToolError carrying its call (agent_error)."""
    fake_llm({"coder": [""]})
    with pytest.raises(ToolError) as caught:
        generate_python("sys", "user", "coder", lambda code: [])
    message, usage = _split_usage(str(caught.value))
    assert message == "coder: the model returned no code" and usage.calls == 1


def test_restore_imports_puts_back_only_dropped_imports_still_in_use():
    """Run 4: a rewrite dropped `import re` and `import argparse`; used ones come back, unused stay out."""
    old = ('"""Doc."""\nfrom __future__ import annotations\n\nimport re\nimport argparse as ap\n'
           "from pathlib import Path, PurePath\nimport os\n\n\ndef f():\n    return re.escape('a'), ap, Path\n")
    new = '"""Doc."""\nfrom __future__ import annotations\n\n\ndef f():\n    return re.escape(\'b\'), ap, Path\n'
    code, names = restore_imports(new, old)
    assert names == ["re", "ap", "Path"] and undefined_names(code) == []
    assert code.startswith('"""Doc."""\nfrom __future__ import annotations\nimport re\nimport argparse as ap\n'
                           "from pathlib import Path, PurePath\n")
    assert "import os" not in code


def test_restore_imports_leaves_code_alone_when_nothing_is_missing():
    """Unchanged imports, a removed unused import, and an old file that does not parse change nothing."""
    old = "import re\nimport os\n\n\ndef f():\n    return re.escape('a')\n"
    assert restore_imports(old, old) == (old, [])
    kept = "import re\n\n\ndef f():\n    return re.escape('a')\n"
    assert restore_imports(kept, old) == (kept, [])
    assert restore_imports("def f():\n    return re\n", "import re\ndef (") == ("def f():\n    return re\n", [])
