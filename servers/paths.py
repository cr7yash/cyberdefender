# Author: Yash Srivastava (90811621)
# File: servers/paths.py — keeps every tool-server file access inside output/<run_id>/
"""Run-folder path guard shared by the workspace and test_runner servers.

Generated code and LLM-chosen paths are untrusted, so every path a tool receives goes through
:func:`safe_path`, which rejects absolute paths, ``..`` and anything that resolves (e.g. through a
symlink) outside the run folder. Set ``AI_CODER_OUTPUT_DIR`` to move the output root (tests do).
"""
from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath

from common.config import REPO_ROOT

OUTPUT_ENV = "AI_CODER_OUTPUT_DIR"
_RUN_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


class PathRejected(ValueError):
    """Raised when a run id or path would leave the run folder."""


def output_root() -> Path:
    """Return the folder that holds all runs.

    Returns:
        ``$AI_CODER_OUTPUT_DIR`` if set, else ``<repo>/output``.
    """
    return Path(os.environ.get(OUTPUT_ENV) or REPO_ROOT / "output").resolve()


def run_dir(run_id: str, create: bool = False) -> Path:
    """Return the folder of one run.

    Args:
        run_id: letters, digits, ``_`` and ``-`` only (1-64 chars).
        create: make the folder if it does not exist.

    Returns:
        The absolute run folder.

    Raises:
        PathRejected: if the run id has other characters, or the run does not exist and
            ``create`` is False.
    """
    if not _RUN_ID.match(run_id or ""):
        raise PathRejected(f"invalid run_id {run_id!r}: use letters, digits, '_' or '-'")
    folder = output_root() / run_id
    if create:
        folder.mkdir(parents=True, exist_ok=True)
    elif not folder.is_dir():
        raise PathRejected(f"run {run_id!r} does not exist")
    return folder


def safe_path(run_id: str, path: str, create_run: bool = False) -> Path:
    """Resolve a relative path inside a run folder.

    Args:
        run_id: the run whose folder bounds the path.
        path: relative POSIX path such as ``cyberdefender/vault.py``.
        create_run: create the run folder if needed (for writes).

    Returns:
        The absolute path, guaranteed to be inside the run folder.

    Raises:
        PathRejected: for empty, absolute or ``..`` paths, or paths resolving outside the run.
    """
    if not path or path.startswith(("/", "\\")) or PurePosixPath(path).is_absolute() or ":" in path:
        raise PathRejected(f"path {path!r} must be relative to the run folder")
    if ".." in PurePosixPath(path.replace("\\", "/")).parts:
        raise PathRejected(f"path {path!r} must not contain '..'")
    root = run_dir(run_id, create=create_run)
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise PathRejected(f"path {path!r} resolves outside run {run_id!r}")
    return target
