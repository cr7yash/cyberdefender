# Author: Praharsha Nelaturi (94725656)
# File: agents/debugger_agent.py — MCP agent that repairs failing tests with an LLM tool-calling loop
"""Debugger agent (``python -m agents.debugger_agent``, stdio MCP server).

Tool ``fix(run_id, failures_json, file_paths_json, use_cache)`` gets the failures of one test file and
the files involved (``[test_file, module_file]``, plus the module where the traceback ends when that is
another one) and returns an ``AgentResult`` with a ``DebugResult`` (the files it changed, and whether
the failing tests passed on its last run).

How it works: the agent reads the files through the workspace server and puts them, with the trimmed
failure messages, in the first prompt. Then the LLM (the tool-calling model from config.yaml) runs a
**bounded tool loop**: it picks ``read_file``, ``replace_in_file`` (a small exact edit, the cheap and
reliable choice for an 8B model), ``write_file`` (a whole short file) or ``run_pytest``, and the agent
forwards each call to the real MCP tool servers. It may fix the source module *or* the test, whichever
is wrong. A tool call cut off at the token cap is answered with a hint to make a smaller edit instead
of ending the loop. The loop stops when the failing tests pass, when the model stops calling tools, or
after ``pipeline.max_tool_calls_per_round`` tool calls (a cut-off call counts as one). Every LLM step
counts in usage, and every MCP call is in the trace. Only the given files can be read or written.
"""
from __future__ import annotations

import json
import re
from typing import Any

import anyio
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import ValidationError

from agents.codegen import HEADER, add_future_annotations, add_missing_docstrings, strip_fences, syntax_problem
from common.config import load_config
from common.llm_client import LLMError, chat, tool_message
from common.mcp_client import MCPClient, MCPToolError
from common.schemas import AgentResult, DebugResult, FileArtifact, TestFailure, TestReport, Usage

AGENT = "debugger"
MESSAGE_CHARS = 600
server = MCPServer(AGENT, instructions="Repair failing generated tests with a bounded tool loop.",
                   log_level="WARNING")

SYSTEM = (
    "You fix failing pytest tests in a generated Python project. You get the failures and the files "
    "involved: the test file, the module it tests, and maybe the module where the traceback ends. Decide "
    "which one is wrong. The acceptance criterion in the test's name and docstring is the truth: fix the "
    "module when it breaks the criterion, fix the test when the test expects something the criterion "
    "does not say or calls the module wrongly. Make small edits with replace_in_file (old must be copied "
    "exactly from the file and appear once, e.g. add a missing import); use write_file only to rewrite a "
    "short file. Then run_pytest to check. Stop calling tools when the tests pass."
)

TOOLS = [
    {"type": "function", "function": {
        "name": "read_file", "description": "Read one of the files involved.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}}},
    {"type": "function", "function": {
        "name": "replace_in_file",
        "description": "Replace one exact snippet of a file (it must appear exactly once) with new text.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "old": {"type": "string"},
                                                        "new": {"type": "string"}},
                       "required": ["path", "old", "new"]}}},
    {"type": "function", "function": {
        "name": "write_file", "description": "Replace a whole (short) file with its complete new content.",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                       "required": ["path", "content"]}}},
    {"type": "function", "function": {
        "name": "run_pytest", "description": "Re-run the failing tests and get the new results.",
        "parameters": {"type": "object", "properties": {}}}},
]
_TOOL_NAMES = {t["function"]["name"] for t in TOOLS}
CUT_OFF_HINT = ("Your tool call was not valid JSON: it was cut off at the length limit, so nothing was done. "
                "Do not send whole files. Use replace_in_file with a small change (a few lines).")
_JSON_OBJECT = re.compile(r"\{.*\}", re.DOTALL)


def text_tool_calls(text: str) -> list[dict[str, Any]]:
    """Read tool calls a model wrote as JSON text instead of real ``tool_calls``.

    Some local models answer ``{"name": "run_pytest", "arguments": {}}`` in the message text.

    Args:
        text: the assistant's text.

    Returns:
        Calls as ``{"name", "arguments"}`` for known tools; empty if none were found.
    """
    match = _JSON_OBJECT.search(text or "")
    if not match:
        return []
    try:
        data = json.loads(match.group(0))
    except ValueError:
        return []
    items = data if isinstance(data, list) else [data]
    calls = []
    for item in items:
        if isinstance(item, dict) and item.get("name") in _TOOL_NAMES:
            args = item.get("arguments", item.get("parameters", {}))
            calls.append({"name": item["name"], "arguments": args if isinstance(args, dict) else {}})
    return calls


def looks_like_tool_call(text: str) -> bool:
    """Tell whether a reply tried to call a tool in its text (used when the JSON did not parse).

    Args:
        text: the assistant's text.

    Returns:
        True if it starts like a JSON object or names one of the tools.
    """
    body = (text or "").lstrip()
    return body.startswith("{") or any(f'"{name}"' in body for name in _TOOL_NAMES)


