# AI Coder

A multi-agent system built on the **Model Context Protocol (MCP)**. You give it a software description
and its requirements in a web UI. Five LLM agents then plan the program, write the Python code, write
pytest tests for it, run the tests, and repair failures. The result is an executable project you can
run and download, together with a report of every LLM call and every MCP call the agents made.

The input app we use is **CyberDefender**, a small security toolkit (log analysis, rule-based and
anomaly detection, alerts, a password vault, file encryption, malware scanning). Its description and
requirements are in [`inputs/`](inputs/). We do not write CyberDefender by hand: the AI Coder generates it.

SWE270P final project by **Yash Srivastava** (90811621) and **Praharsha Nelaturi** (94725656).

---

## Quick start

**You need:** macOS or Linux, Python 3.11 or newer, [Ollama](https://ollama.com), and Node.js (only
for MCP Inspector). Everything runs locally. No paid API is used.

```bash
# 1. Local models (about 9 GB)
brew install ollama            # or see ollama.com for Linux
ollama serve &                 # keep it running
ollama pull qwen2.5-coder:7b   # requirements, architect, coder, tester
ollama pull llama3.1:8b        # debugger (needs real tool calls)

# 2. Python environment
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 3. Check the system (no Ollama needed: the tests use a fake LLM)
pytest -q
```

### Run the UI
```bash
streamlit run ui/app.py
```
1. Click **Load CyberDefender example**.
2. In the sidebar, pick a few FRs under **Demo mode** (for example FR1, FR2, FR9). Leave it empty to
   build every FR.
3. Turn **Use cache** off if every LLM call must really run and count.
4. Click **Generate**. The stages show live. When the run ends, the tabs show the code, the tests,
   the test results per repair round, the app output, the LLM usage, the agent trace, and a zip.

**Past runs** in the sidebar opens any finished run in `output/`, including the committed sample run.

### Run from the command line
```bash
python -m orchestrator.pipeline --fr FR1,FR2,FR9 --no-cache
```

| Flag | Meaning | Default |
|---|---|---|
| `--desc FILE` | software description | `inputs/cyberdefender_description.md` |
| `--req FILE` | requirements (markdown with `## FR<n>` sections) | `inputs/cyberdefender_requirements.md` |
| `--fr FR6,FR7` | demo mode: build only these FRs | all FRs |
| `--no-cache` | always call the model (for usage measurements) | cache on |
| `--samples DIR` | sample inputs copied into the run | `inputs/samples` |
| `--run "ARGS"` | command to run the generated app with after the tests | `scan inputs/samples/auth.log` |

Every run writes to `output/<run_id>/`: the generated package and tests, `result.json` (everything the
UI shows), `usage.json` (LLM usage per agent), `trace.json` (every MCP call) and a zip.

### Open one agent in MCP Inspector
Each agent and tool server is a real MCP server. To see one on its own:
```bash
PYTHONPATH=. mcp dev agents/coder_agent.py
```
`PYTHONPATH=.` is needed because the server imports `common/` and `agents/` from the repo root.

---

## Architecture

```mermaid
flowchart LR
    UI["Streamlit UI<br/>ui/app.py"] --> O["Orchestrator<br/>orchestrator/pipeline.py<br/>(MCP client)"]
    O -->|"analyze"| R["requirements"]
    O -->|"design"| A["architect"]
    O -->|"write_module"| C["coder"]
    O -->|"write_tests"| T["tester"]
    O -->|"fix"| D["debugger"]
    O -->|"run_pytest, run_app"| TR[("test_runner")]
    O -->|"list_files, zip_project"| W[("workspace")]
    C -->|"write_file"| W
    T -->|"write_file"| W
    D -->|"read_file, write_file"| W
    D -->|"run_pytest"| TR
```

Every box is its own process. The orchestrator starts each agent and tool server over **stdio** and
talks to it with an MCP client. The agents that use tools (coder, tester, debugger) are MCP servers
to the orchestrator **and** MCP clients of the tool servers.

### Collaboration pattern: orchestrator–worker
The orchestrator is the hub. It decides the order of work, passes structured JSON from one agent to
the next, and collects usage and trace. The agents never call each other.

Why this pattern and not agents talking to each other:
- **One place controls the order, retries and the token budget.** Each agent gets only the context
  its step needs, so no agent pays to read the whole conversation.
- **Easy to debug and to show.** Every hand-off is one MCP call with JSON in and JSON out, and it
  lands in the trace.
- **Workers still use tools themselves.** The coder and tester save their own files, and the debugger
  decides on its own which file to read, which to change, and when to re-run the tests.

