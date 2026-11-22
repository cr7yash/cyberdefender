# Author: Praharsha Nelaturi (94725656)
# File: ui/helpers.py — Streamlit-free helpers for the UI (inputs, past runs, tables), so they can be unit-tested
"""Helpers behind ``ui/app.py``.

Nothing here imports Streamlit, so every function can be tested with plain pytest.
"""
from __future__ import annotations

import re
import threading
import time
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