def keep_header(new: str, old: str) -> str:
    """Make a rewritten file keep the original header lines and docstrings.

    Args:
        new: the content the model wants to write.
        old: the file's current content.

    Returns:
        ``new`` with the old ``# Generated by``/``# File:`` lines on top (once) and docstrings added
        where missing.
    """
    header = [line for line in old.splitlines()[:2] if line.startswith(("# Generated by", "# File:"))]
    if not header:
        header = [HEADER]
    body = new.splitlines()
    while body and (body[0].startswith(("# Generated by", "# File:")) or not body[0].strip()):
        body.pop(0)
    return add_missing_docstrings(add_future_annotations("\n".join(header + body) + "\n"))


def report_summary(report: TestReport) -> dict[str, Any]:
    """Shrink a test report for the model.

    Args:
        report: the test runner's report.

    Returns:
        Counts plus each failure's test id and a trimmed message.
    """
    return {"passed": report.passed, "failed": report.failed, "errors": report.errors,
            "failures": [{"test": f.test, "message": f.message[-MESSAGE_CHARS:]} for f in report.failures]}


def build_prompt(failures: list[TestFailure], files: dict[str, str]) -> str:
    """Write the first user message: failures, then each file's content.

    Args:
        failures: the failing tests of one test file.
        files: path -> current content of the test file and the module.

    Returns:
        The prompt text.
    """
    lines = ["Failing tests:"]
    lines += [f"- {f.test}\n{f.message[-MESSAGE_CHARS:]}" for f in failures]
    for path, content in files.items():
        lines.append(f"\nFile {path}:\n```python\n{content}```")
    lines.append("\nFix the wrong file with write_file, then run_pytest.")
    return "\n".join(lines)


class _Session:
    """One repair round: the allowed files, the MCP client, and what changed."""

    def __init__(self, mcp: MCPClient, run_id: str, failures: list[TestFailure], files: dict[str, str]):
        """Start a round.

        Args:
            mcp: client connected to the workspace and test_runner servers.
            run_id: the run folder.
            failures: the failing tests (their ids are what run_pytest re-runs).
            files: path -> current content of the two files involved.
        """
        self.mcp = mcp
        self.run_id = run_id
        self.test_ids = sorted({f.test for f in failures if not f.test.startswith("(")})
        self.files = files
        self.changed: dict[str, str] = {}
        self.report: TestReport | None = None
        self.dirty = False  # written since the last test run

    def passed(self) -> bool:
        """Tell whether the last test run was clean.

        Returns:
            True if the last run had no failures and no errors.
        """
        return self.report is not None and self.report.failed == 0 and self.report.errors == 0

    async def run_tests(self) -> TestReport:
        """Re-run the failing tests through the test_runner server.

        Returns:
            The new report.
        """
        data = await self.mcp.call("test_runner", "run_pytest", {"run_id": self.run_id, "test_ids": self.test_ids})
        self.report = TestReport.model_validate(data)
        self.dirty = False
        return self.report

    async def execute(self, name: str, args: dict[str, Any]) -> str:
        """Run one tool the model asked for and describe the result for the model.

        Args:
            name: ``read_file``, ``replace_in_file``, ``write_file`` or ``run_pytest``.
            args: the call's arguments.

        Returns:
            Text (or JSON text) to send back as the tool message.
        """
        path = str(args.get("path", "")).strip().removeprefix("./")
        if name in ("read_file", "replace_in_file", "write_file") and path not in self.files:
            return f"error: only these files can be used: {sorted(self.files)}"
        try:
            if name == "read_file":
                data = await self.mcp.call("workspace", "read_file", {"run_id": self.run_id, "path": path})
                return FileArtifact.model_validate(data).content
            if name == "replace_in_file":
                return await self._replace(path, str(args.get("old", "")), str(args.get("new", "")))
            if name == "write_file":
                return await self._save(path, keep_header(strip_fences(str(args.get("content", ""))),
                                                          self.files[path]))
            if name == "run_pytest":
                return json.dumps(report_summary(await self.run_tests()))
        except MCPToolError as exc:
            return f"error: {exc}"
        return f"error: unknown tool {name!r}; use read_file, replace_in_file, write_file or run_pytest"

    async def _replace(self, path: str, old: str, new: str) -> str:
        """Apply one small edit: replace a snippet that appears exactly once.

        Args:
            path: one of the allowed files.
            old: text copied from the file.
            new: the text to put in its place.

        Returns:
            A confirmation, or why nothing was changed (snippet missing or not unique, syntax error).
        """
        content = self.files[path]
        count = content.count(old) if old else 0
        if count == 0:
            return f"error: not changed, the old text was not found in {path}; copy it exactly from the file"
        if count > 1:
            return f"error: not changed, the old text appears {count} times in {path}; include more lines"
        return await self._save(path, content.replace(old, new, 1))

    async def _save(self, path: str, code: str) -> str:
        """Write a changed file through the workspace after checking that it parses.

        Args:
            path: one of the allowed files.
            code: its complete new content.

        Returns:
            A short confirmation, or the syntax error (nothing is written then).
        """
        problem = syntax_problem(code)
        if problem:
            return f"error: not written, {problem}"
        await self.mcp.call("workspace", "write_file", {"run_id": self.run_id, "path": path, "content": code})
        self.files[path] = self.changed[path] = code
        self.dirty = True
        return f"wrote {path} ({len(code.splitlines())} lines)"


