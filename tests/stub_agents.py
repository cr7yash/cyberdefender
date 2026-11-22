# Author: Yash Srivastava (90811621)
# File: tests/stub_agents.py — minimal stand-ins for the four planning/codegen agents, for pipeline tests
"""Stub agent server (``python -m tests.stub_agents``) with the same tools as the real agents.

It exposes ``analyze``, ``design``, ``write_module``, ``write_tests`` and ``fix`` with the argument names in
docs/agents.md. Each tool makes one ``chat()`` call (FakeLLM via ``AI_CODER_FAKE_LLM``) whose reply
is the result JSON itself; ``write_module`` and ``write_tests`` save the file through the real
workspace server, like the real agents. No prompts, no retries: this only exercises the pipeline.
"""
import json

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from common.llm_client import chat
from common.mcp_client import MCPClient
from common.schemas import AgentResult, ArchitecturePlan, DebugResult, FileArtifact, Spec

server = MCPServer("stub_agents", log_level="WARNING")


def _ask(agent: str, user: str, use_cache: bool) -> tuple[dict, object]:
    """Make one LLM call and parse its JSON reply.

    Args:
        agent: agent name (selects the FakeLLM script entry).
        user: the user message.
        use_cache: passed to chat().

    Returns:
        (parsed JSON, usage).

    Raises:
        ToolError: if the reply is not JSON.
    """
    reply = chat("stub", user, agent, json_mode=True, use_cache=use_cache)
    try:
        return json.loads(reply.text), reply.usage
    except ValueError as exc:
        raise ToolError(f"{agent} returned invalid JSON") from exc


async def _save(caller: str, run_id: str, artifact: FileArtifact) -> list:
    """Save a file through the workspace server, as the real coder/tester do.

    Args:
        caller: agent name for the trace.
        run_id: run folder.
        artifact: file to write.

    Returns:
        The trace events of the save.
    """
    async with MCPClient(["workspace"], caller=caller) as mcp:
        await mcp.call("workspace", "write_file", {"run_id": run_id, "path": artifact.path, "content": artifact.content})
    return mcp.trace.events


@server.tool()
def analyze(description: str, requirements: str, use_cache: bool = True) -> AgentResult:
    """Return the scripted Spec.

    Args:
        description: software description.
        requirements: requirements text.
        use_cache: passed to chat().

    Returns:
        AgentResult with a Spec.
    """
    data, usage = _ask("requirements", description + "\n" + requirements, use_cache)
    return AgentResult(result=Spec.model_validate(data).model_dump(), usage=usage)


@server.tool()
def design(spec_json: str, use_cache: bool = True) -> AgentResult:
    """Return the scripted ArchitecturePlan.

    Args:
        spec_json: the Spec as JSON.
        use_cache: passed to chat().

    Returns:
        AgentResult with an ArchitecturePlan.
    """
    data, usage = _ask("architect", spec_json, use_cache)
    return AgentResult(result=ArchitecturePlan.model_validate(data).model_dump(), usage=usage)


@server.tool()
async def write_module(run_id: str, module_plan_json: str, spec_slice_json: str, interfaces_json: str,
                       use_cache: bool = True) -> AgentResult:
    """Return the next scripted source file and save it through the workspace.

    Args:
        run_id: run folder.
        module_plan_json: this module's plan.
        spec_slice_json: the module's features.
        interfaces_json: every module's signatures.
        use_cache: passed to chat().

    Returns:
        AgentResult with the FileArtifact and the save's trace.
    """
    data, usage = _ask("coder", json.dumps([module_plan_json, spec_slice_json, interfaces_json]), use_cache)
    artifact = FileArtifact.model_validate(data)
    return AgentResult(result=artifact.model_dump(), usage=usage, trace=await _save("coder", run_id, artifact))


@server.tool()
async def write_tests(run_id: str, module_plan_json: str, acceptance_criteria_json: str,
                      use_cache: bool = True) -> AgentResult:
    """Return the next scripted test file and save it through the workspace.

    Args:
        run_id: run folder.
        module_plan_json: this module's plan.
        acceptance_criteria_json: the module's acceptance criteria.
        use_cache: passed to chat().

    Returns:
        AgentResult with the FileArtifact and the save's trace.
    """
    data, usage = _ask("tester", module_plan_json + acceptance_criteria_json, use_cache)
    artifact = FileArtifact.model_validate(data)
    return AgentResult(result=artifact.model_dump(), usage=usage, trace=await _save("tester", run_id, artifact))


@server.tool()
async def fix(run_id: str, failures_json: str, file_paths_json: str, use_cache: bool = True) -> AgentResult:
    """Return the next scripted DebugResult and save its changed files through the workspace.

    Args:
        run_id: run folder.
        failures_json: the failing tests of one test file.
        file_paths_json: the test file and the module it tests.
        use_cache: passed to chat().

    Returns:
        AgentResult with a DebugResult and the saves' trace.
    """
    data, usage = _ask("debugger", failures_json + file_paths_json, use_cache)
    result = DebugResult.model_validate(data)
    trace = []
    for artifact in result.changed_files:
        trace += await _save("debugger", run_id, artifact)
    return AgentResult(result=result.model_dump(), usage=usage, trace=trace)


if __name__ == "__main__":
    server.run()
