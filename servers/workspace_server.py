# Author: Yash Srivastava (90811621)
# File: servers/workspace_server.py — MCP tool server for reading and writing run files
"""Workspace MCP server: the only way agents touch generated files.

Run with ``python -m servers.workspace_server`` (stdio). Every path is confined to
``output/<run_id>/`` by :mod:`servers.paths`.
"""
from __future__ import annotations

import zipfile

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from common.schemas import FileArtifact
from servers.paths import PathRejected, output_root, run_dir, safe_path

server = MCPServer("workspace", instructions="Read and write files of one AI Coder run.", log_level="WARNING")

_SKIP_PARTS = {"__pycache__", ".pytest_cache"}


def _listing(run_id: str) -> list[str]:
    """List the regular files of a run, skipping caches and symlinks.

    Generated code runs in the run folder and could plant a symlink to a file outside it, so
    symlinks (and anything resolving outside the run) are never listed, read into a zip, or followed.

    Args:
        run_id: the run to list.

    Returns:
        Sorted relative POSIX paths.
    """
    root = run_dir(run_id)
    return sorted(
        p.relative_to(root).as_posix()
        for p in root.rglob("*")
        if not p.is_symlink() and p.is_file() and p.resolve().is_relative_to(root)
        and not _SKIP_PARTS.intersection(p.relative_to(root).parts)
    )


@server.tool()
def write_file(run_id: str, path: str, content: str) -> str:
    """Create or overwrite a file in the run folder (parent folders are created).

    Args:
        run_id: the run to write into (created if new).
        path: relative path, e.g. ``cyberdefender/vault.py``.
        content: full file text.

    Returns:
        The relative path written.
    """
    try:
        target = safe_path(run_id, path, create_run=True)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return path


@server.tool()
def read_file(run_id: str, path: str) -> FileArtifact:
    """Read one file of the run folder.

    Args:
        run_id: the run to read from.
        path: relative path of the file.

    Returns:
        The file as a FileArtifact.
    """
    try:
        target = safe_path(run_id, path)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc
    if not target.is_file():
        raise ToolError(f"no file {path!r} in run {run_id!r}")
    return FileArtifact(path=path, content=target.read_text(encoding="utf-8", errors="replace"))


@server.tool()
def list_files(run_id: str) -> list[str]:
    """List every file of the run folder (caches skipped).

    Args:
        run_id: the run to list.

    Returns:
        Sorted relative paths.
    """
    try:
        return _listing(run_id)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc


@server.tool()
def zip_project(run_id: str) -> str:
    """Zip the run folder for download.

    Args:
        run_id: the run to zip.

    Returns:
        Absolute path of ``output/<run_id>.zip`` (next to the run folder, so it never zips itself).
    """
    try:
        root, files = run_dir(run_id), _listing(run_id)
    except PathRejected as exc:
        raise ToolError(str(exc)) from exc
    archive = output_root() / f"{run_id}.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in files:
            zf.write(root / rel, f"{run_id}/{rel}")
    return str(archive)


if __name__ == "__main__":
    server.run()