### Agents
| Agent | File | MCP tool it offers | Tool servers it calls | Model |
|---|---|---|---|---|
| requirements | `agents/requirements_agent.py` | `analyze(description, requirements)` → Spec: features, acceptance criteria with IDs (`FR2-AC1`), constraints | none | qwen2.5-coder:7b |
| architect | `agents/architect_agent.py` | `design(spec_json)` → ArchitecturePlan: modules, exact function signatures, CLI entry point | none | qwen2.5-coder:7b |
| coder | `agents/coder_agent.py` | `write_module(...)` → one Python module | `workspace.write_file` | qwen2.5-coder:7b |
| tester | `agents/tester_agent.py` | `write_tests(...)` → one pytest file; each test name holds its AC ID | `workspace.write_file` | qwen2.5-coder:7b |
| debugger | `agents/debugger_agent.py` | `fix(run_id, failures, files)` → changed files | `workspace.read_file` / `write_file`, `test_runner.run_pytest`; the model picks the calls | llama3.1:8b |

### Tool servers
| Server | File | Tools |
|---|---|---|
| workspace | `servers/workspace_server.py` | `write_file`, `read_file`, `list_files`, `zip_project`. Paths are checked to stay inside `output/<run_id>/`. |
| test_runner | `servers/test_runner_server.py` | `run_pytest` (counts plus up to 3 short failure messages per test file), `run_app` (runs the generated CLI with a timeout) |

### One run, step by step
1. **requirements** turns the description and requirements into a JSON spec. It makes one small call
   per FR, so a long requirements file is never cut off.
2. **architect** plans the modules and their signatures. The CLI module is always the entry point.
3. For each module (CLI last): **coder** writes it and **tester** writes its tests. A coder sees only
   its own features and the signatures of the modules built before it, so imports cannot form a cycle.
4. **test_runner** runs all generated tests.
5. **Repair loop**, at most 2 rounds: for each failing test file, **debugger** gets only those failures
   and the files involved. It runs a tool loop of at most 4 tool calls (read, edit, re-run). It may
   fix the code or the test, whichever is wrong. After each fix that changed a file, all tests run
   again; if fewer pass, or as many pass but more tests error or a failing test now hits a missing
   name (`NameError`, `ImportError`: a rewrite dropped an import), the orchestrator writes the old
   files back and the progress line says why. All tests are re-run after each round.
6. **test_runner** runs the generated app once with a sample command.
7. **workspace** lists the files and builds the zip.

If an agent fails, the error is recorded and the run goes on where it can.

---

