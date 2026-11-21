# Author: Yash Srivastava (90811621)
# File: tests/test_workspace_server.py — tests for the run-folder path guard and the workspace server
"""Tests for servers/paths.py and servers/workspace_server.py."""
import asyncio
import os
import zipfile

import pytest

from common.mcp_client import MCPClient, MCPToolError
from servers.paths import PathRejected, run_dir, safe_path


@pytest.mark.parametrize("bad", ["/etc/passwd", "../escape.py", "a/../../b.py", "", "C:\\x.py", "..\\x.py"])
def test_safe_path_rejects_escapes(bad):
    """Absolute, drive-letter and '..' paths are rejected before touching the disk."""
    with pytest.raises(PathRejected):
        safe_path("run1", bad, create_run=True)


@pytest.mark.parametrize("bad_id", ["../x", "a/b", "", "x" * 65, "run 1"])
def test_run_id_must_be_a_plain_name(bad_id):
    """Run ids with separators, spaces or odd lengths are rejected."""
    with pytest.raises(PathRejected):
        run_dir(bad_id, create=True)


def test_symlink_out_of_the_run_is_rejected(output_dir, tmp_path):
    """A symlink inside the run that points outside it cannot be followed."""
    run = run_dir("run1", create=True)
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    os.symlink(outside, run / "link.txt")
    with pytest.raises(PathRejected, match="outside"):
        safe_path("run1", "link.txt")


def test_workspace_tools_over_mcp(output_dir):
    """write -> list -> read -> zip round trip through the real stdio server."""
    async def scenario():
        """Drive the workspace server like an agent would."""
        async with MCPClient(["workspace"], caller="coder") as mcp:
            written = await mcp.call("workspace", "write_file",
                                     {"run_id": "r1", "path": "pkg/mod.py", "content": "X = 1\n"})
            await mcp.call("workspace", "write_file", {"run_id": "r1", "path": "tests/test_mod.py", "content": "t"})
            files = await mcp.call("workspace", "list_files", {"run_id": "r1"})
            artifact = await mcp.call("workspace", "read_file", {"run_id": "r1", "path": "pkg/mod.py"})
            archive = await mcp.call("workspace", "zip_project", {"run_id": "r1"})
        return mcp, written, files, artifact, archive

    mcp, written, files, artifact, archive = asyncio.run(scenario())
    assert written == "pkg/mod.py"
    assert files == ["pkg/mod.py", "tests/test_mod.py"]
    assert artifact == {"path": "pkg/mod.py", "content": "X = 1\n"}
    assert (output_dir / "r1" / "pkg" / "mod.py").read_text() == "X = 1\n"
    assert sorted(zipfile.ZipFile(archive).namelist()) == ["r1/pkg/mod.py", "r1/tests/test_mod.py"]
    assert [e.tool for e in mcp.trace.events] == ["write_file", "write_file", "list_files", "read_file", "zip_project"]


def test_workspace_rejects_escape_and_missing_files_over_mcp(output_dir):
    """Escaping paths and missing files come back as clear tool errors, and nothing is written."""
    async def scenario():
        """Try an escaping write and a missing read."""
        async with MCPClient(["workspace"], caller="debugger") as mcp:
            with pytest.raises(MCPToolError, match=r"\.\."):
                await mcp.call("workspace", "write_file", {"run_id": "r2", "path": "../evil.py", "content": "x"})
            with pytest.raises(MCPToolError, match="does not exist"):
                await mcp.call("workspace", "list_files", {"run_id": "r2"})
            await mcp.call("workspace", "write_file", {"run_id": "r2", "path": "ok.py", "content": "x"})
            with pytest.raises(MCPToolError, match="no file"):
                await mcp.call("workspace", "read_file", {"run_id": "r2", "path": "missing.py"})

    asyncio.run(scenario())
    assert not (output_dir / "evil.py").exists()


def test_list_and_zip_skip_symlinks(output_dir, tmp_path):
    """Generated code can plant symlinks; list_files and zip_project must never follow them out."""
    from servers import workspace_server as ws

    run = run_dir("r3", create=True)
    (run / "real.py").write_text("ok")
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET")
    os.symlink(secret, run / "leak.txt")
    os.symlink(tmp_path, run / "leakdir")
    assert ws.list_files("r3") == ["real.py"]
    with zipfile.ZipFile(ws.zip_project("r3")) as zf:
        assert zf.namelist() == ["r3/real.py"]
        assert all(b"TOP SECRET" not in zf.read(n) for n in zf.namelist())
