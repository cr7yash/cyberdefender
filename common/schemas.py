# Author: Yash Srivastava (90811621)
# File: common/schemas.py — pydantic models for every JSON hand-off between agents
"""Shared data shapes.

Every MCP hand-off (orchestrator <-> agents <-> tool servers) is one of these models. Agent tools
are annotated ``-> AgentResult`` so FastMCP publishes an output schema; receivers read
``AgentResult.result`` back with the specific model's ``model_validate()``. Changing a field here
changes both owners' code, so agree on it first (see AGENTS.md).
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, computed_field


class Usage(BaseModel):
    """LLM usage for one call or a sum of calls.

    Attributes:
        calls: number of HTTP calls made to Ollama (retries and tool-loop steps included).
        prompt_tokens: tokens the model read (Ollama ``prompt_eval_count``).
        completion_tokens: tokens the model wrote (Ollama ``eval_count``).
        cache_hits: calls answered from the local cache (these add 0 calls and 0 tokens).
    """

    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cache_hits: int = 0

    @computed_field
    @property
    def total_tokens(self) -> int:
        """Return prompt plus completion tokens."""
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: Usage) -> Usage:
        """Return the field-by-field sum of two usages.

        Args:
            other: the usage to add.

        Returns:
            A new Usage; neither operand is changed.
        """
        return Usage(
            calls=self.calls + other.calls,
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            cache_hits=self.cache_hits + other.cache_hits,
        )


class AcceptanceCriterion(BaseModel):
    """One testable acceptance criterion.

    Attributes:
        id: stable id such as ``FR6-AC2``; tests put it in their names.
        text: what must be true, written so a test can check it.
    """

    id: str
    text: str


class Feature(BaseModel):
    """One functional requirement of the app being generated.

    Attributes:
        id: requirement id such as ``FR6``.
        name: short name, e.g. ``Password manager``.
        description: what the feature does.
        acceptance_criteria: the criteria tests check for this feature.
    """

    id: str
    name: str
    description: str = ""
    acceptance_criteria: list[AcceptanceCriterion] = Field(default_factory=list)


class Spec(BaseModel):
    """Structured spec produced by the requirements agent.

    Attributes:
        app_name: name of the app, e.g. ``CyberDefender``.
        summary: one-paragraph description.
        features: functional requirements with acceptance criteria.
        constraints: non-functional requirements (e.g. ``runs offline``).
    """

    app_name: str
    summary: str = ""
    features: list[Feature] = Field(default_factory=list)
    constraints: list[str] = Field(default_factory=list)


class ModulePlan(BaseModel):
    """Plan for one source module, produced by the architect agent.

    The coder for this module gets the spec features listed in ``features`` plus the signatures
    of the modules built before it (signatures only, never code). The CLI is built last, so a
    module can import only earlier ones and imports cannot form a cycle.

    Attributes:
        path: file path inside the generated project, e.g. ``cyberdefender/vault.py``.
        purpose: one-line purpose.
        functions: exact public signatures without ``def``, e.g. ``add(name: str, secret: str) -> None``.
        features: ids of the features this module implements, e.g. ``["FR6"]``.
        records: dict shapes this module reads or writes, by name, e.g.
            ``{"event": "dict: timestamp (str), ip (str), event_type (str)"}``. The orchestrator adds the
            plan's shared records before the coder and tester see it, so every module uses the same keys.
    """

    path: str
    purpose: str
    functions: list[str] = Field(default_factory=list)
    features: list[str] = Field(default_factory=list)
    records: dict[str, str] = Field(default_factory=dict)


class ArchitecturePlan(BaseModel):
    """File plan for the whole generated project.

    Attributes:
        modules: every module to generate.
        entry_point: path of the CLI module, e.g. ``cyberdefender/cli.py``.
        records: dicts passed between modules, by name, with their exact keys and value types taken
            from the acceptance criteria (same format as ``ModulePlan.records``).
    """

    modules: list[ModulePlan]
    entry_point: str
    records: dict[str, str] = Field(default_factory=dict)


class FileArtifact(BaseModel):
    """One generated file.

    Attributes:
        path: path relative to the run folder.
        content: full file text.
    """

    path: str
    content: str


class TestFailure(BaseModel):
    """One failing or erroring test.

    Attributes:
        test: pytest node id, e.g. ``tests/test_vault.py::test_fr6_ac1_add``.
        message: failure output, trimmed to save tokens.
    """

    __test__ = False  # stop pytest from collecting this class

    test: str
    message: str


class TestReport(BaseModel):
    """Result of one pytest run.

    Attributes:
        passed: number of passing tests.
        failed: number of failing tests.
        errors: number of tests that errored (e.g. import errors).
        failures: details for failed and errored tests.
    """

    __test__ = False  # stop pytest from collecting this class

    passed: int = 0
    failed: int = 0
    errors: int = 0
    failures: list[TestFailure] = Field(default_factory=list)


class DebugResult(BaseModel):
    """What the debugger agent returns after one repair round.

    Attributes:
        changed_files: every file the debugger rewrote (source or test).
        tests_pass: whether the failing tests passed on the debugger's last re-run.
    """

    changed_files: list[FileArtifact] = Field(default_factory=list)
    tests_pass: bool = False


class AppRun(BaseModel):
    """Result of running the generated CLI once (test_runner ``run_app``).

    Attributes:
        exit_code: process exit code (non-zero on error or timeout).
        stdout: standard output, trimmed.
        stderr: standard error, trimmed.
    """

    exit_code: int
    stdout: str = ""
    stderr: str = ""


class TraceEvent(BaseModel):
    """One MCP tool call, as recorded by common/mcp_client.py.

    Attributes:
        caller: who made the call: ``orchestrator`` or a short agent name such as ``debugger``.
        server: short name of the MCP server called, e.g. ``workspace``, ``test_runner``, ``coder``.
        tool: tool name, e.g. ``write_file``.
        arg_bytes: size of the JSON arguments sent.
        latency_ms: wall time of the call.
        usage: LLM usage the call reported, if it was an agent call.
        error: error message if the call failed.
    """

    caller: str
    server: str
    tool: str
    arg_bytes: int = 0
    latency_ms: float = 0.0
    usage: Usage | None = None
    error: str | None = None


class AgentResult(BaseModel):
    """What every agent tool returns.

    Attributes:
        result: the agent's output as JSON (e.g. a dumped Spec or FileArtifact).
        usage: LLM usage of every call the agent made for this result.
        trace: MCP calls the agent itself made to tool servers.
    """

    result: Any
    usage: Usage = Field(default_factory=Usage)
    trace: list[TraceEvent] = Field(default_factory=list)


class RunResult(BaseModel):
    """Everything one pipeline run produced; returned to the UI and saved as ``result.json``.

    Attributes:
        run_id: folder name under ``output/``.
        spec: the requirements agent's spec (None if that step failed).
        plan: the architect's plan (None if that step failed).
        files: every file in the run folder (relative paths).
        test_report: result of the last test run (after any repair rounds).
        test_rounds: one TestReport per test run: index 0 before repairs, then one per repair round.
        fr_subset: the FR ids the run was limited to (demo mode); empty means all.
        app_args: the CLI arguments the generated app was run with ([] if not run).
        app_run: result of running the generated app once (None if not run).
        usage_by_agent: LLM usage per agent (short names).
        totals: LLM usage of the whole run.
        calls_by_server: MCP tool calls per server.
        trace: every MCP call, in the order calls finished.
        zip_path: absolute path of the downloadable zip ("" if not made).
        stage_seconds: wall time per stage, e.g. ``{"requirements": 12.3, "coder": 95.0}``.
        errors: agent failures the run continued past (or stopped at), as ``"<agent>: <message>"``.
    """

    run_id: str
    spec: Spec | None = None
    plan: ArchitecturePlan | None = None
    files: list[str] = Field(default_factory=list)
    test_report: TestReport = Field(default_factory=TestReport)
    test_rounds: list[TestReport] = Field(default_factory=list)
    fr_subset: list[str] = Field(default_factory=list)
    app_args: list[str] = Field(default_factory=list)
    app_run: AppRun | None = None
    usage_by_agent: dict[str, Usage] = Field(default_factory=dict)
    totals: Usage = Field(default_factory=Usage)
    calls_by_server: dict[str, int] = Field(default_factory=dict)
    trace: list[TraceEvent] = Field(default_factory=list)
    zip_path: str = ""
    stage_seconds: dict[str, float] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
