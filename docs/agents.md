<!-- Author: Praharsha Nelaturi (94725656) -->
<!-- File: docs/agents.md — agent and tool server roles, MCP tools, hand-off JSON and collaboration pattern -->

# Agents and tool servers

AI Coder has five agents and two tool servers. Each one is its own process and talks MCP over stdio.
The orchestrator (`orchestrator/pipeline.py`) is the only MCP client that calls the agents. Agents that
need tools are MCP clients too, of the tool servers they are allowed to use. All MCP calls go through
`common/mcp_client.py`, so every call lands in the trace, and every agent tool returns
`AgentResult(result, usage, trace)`.

The JSON examples below show the shape of each hand-off. The exact field names are defined in
`common/schemas.py`; if the two ever differ, `schemas.py` wins and this file gets updated.

Agents and servers go by short names everywhere outside file names: `requirements`, `architect`,
`coder`, `tester`, `debugger`, `workspace`, `test_runner`. These are the `config.yaml` keys, the
`usage.json` rows and the trace's `caller`/`server` values. Files keep their suffix
(`agents/coder_agent.py`, `servers/workspace_server.py`).

## Collaboration pattern: orchestrator–worker with tool-using workers

This is a hub and spoke design. The orchestrator decides the order of work, passes structured JSON from
one agent to the next, and adds up usage and trace. Workers never call each other.

Why we chose it over agents calling each other directly:

- **One place for control.** Order, retries, the repair-round limit and the FR subset (demo mode) live
  in the orchestrator. In a peer-to-peer mesh each agent would need to know who comes next and when to stop.
- **Fewer tokens.** Each agent gets only the slice of context its step needs (for example the coder
  sees one module's plan, that module's features, and the signatures of the other modules, never
  their code). Peers forwarding
  messages tend to pass whole histories along.
- **Easy to trace and debug.** Every hand-off goes through one client, so the MCP trace shows the whole
  run in order, and usage is summed in one place.
- **Real tool use stays.** Workers are not just prompts: the coder, tester and debugger call tool
  servers themselves over MCP, and the debugger's LLM picks which tools to call.

The cost is that the orchestrator is a single point of failure and runs steps one after another; for a
pipeline whose steps depend on each other's output, that is acceptable.

## Summary

| Component (file) | Short name | Kind | MCP tools it exposes | MCP tools it calls | LLM |
|---|---|---|---|---|---|
| `agents/requirements_agent.py` | `requirements` | agent | `analyze` | none | yes (JSON mode) |
| `agents/architect_agent.py` | `architect` | agent | `design` | none | yes (JSON mode) |
| `agents/coder_agent.py` | `coder` | agent | `write_module` | `workspace.write_file` | yes |
| `agents/tester_agent.py` | `tester` | agent | `write_tests` | `workspace.write_file` | yes |
| `agents/debugger_agent.py` | `debugger` | agent | `fix` | `workspace.read_file`, `workspace.write_file`, `test_runner.run_pytest` (chosen by the LLM) | yes (tool calling) |
| `servers/workspace_server.py` | `workspace` | tool server | `write_file`, `read_file`, `list_files`, `zip_project` | none | no |
| `servers/test_runner_server.py` | `test_runner` | tool server | `run_pytest`, `run_app` | none | no |

Every agent tool also takes `use_cache` (default `true`). With the cache on, a repeated input costs no
LLM call and counts as a cache hit.

## Agents

### requirements (`agents/requirements_agent.py`)

- **Role:** turns the free-text description and requirements into a structured spec.
- **Exposes:** `analyze(description, requirements, use_cache=True) -> AgentResult`
- **Calls:** no tool servers (pure reasoning). Validates the LLM's JSON with pydantic and retries once on
  invalid JSON; the retry's usage counts.
- **Output (`result`, a `Spec`):**
  ```json
  {
    "app_name": "CyberDefender",
    "summary": "...",
    "features": [
      {"id": "FR6", "name": "Password manager", "description": "...",
       "acceptance_criteria": [{"id": "FR6-AC2", "text": "The vault file contains no plaintext password."}]}
    ],
    "constraints": ["Python 3.11+", "offline", "stdlib + scikit-learn + cryptography"]
  }
  ```
  Acceptance criteria live inside their feature, so a feature and its tests always travel together.