## MCP in this project
- **SDK:** the official `mcp` Python SDK 2.x. Servers use `MCPServer` (FastMCP's new name) and run
  over stdio with `server.run()`.
- **Clients:** every MCP call goes through `common/mcp_client.py`, both in the orchestrator and in
  the agents. It opens the stdio connections, records each call in the trace, and turns tool errors
  into Python exceptions.
- **Schemas:** agent tools return `AgentResult(result, usage, trace)`, typed in `common/schemas.py`,
  so MCP publishes each tool's input and output schema.
- **Errors:** a tool raises `ToolError(message)` when the caller should see the reason. The caller
  gets the message, and the run records it in `RunResult.errors`.

### Agent trace
Each MCP call is a trace event: caller, server, tool, argument size, latency, the usage it returned,
and the error if any. Agents send their own events back inside `AgentResult.trace`, so the trace
covers agent-to-tool calls as well as orchestrator-to-agent calls. It is saved as
`output/<run_id>/trace.json` and shown in the **Agent Trace** tab, with MCP calls counted per server.

## LLM usage tracking
- All model calls go through `common/llm_client.py`, which reads Ollama's `prompt_eval_count` and
  `eval_count` from every response (0 when Ollama leaves one out).
- **Every** HTTP call to Ollama counts: retries after invalid output and every step of the debugger's
  tool loop.
- Each agent returns `Usage(calls, prompt_tokens, completion_tokens, cache_hits)`. The orchestrator
  adds it up per agent and per run, writes `usage.json`, and the **LLM Usage** tab shows the table,
  the totals and a chart.
- A cached answer adds 1 to `cache_hits` and nothing to calls or tokens. That is why a warm-cache run
  shows 0 tokens.

### Token-efficiency tactics
- JSON hand-offs between agents, never chat transcripts.
- Per-module context: a coder gets only its features and earlier modules' signatures, never code.
- The requirements agent makes one short call per FR instead of one huge call.
- Repair is capped at 2 rounds and 4 tool calls per round, and gets only the failing tests, at most 3
  short messages per test file, with library frames removed from tracebacks.
- A completion-token cap per agent and temperature 0.2 (`config.yaml`).
- A response cache keyed on agent, model and input (`.cache/`), with a **Use cache** switch in the UI.

---

## Results so far
Measured on an Apple Silicon Mac, model on the GPU, cache off, demo mode with FR1, FR2 and FR9. Full
tables and the reasons behind every change are in [`docs/results.md`](docs/results.md).

| | Run 1 | Run 3 | Run 4 | Run 5 (`output/sample_run`) |
|---|---|---|---|---|
| Wall time | 1,449 s | 737 s | 1,158 s | 1,484 s |
| LLM calls | 27 | 26 | 31 | 31 |
| Tokens (prompt + output) | 69,138 | 65,932 | 92,376 | 104,010 |
| Generated tests (passed / failed / errors) | 0 / 7 / 3 | 3 / 18 / 0 | 3 / 18 / 0 | **4 / 20 / 0** |
| App (`scan auth.log`) exit code | — | 2 | 1 | **0** |

From run 1 to run 3 the time halved and the generated test files went from failing to import to
running. From run 4 on, the debugger's tool calls parse and it edits files, so runs take longer and
the debugger uses about 80% of the tokens. Run 5 adds shared records: modules now agree on dict keys
and the app runs to the end, but most tests still fail on values (`'Failed'` vs `'failed_login'`).
Details, and what comes next, are in `docs/results.md`.

---

## Demo plan
A cache-off run of 3 FRs takes about 25 minutes, too long to wait for on stage. So the live demo has
three parts, and the order is chosen so nothing depends on the model being fast.

**Before the demo (same day)**
1. `ollama serve`, then load both models once so the first call is not slow.
2. In the UI, run the exact demo input (CyberDefender example, the chosen FRs) with **Use cache on**.
   This fills the cache (about 25 minutes for 3 FRs). Then run it once more and check that it takes
   seconds and shows 0 LLM calls. Any change to the inputs, the FRs, a prompt or a model misses the cache.
3. Check that `output/sample_run` opens under **Past runs**.

**During the demo**
| Step | What we show | Time | Who |
|---|---|---|---|
| 1 | Load the example, pick the FRs, **Generate** with the cache on. Every stage runs for real over MCP; LLM answers come from the cache, tests and the app run for real. Measured: 10 s, 0 LLM calls, 31 cache hits. | 1 min with talking | Praharsha |
| 2 | Code and Tests tabs: the generated header and docstrings, test names that carry AC IDs. | 1 min | Praharsha |
| 3 | Test Results per repair round, then Run App. | 1 min | Praharsha |
| 4 | Agent Trace: orchestrator → agent calls and agent → tool calls, with latency. MCP calls per server. | 1 min | Yash |
| 5 | LLM Usage: open `sample_run` (recorded with the cache off) for real calls and tokens per agent; point out that the live run shows cache hits and 0 tokens, and why. | 1 min | Yash |
| 6 | `PYTHONPATH=. mcp dev agents/coder_agent.py`: the coder's tool and its schema in MCP Inspector. | 1 min | Yash |

**If something goes wrong**
- Ollama is slow or down: skip step 1 and open `sample_run` from **Past runs**. Every tab works from it.
- MCP Inspector does not start: show `trace.json` and the server code instead.

The full speaking script and the expected TA questions are in `docs/demo_script.md` and
`docs/qa_prep.md`.

---

## Repository layout
```
agents/        the five agents (MCP servers), plus shared helpers codegen.py and llm_json.py
common/        llm_client (Ollama + usage + cache), mcp_client + trace, schemas, usage, config
servers/       workspace and test_runner tool servers
orchestrator/  pipeline.py: the orchestrator and the CLI
ui/            Streamlit app
inputs/        CyberDefender description, requirements (FR1–FR11 with AC IDs) and sample files
tests/         tests of the AI Coder itself (fake LLM, no Ollama needed)
docs/          agents.md (agent design), results.md (measurements)
output/        generated runs (only output/sample_run is committed)
config.yaml    models, token caps, context size, repair limits, cache
```

## Who built what
| | Yash Srivastava | Praharsha Nelaturi |
|---|---|---|
| Owns | LLM client and usage tracking, MCP client and trace, workspace and test_runner servers, orchestrator and CLI, schemas, end-to-end runs and results | CyberDefender inputs and samples, agent design doc, all five agents, Streamlit UI, Q&A and demo docs |

Each of us reviewed the other's pull requests. Most were merged by the other person; a few near the
deadline were merged by their author (see `docs/qa_prep.md`, answer 25). See `PLAN.md` §4 for the
full task split.

## AI tool use
We used **Claude Code** (Anthropic) as a coding assistant while building this project. This is separate
from the AI Coder itself, which runs only local Ollama models and makes no calls to Claude.

- **How:** each of us ran Claude Code on our own machine for our own tasks, starting from the task
  prompts in `PLAN.md` §7. Both assistants followed the same rules in `AGENTS.md` (`CLAUDE.md` loads
  it): file headers, docstrings, file ownership, one branch per task, small commits.
- **What it helped with:** drafting code, tests and docs, finding bugs, and reviewing pull requests.
- **How we checked it:** we read each diff and ran `pytest -q` before committing, and reviewed each
  other's pull requests. On the last day Yash was busy, so Praharsha fixed the `sample_run` download
  and merged #29 and #30 without his review, as agreed between us. The numbers in `docs/results.md`
  come from real runs on our machine.
- **Responsibility:** we can explain all of the code, and we are responsible for it.

## Credits
- [Model Context Protocol Python SDK](https://github.com/modelcontextprotocol/python-sdk) for the
  servers, clients and MCP Inspector.
- [Ollama](https://ollama.com) with `qwen2.5-coder:7b` and `llama3.1:8b`.
- [Streamlit](https://streamlit.io) for the UI, [pytest](https://pytest.org) for all tests.

No code was copied or adapted from other projects.