async def repair(run_id: str, failures: list[TestFailure], paths: list[str], use_cache: bool = True,
                 max_tool_calls: int | None = None) -> tuple[DebugResult, Usage, list]:
    """Run one bounded repair round (the work behind the ``fix`` tool).

    Args:
        run_id: the run folder.
        failures: the failing tests of one test file.
        paths: ``[test_file, module_file]``.
        use_cache: let repeated LLM requests come from the cache.
        max_tool_calls: tool-call limit; None reads ``pipeline.max_tool_calls_per_round`` from config.

    Returns:
        (DebugResult, usage of every LLM step, trace of every MCP call the agent made).

    Raises:
        ToolError: if the LLM cannot be reached.
    """
    limit = max_tool_calls if max_tool_calls is not None else \
        int(load_config().get("pipeline", {}).get("max_tool_calls_per_round", 4))
    usage = Usage()
    async with MCPClient(["workspace", "test_runner"], caller=AGENT) as mcp:
        files = {}
        for path in paths:
            try:
                data = await mcp.call("workspace", "read_file", {"run_id": run_id, "path": path})
                files[path] = FileArtifact.model_validate(data).content
            except MCPToolError:
                files[path] = ""  # e.g. the coder failed; the model may still write it
        session = _Session(mcp, run_id, failures, files)
        history: list[dict[str, Any]] = [{"role": "user", "content": build_prompt(failures, files)}]
        used = 0
        while used < limit and not session.passed():
            try:
                reply = await anyio.to_thread.run_sync(
                    lambda: chat(SYSTEM, "", AGENT, tools=TOOLS, messages=history, use_cache=use_cache))
            except LLMError as exc:
                raise ToolError(f"{AGENT}: {exc}") from exc
            usage = usage + reply.usage
            calls = reply.tool_calls or text_tool_calls(reply.text)
            if not calls and looks_like_tool_call(reply.text):
                # A tool call cut off at the token cap (usually a whole file): say so and go on. It
                # uses up one tool call, so the loop stays bounded.
                used += 1
                history.append({"role": "assistant", "content": reply.text[:300] + " …(cut off)"})
                history.append({"role": "user", "content": CUT_OFF_HINT})
                continue
            if not calls:
                break  # the model says it is done
            calls = calls[:limit - used]
            history.append({"role": "assistant", "content": reply.text if reply.tool_calls else "",
                            "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}}
                                           for c in calls]})
            for call in calls:
                used += 1
                history.append(tool_message(call["name"], await session.execute(call["name"], call["arguments"])))
                if call["name"] == "run_pytest" and session.passed():
                    break
        if session.dirty or (session.changed and session.report is None):
            await session.run_tests()  # report on the last write, even if the model did not re-run
        trace = list(mcp.trace.events)
    changed = [FileArtifact(path=p, content=c) for p, c in session.changed.items()]
    return DebugResult(changed_files=changed, tests_pass=session.passed()), usage, trace


def _parse_inputs(failures_json: str, file_paths_json: str) -> tuple[list[TestFailure], list[str]]:
    """Parse and validate the tool's JSON arguments.

    Args:
        failures_json: list of ``{"test", "message"}`` as JSON.
        file_paths_json: list of file paths as JSON.

    Returns:
        (failures, paths).

    Raises:
        ToolError: if an argument is not valid JSON of the expected shape.
    """
    try:
        failures = [TestFailure.model_validate(f) for f in json.loads(failures_json or "[]")]
        paths = json.loads(file_paths_json or "[]")
    except (ValidationError, ValueError, TypeError) as exc:
        raise ToolError(f"debugger: invalid arguments ({' '.join(str(exc).split())[:200]})") from exc
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise ToolError("debugger: file_paths_json must be a non-empty JSON list of paths")
    return failures, paths


@server.tool()
async def fix(run_id: str, failures_json: str, file_paths_json: str, use_cache: bool = True) -> AgentResult:
    """Repair the failing tests of one test file with a bounded LLM tool loop.

    Args:
        run_id: the run folder.
        failures_json: the failing tests as a JSON list of ``{"test", "message"}``.
        file_paths_json: ``[test_file, module_file]`` as JSON; only these can be read or written.
        use_cache: let repeated LLM requests come from the cache (0 calls, 0 tokens).

    Returns:
        AgentResult with a DebugResult (changed files, whether the failing tests now pass), the usage
        of every loop step, and the trace of every workspace and test_runner call.

    Raises:
        ToolError: for invalid arguments or an unreachable LLM.
    """
    failures, paths = _parse_inputs(failures_json, file_paths_json)
    result, usage, trace = await repair(run_id, failures, paths, use_cache)
    return AgentResult(result=result.model_dump(), usage=usage, trace=trace)


if __name__ == "__main__":
    server.run()