### architect (`agents/architect_agent.py`)

- **Role:** splits the spec into at most 12 Python modules (the CLI entry point is one of them), with
  exact signatures and the shared records.
- **Exposes:** `design(spec_json, use_cache=True) -> AgentResult`
- **Calls:** no tool servers.
- **Output (`result`, an `ArchitecturePlan`):**
  ```json
  {
    "modules": [
      {"path": "cyberdefender/vault.py", "purpose": "Encrypted password vault (FR6)",
       "functions": ["add(vault_path: str, master: str, service: str, username: str, password: str) -> None",
                     "get(vault_path: str, master: str, service: str) -> dict"],
       "features": ["FR6"]}
    ],
    "entry_point": "cyberdefender/cli.py",
    "records": {"event": "dict: type (str: 'failed_login' | 'successful_login'), user (str), src_ip (str), timestamp (datetime)"}
  }
  ```
  Signatures are written without `def`. `features` lists the FR ids the module implements; the
  orchestrator uses it to give the coder and tester only those features. `records` names every dict
  passed between modules, with its exact keys and value types from the acceptance criteria. A plan
  whose signatures pass dicts but has no records is retried. The orchestrator copies the records into
  every module plan, so all coders and testers use the same keys.

### coder (`agents/coder_agent.py`)

- **Role:** writes one module's source code.
- **Exposes:** `write_module(run_id, module_plan_json, spec_slice_json, interfaces_json, use_cache=True) -> AgentResult`
- **Calls:** `workspace.write_file` to save the file it wrote.
- **Input:** this module's plan, the spec features listed in its `features` (with their acceptance
  criteria), the signatures (not code) of the modules built before it, and the shared records, shown
  as "use exactly these keys".
- **Output (`result`, a `FileArtifact`):** `{"path": "cyberdefender/vault.py", "content": "# Generated by AI Coder ..."}`.
  The file starts with `# Generated by AI Coder (Yash Srivastava, Praharsha Nelaturi)` and every function
  has a docstring.

### tester (`agents/tester_agent.py`)

- **Role:** writes pytest tests for one module from its interface and acceptance criteria.
- **Exposes:** `write_tests(run_id, module_plan_json, acceptance_criteria_json, use_cache=True) -> AgentResult`
- **Calls:** `workspace.write_file`.
- **Input:** the module's plan (signatures and shared records) and its acceptance criteria, never code.
- **Output (`result`, a `FileArtifact`):** `{"path": "tests/test_vault.py", "content": "..."}`. Tests use
  `tmp_path`, no network, and each test name holds its AC ID (`test_fr6_ac2_vault_has_no_plaintext`), so
  the UI can map tests back to requirements.

### debugger (`agents/debugger_agent.py`)

- **Role:** repairs failing tests. It may fix the source file or the test file, whichever is wrong.
- **Exposes:** `fix(run_id, failures_json, file_paths_json, use_cache=True) -> AgentResult`
- **Calls (chosen by the LLM in a tool loop):** `workspace.read_file`, `workspace.write_file`,
  `test_runner.run_pytest` (only the failing tests). The LLM sees four tools: `read_file`,
  `replace_in_file` (a small exact edit; the old text must appear once in the file), `write_file` (a
  whole short file) and `run_pytest`. `replace_in_file` is done by the agent and saved with
  `workspace.write_file`.
- **Limits:** at most 4 tool calls per round and 2 rounds per run (`config.yaml`); stops early when the
  failing tests pass. Every loop step's LLM call counts in usage, a tool call that does not parse
  included.
- **Checks:** a write that does not parse, or that removes a function or class the file already
  defines, is refused and the reason goes back to the model. Imports the write dropped but the code
  still uses are put back, and the reply names them. A tool call that does not parse gets a hint:
  "cut off, make a smaller edit" only when the reply reached the token cap, otherwise the JSON error.
  After each `fix`, the orchestrator re-runs the tests and writes the old files back if fewer tests
  pass, more error, or a failing test now hits a missing name (`NameError` or `ImportError`).
