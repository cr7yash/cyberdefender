# Author: Praharsha Nelaturi (94725656)
# File: ui/helpers.py — Streamlit-free helpers for the UI (inputs, past runs, tables), so they can be unit-tested
"""Helpers behind ``ui/app.py``.

Nothing here imports Streamlit, so every function can be tested with plain pytest.
"""
from __future__ import annotations

import re
from pathlib import Path

from common.config import REPO_ROOT
from common.schemas import RunResult
from servers.paths import output_root

EXAMPLE_DESCRIPTION = REPO_ROOT / "inputs" / "cyberdefender_description.md"
EXAMPLE_REQUIREMENTS = REPO_ROOT / "inputs" / "cyberdefender_requirements.md"
SAMPLES_DIR = "inputs/samples"
FULL_APP_COMMAND = "scan inputs/samples/auth.log"

_FR_HEADING = re.compile(r"^#{1,6}\s*(FR\d+)\b", re.IGNORECASE | re.MULTILINE)
_HTML_COMMENT = re.compile(r"<!--.*?-->\s*", re.DOTALL)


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