- **Input:** the failures of one test file (trimmed) and the files involved: the test file, its module,
  and the module where the traceback ends when that is another one. Only these can be read or written.
- **Output (`result`):** `{"changed_files": [FileArtifact, ...], "tests_pass": true}`

## Tool servers

### workspace (`servers/workspace_server.py`)

- **Role:** the only way agents touch the generated project on disk. All paths are confined to
  `output/<run_id>/`; `..` and absolute paths are rejected.
- **Exposes:** `write_file(run_id, path, content)`, `read_file(run_id, path)`, `list_files(run_id)`,
  `zip_project(run_id) -> zip path`.
- **Called by:** coder, tester, debugger, and the orchestrator (`zip_project`).

### test_runner (`servers/test_runner_server.py`)

- **Role:** runs the generated code.
- **Exposes:**
  - `run_pytest(run_id, test_ids=None, timeout_s=60) -> TestReport`:
    `{"passed": 18, "failed": 2, "errors": 0, "failures": [{"test": "tests/test_vault.py::test_fr6_ac3_wrong_master", "message": "..."}]}`
    (at most 3 failures per test file, each trimmed to 800 characters).
  - `run_app(run_id, entry_point, args, timeout_s=30) -> {"exit_code": 0, "stdout": "...", "stderr": "..."}`:
    runs `python -m <entry_point as module>` from the run folder (`cyberdefender/cli.py` runs
    `python -m cyberdefender.cli`). The orchestrator passes `ArchitecturePlan.entry_point`, so the
    architect must include the entry point module in `modules` for the coder to write it.
- **Called by:** debugger (`run_pytest` on failing tests) and the orchestrator (full `run_pytest`, `run_app`).

## Usage and trace on every result

```json
{
  "result": { "...": "agent-specific, see above" },
  "usage": {"calls": 2, "prompt_tokens": 1830, "completion_tokens": 640, "cache_hits": 0},
  "trace": [{"caller": "coder", "server": "workspace", "tool": "write_file",
             "arg_bytes": 4120, "latency_ms": 12, "usage": null, "error": null}]
}
```

Agent tools are annotated `-> AgentResult`, so MCPServer (mcp 2.x; formerly FastMCP) publishes an
output schema for each tool (visible in MCP Inspector). Errors the orchestrator should see are raised
as `ToolError("message")`, which reaches the caller with its message. The receiver reads `result` back with the matching model
(`Spec`, `ArchitecturePlan`, `FileArtifact`, `DebugResult`).

The orchestrator sums `usage` per agent and per run into `usage.json`, merges each `trace` into
`trace.json`, and the UI shows both.

## Sequence of one run

```mermaid
sequenceDiagram
    autonumber
    participant UI as Streamlit UI
    participant O as Orchestrator
    participant R as requirements
    participant A as architect
    participant C as coder
    participant T as tester
    participant D as debugger
    participant W as workspace
    participant X as test_runner

    UI->>O: description, requirements, use_cache, fr_subset
    O->>R: analyze(description, requirements)
    R-->>O: Spec (features, ACs with IDs, constraints)
    O->>A: design(spec)
    A-->>O: ArchitecturePlan (modules, signatures)
    loop each module
        O->>C: write_module(module plan, spec slice, interfaces)
        C->>W: write_file(source)
        C-->>O: FileArtifact + usage + trace
        O->>T: write_tests(module plan, ACs)
        T->>W: write_file(tests)
        T-->>O: FileArtifact + usage + trace
    end
    O->>X: run_pytest(run_id)
    X-->>O: TestReport
    opt tests failed (at most 2 rounds)
        O->>D: fix(failures, file paths)
        loop at most 4 tool calls, LLM picks each
            D->>W: read_file / write_file (write_file also for replace_in_file)
            D->>X: run_pytest(failing tests)
        end
        D-->>O: changed files + usage + trace
        O->>X: run_pytest(run_id)
        X-->>O: TestReport (pass rate for this round)
    end
    O->>X: run_app("cyberdefender/cli.py", ["scan", "inputs/samples/auth.log"])
    X-->>O: exit code, stdout, stderr
    O->>W: zip_project(run_id)
    W-->>O: zip path
    O-->>UI: files, test reports, app output, zip, usage.json, trace.json
```
