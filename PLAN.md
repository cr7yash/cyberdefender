# AI Coder — Team Plan (Yash + Praharsha)

> **The key point:** the assignment is **not** to hand-write CyberDefender.
> It's to build an **AI Coder**: a multi-agent system that uses **MCP**, takes a software
> description and its requirements from a **UI**, and **generates** the app's code plus its
> **test cases**. CyberDefender is the *input* we give it. Grading looks at:
> the live demo of the MCP multi-agent system, **LLM usage tracking** (API call counts and tokens,
> per agent), the UI, the submission format, and the in-class presentation (27 points in total).
> Extra credit: a clear, balanced GitHub commit history from both of us.

### Rubric (27 points total) → where the plan covers it

| Rubric row (pts) | What earns full marks | Where in this plan |
|---|---|---|
| Demo (12) | Working agents talking over MCP, each with a clear role, **using tools**, coordinated; infra runs smoothly; we answer every follow-up | §2 (agents hold their own MCP clients, debugger tool loop, MCP trace), §4 walking skeleton + demo mode, `docs/qa_prep.md` |
| LLM usage tracking (3) | Call counts **and** tokens, per agent, shown and explained in the demo | §2 "LLM usage tracking", P4 usage tab |
| UI (3) | Enter description + requirements, get **executable** code + tests, fully wired to MCP | P4 (Run app, Agent trace, Test results, Download) |
| Submission (1) | GitHub ZIP **and** demo booked with a TA on time | §4 task "Book TA demo", §5 |
| Presentation (8) | Clear multi-agent + MCP story, software description, our FRs, clean slides, balanced speakers, on time | §4 Slides task, §7 slides prompt |

> These five rows are the whole grade. The Demo row (12) is almost half of it, so if time runs short,
> spend it on demo reliability and Q&A prep first.

---

## 1. Tech stack (decided)

| Piece | Choice | Why |
|---|---|---|
| Language | Python 3.11+ | MCP SDK is mature; easy to run generated code with pytest |
| MCP | Official `mcp` Python SDK (`FastMCP` servers, stdio clients) | Real MCP servers and clients, which the rubric asks for |
| LLM | **Ollama** + `qwen2.5-coder:7b` for code; a tool-calling model (`llama3.1:8b` or `qwen2.5:7b`) for the debugger's tool loop | Free and open source; the spec discourages paid models |
| UI | Streamlit | A working UI fast; shows files, test output, usage, and the MCP trace |
| Generated app tests | pytest | Executable test cases the UI can run |

Setup on both machines:
```bash
brew install ollama && ollama pull qwen2.5-coder:7b && ollama pull llama3.1:8b
python -m venv .venv && source .venv/bin/activate
# scikit-learn + cryptography are needed because the GENERATED app imports them when pytest runs it
pip install "mcp[cli]" httpx streamlit pytest pydantic pyyaml scikit-learn cryptography
```

**Day-1 check (Y1):** confirm which local model actually returns `tool_calls` from Ollama's `/api/chat`
with a `tools` list. Put the result in `config.yaml` (`models.debugger`).

---

## 2. Architecture

```
 Streamlit UI ──► Orchestrator (MCP client) ──► Agent MCP servers (each its own process, stdio)
   description      runs the pipeline            ├─ requirements_agent  → structured spec (JSON)
   requirements     aggregates usage + trace     ├─ architect_agent     → file plan + interfaces
   ◄── code, tests, │                            ├─ coder_agent   ──┐   → writes its module via workspace
       test results,│                            ├─ tester_agent  ──┤   → writes its tests via workspace
       app output,  │                            └─ debugger_agent ─┤   → tool loop: read → run tests → patch
       usage, trace │                                               │     (each agent is ALSO an MCP client)
                    └──► Tool MCP servers ◄─────────────────────────┘
                         ├─ workspace_server     (write_file, read_file, list_files, zip_project)
                         └─ test_runner_server   (run_pytest, run_app)
```

**Collaboration pattern: orchestrator–worker (hub and spoke), with tool-using workers.**
- The orchestrator decides the order of work and passes structured JSON between agents.
- Each agent is an MCP **server** (it offers one tool to the orchestrator) **and** an MCP **client**
  (it calls the tool servers it is allowed to use). So agents really do use tools over MCP.
- Agents do not call each other directly. Why: one place controls order, retries, the token budget,
  and logging. A peer-to-peer mesh would cost more tokens and be harder to debug. (Have this answer ready.)

| Agent | Tool servers it may call |
|---|---|
| requirements_agent, architect_agent | none (pure reasoning) |
| coder_agent | workspace_server.write_file |
| tester_agent | workspace_server.write_file |
| debugger_agent | workspace_server.read_file / write_file, test_runner_server.run_pytest (LLM chooses the calls) |

**Pipeline (one "run"):**
1. UI sends `{description, requirements, use_cache, fr_subset}` to the orchestrator.
2. `requirements_agent.analyze` turns them into a JSON spec: features, acceptance criteria **with IDs** (e.g. `FR6-AC2`), constraints.
3. `architect_agent.design` returns a file plan: modules, each with its purpose and public functions/signatures.
4. For each module, `coder_agent.write_module`, which gets **only** the spec slice plus that module's interface, not the whole history. The agent saves the file itself through `workspace_server.write_file`.
5. For each module, `tester_agent.write_tests` writes pytest tests from the interface and acceptance criteria. Each test name contains its AC ID (`test_fr6_ac2_...`). The agent saves the file itself.
6. The orchestrator calls `test_runner_server.run_pytest` in `output/<run_id>/`.
7. If tests fail, `debugger_agent.fix` gets **only** the failing test output and the file names involved. It runs a **bounded tool loop** (at most 4 tool calls per round): read the source and test file, decide which one is wrong (**it may fix the source or the test**), write the fix, re-run the failing tests. **At most 2 repair rounds.** Record the pass rate after each round.
8. The orchestrator calls `test_runner_server.run_app` with a sample command (e.g. `scan inputs/samples/auth.log`) to show the code is executable.
9. The orchestrator returns the file tree, test results (per round), app output, a zip, a **usage report**, and the **MCP trace** to the UI.

**MCP trace:** `common/mcp_client.py` logs every tool call it makes (caller, server, tool, argument size,
latency, usage returned). Agents use the same client, so their tool calls are logged too, and they send
their part of the trace back with their result. The orchestrator writes `output/<run_id>/trace.json`, and the UI shows it.
In the demo, also open one server in MCP Inspector (`mcp dev agents/coder_agent.py`) to prove the servers are real MCP servers.

**LLM usage tracking:** every agent tool returns `{"result": ..., "usage": {"calls": n, "prompt_tokens": p, "completion_tokens": c, "cache_hits": h}, "trace": [...]}`.
- Ollama reports `prompt_eval_count` and `eval_count` on each response. Read both with a default of 0,
  because Ollama can leave out `prompt_eval_count` when the prompt was already cached. Note this in the slides.
- **Every** HTTP call to Ollama counts, including retries after invalid JSON and every step of the debugger's tool loop.
- A cache hit adds 1 to `cache_hits` and 0 to calls and tokens, so a zero in the table is explained, not a mystery.
- Also count MCP tool calls per server (from the trace), separate from LLM calls.
- The orchestrator adds these up per agent and per run, writes `output/<run_id>/usage.json`, and the UI shows a table plus totals.

**Token-efficiency tactics** (graded, so mention them in the presentation):
- Structured JSON hand-offs between agents, never full chat transcripts
- Per-module context only; the coder never sees other modules' code
- Repair loop capped at 2 rounds, max 4 tool calls per round, fed only the failing tests
- `temperature=0.2`, a `max_tokens` cap per agent, short system prompts
- A cache keyed on the hash of `(agent, model, input)`, so a re-run with the same input costs 0 tokens. The UI has a **"Use cache"** toggle: turn it **off** for the live usage demo
- Record a "before vs after optimization" token comparison for the slides

**Repo layout:**
```
ai-coder/
  CLAUDE.md                  # shared rules for both of our Claude Code sessions
  README.md  requirements.txt  config.yaml  .gitignore
  common/      llm_client.py  usage.py  schemas.py  mcp_client.py  trace.py
  servers/     workspace_server.py  test_runner_server.py
  agents/      requirements_agent.py  architect_agent.py  coder_agent.py  tester_agent.py  debugger_agent.py
  orchestrator/ pipeline.py
  ui/          app.py
  inputs/      cyberdefender_description.md  cyberdefender_requirements.md
               samples/  auth.log  flows.csv  malware_signatures.txt  suspicious_file.bin
  tests/       tests of OUR system (fake LLM, no Ollama needed)
  docs/        architecture.md  agents.md  demo_script.md  qa_prep.md  results.md
  output/      generated runs (gitignored, except one committed sample run)
  .cache/      LLM response cache (gitignored)
```

---

## 3. CyberDefender requirements (input to the system)

Scope it to what a 7B model can generate and test in one go. Say on a slide that these limits are **deliberate**:
- **No real packet sniffing** (that needs root). It works on log and traffic files.
- "Real-time" means following a log file as new lines arrive (FR10), not capturing live packets.
- "Neutralizing" a threat is simulated (blocklist file, quarantine folder).

Each FR gets 2–3 acceptance criteria with IDs (`FR1-AC1`, ...) so tests can point back to them.

- **FR1 Log ingestion:** parse auth/system logs and network flow CSVs into events
- **FR2 Rule-based detection:** brute-force logins (N failures per IP in T seconds), port scans, logins from blocklisted IPs
- **FR3 AI/anomaly detection:** IsolationForest (scikit-learn) or z-score on per-IP traffic features, flagging outliers
- **FR4 Alerts:** severity levels (LOW/MED/HIGH/CRITICAL), stored and printed, filterable
- **FR5 Response actions (simulated):** add IP to a blocklist file, quarantine a suspicious file by moving it to `quarantine/`
- **FR6 Password manager:** add/get/list/delete credentials; vault encrypted with a master password (PBKDF2 + Fernet)
- **FR7 Password strength checker and generator**
- **FR8 File encryption:** encrypt and decrypt any file with a passphrase
- **FR9 CLI:** `cyberdefender scan <log>`, `watch <log>`, `scan-file <path>`, `vault add|get|list`, `encrypt|decrypt <file>`
- **FR10 Real-time monitoring:** `watch <log>` follows a log file and raises alerts for new lines as they arrive (testable by appending lines to a file in `tmp_path`, with a stop condition)
- **FR11 Malware detection:** scan a file or folder; flag files whose SHA-256 is in a signature list, or that match simple rules (e.g. double extensions like `.pdf.exe`); flagged files can be quarantined (FR5)
- **NFR:** no plaintext secrets on disk, pure Python, every module unit-tested, runs offline

**Demo mode:** the UI can pick a subset of FRs (e.g. FR6 + FR7) for the live run, so it finishes in a few
minutes. The full CyberDefender run is shown from `output/sample_run/`.

---

## 4. Who does what (balanced ownership = balanced commits)

| # | Owner | Task | Depends on |
|---|---|---|---|
| Y1 | **Yash** | Repo skeleton, `CLAUDE.md`, `schemas.py`, `llm_client.py` (Ollama + usage + tool calling), `usage.py`, config, tool-calling model check | none (do on day 1) |
| P1 | **Praharsha** | `inputs/` CyberDefender description + requirements with AC IDs (section 3), `inputs/samples/`, `docs/agents.md` (roles, tools, collaboration pattern and why) | none |
| Y2 | **Yash** | `common/mcp_client.py` + `common/trace.py` + `workspace_server.py` + `test_runner_server.py` + tests | Y1 |
| P2 | **Praharsha** | `requirements_agent.py` + `architect_agent.py` (FastMCP servers, prompts, JSON validation) + tests | Y1 |
| Y3a | **Yash** | **Walking skeleton:** `orchestrator/pipeline.py` running end to end with stub agents, then with P2's real agents; **time one real Ollama run** | Y2, P2 |
| P3 | **Praharsha** | `coder_agent.py` + `tester_agent.py` (start right after Y1) + `debugger_agent.py` tool loop (after Y2) + tests | Y1, Y2 |
| Y3b | **Yash** | Full pipeline: repair loop with per-round pass rate, `run_app`, demo mode (FR subset), cache toggle, usage + trace aggregation, CLI | Y3a, P3 |
| P4 | **Praharsha** | `ui/app.py` Streamlit (inputs, live progress, code/tests, test results, Run app, LLM usage, Agent trace, download) | Y3a interface |
| Y4 | **Yash** | End-to-end runs on CyberDefender, token tuning, before/after numbers, `README.md`, committed sample run | everything |
| P5 | **Praharsha** | `docs/qa_prep.md` (likely TA questions + answers for the **whole** system) and `docs/demo_script.md` | Y3b, P4 |
| Both | Both | **Book the TA demo slot (first week)**, slides (Praharsha: problem, requirements, agents, UI; Yash: MCP, usage tracking, results), 2 timed rehearsals, final ZIP | — |

**Split in one line:** Yash owns the **infrastructure** (LLM layer, MCP client, tool servers,
orchestrator, end-to-end results). Praharsha owns the **agents and what the user sees** (inputs, all five
agents, UI, Q&A and demo docs). Each has 5 tasks of about the same size.

**Handoff deadlines** (these block the other person, so treat them as hard dates):

| By end of day | Who | What must be merged | Unblocks |
|---|---|---|---|
| 1 | Both | `common/schemas.py` fields agreed together (30 min call) | everything |
| 2 | Yash | Y1 (`schemas.py`, `llm_client.py` + FakeLLM) | P2, P3 |
| 5 | Yash | Y2 (`mcp_client.py`, tool servers) | P3 debugger, Y3a |
| 5 | Praharsha | P2 (requirements + architect agents) | Y3a |
| 6 | Yash | Y3a (`run_pipeline` signature + RunResult shape) | P4 |
| 8 | Praharsha | P3 (coder, tester, debugger) | Y3b, Y4 |

**Demo and presentation split:** Praharsha drives the UI in the demo and explains the agents and their roles.
Yash explains the MCP layer (Agent Trace tab, MCP Inspector) and the LLM Usage tab. Both answer questions.

**Timeline:** about 2 weeks until the Week 10 presentation.
- Days 1–2: Y1, P1. **Book the TA demo slot. Find out the presentation time limit.**
- Days 3–5: Y2, P2, P3 (coder + tester) in parallel.
- **Day 5–6: Y3a walking skeleton runs end to end. Time a real CyberDefender run.** If it is too slow or the output is bad, change the scope (fewer modules, smaller FR set) **now**, not in week 2.
- Days 6–8: P3 debugger, Y3b, P4.
- Days 9–11: Y4, P5, bug fixes, slides.
- Days 12–14: 2 timed rehearsals (both speakers, planned handoffs), quiz each other with `qa_prep.md`, download the ZIP.

**Both of us must be able to explain the other's code.** The TA can ask either of us about any part.
Review each other's PRs for real (read the code, run it), and go through `qa_prep.md` together.

---

## 5. Git rules (commit history is graded)

1. **Create the repo first**, before any code, and add Praharsha and the TA (from the spec PDF) as collaborators.
2. Each of us commits from our **own machine with our own GitHub identity**. Check that `git config user.email` matches the email on your GitHub account, or the commits won't count as yours.
3. One branch per task (`feat/y2-tool-servers`, `feat/p2-planning-agents`). Open a PR and the **other person reviews and merges**. Use a **merge commit, not squash**, so every commit stays visible.
4. **Small commits, often:** one logical change each, using `feat:`, `fix:`, `test:`, `docs:` prefixes. Aim for several commits per work day for each of us, not one giant commit at the end.
5. Never commit `.venv/`, `.cache/`, `output/` (except the sample), secrets, or model files.
6. Don't let one person's Claude Code build everything. Each of us works only on our own tasks.

**Submission rules** (easy to forget):
- **Every code file starts with a header comment containing the author's name and student ID.** Fill in the real IDs and Yash's last name in `CLAUDE.md` **before** the first code file is written.
- **Every function has a docstring explaining it.**
- **Generated code counts too:** the coder and tester agents must add a header (`# Generated by AI Coder (Praharsha Nelaturi, Yash <Last>)`) and a docstring on every function, because `output/sample_run/` is part of the submission.
- If we adapt code from an open-source project, say so in a comment and in the README.
- Submission = one ZIP from GitHub's **Code → Download ZIP**. Check that `output/sample_run/` is inside it.
- The TA demo must be **booked on time** (part of the 1 submission point).
- Check the course policy on AI-assisted coding, and say how we used it if the course asks.

---

## 6. `CLAUDE.md` (commit this in Y1, so both Claude Code sessions follow the same rules)

```markdown
# AI Coder — project rules for Claude Code

Project: SWE270P final. A multi-agent system using MCP that takes a software description and
requirements from a Streamlit UI and generates executable code + pytest tests. Input app: CyberDefender.
Read PLAN.md for architecture and task ownership.

## Hard rules
- EVERY code file starts with a header comment:
  # Author: <Name> (<Student ID>)
  # File: <path> — <one-line purpose>
  Use the name of whoever owns the task (see PLAN.md section 4). Yash: Yash <Last> (<ID>). Praharsha: Praharsha Nelaturi (<ID>).
- EVERY function/method/class has a docstring: what it does, args, return value.
- LLM: Ollama only, via common/llm_client.py. Never call Ollama directly from elsewhere. Never use paid APIs.
- Every LLM call (including retries and tool-loop steps) must return usage (calls, prompt_tokens,
  completion_tokens, cache_hits), and agent tools pass it back up.
- All MCP calls go through common/mcp_client.py, so every call shows up in the trace.
- Agents are FastMCP servers over stdio. Agents that use tools are also MCP clients of the tool servers
  listed in PLAN.md section 2, and only those. JSON is shaped as in common/schemas.py.
- Generated code must get a "Generated by AI Coder" header and a docstring on every function.
- Keep prompts short. Send each agent only the context it needs.
- Tests for our own system go in tests/ and use a fake LLM (no Ollama needed). Run `pytest -q` before every commit.

## Git
- Work only on the task you were given. Small commits with conventional prefixes (feat/fix/test/docs/refactor).
- Commit after each working step; do not batch a whole task into one commit.
- Never push to main directly; open a PR. Never add generated output/ runs except output/sample_run/.
- No AI attribution in commits or PRs: no "Co-Authored-By: Claude" trailer, no "Generated with Claude Code" footer.
```

---

## 7. Claude Code prompts (copy-paste, in order)

Start each task with `git checkout main && git pull && git checkout -b <branch>`. Then paste the prompt.
After Claude finishes, **read the diff**, run `pytest -q`, push, and open the PR.

### Yash

**Y1: skeleton and LLM layer** (branch `feat/y1-skeleton`)
```
Read PLAN.md. Set up the repo skeleton exactly as in the "Repo layout" section: create the folders,
requirements.txt (mcp[cli], httpx, streamlit, pytest, pydantic, pyyaml, scikit-learn, cryptography),
.gitignore (.venv, __pycache__, .cache/, output/* except output/sample_run), config.yaml (ollama_url,
models per agent: qwen2.5-coder:7b by default and a tool-calling model for the debugger, temperature 0.2,
max_tokens per agent, max_repair_rounds: 2, max_tool_calls_per_round: 4), and CLAUDE.md with the content
from PLAN.md section 6.
Then implement:
- common/schemas.py: pydantic models Usage(calls, prompt_tokens, completion_tokens, cache_hits, with __add__),
  Spec (acceptance criteria have ids like FR6-AC2), ModulePlan(path, purpose, functions: list of signatures),
  ArchitecturePlan, FileArtifact(path, content), TestReport(passed, failed, errors, failures: list[{test, message}]),
  TraceEvent(caller, server, tool, arg_bytes, latency_ms, usage), AgentResult(result, usage, trace).
- common/llm_client.py: chat(system, user, agent_name, json_mode=False, tools=None, messages=None,
  use_cache=True) -> (text, tool_calls, Usage). Calls Ollama /api/chat with httpx and reads
  prompt_eval_count/eval_count with a default of 0 (Ollama can omit prompt_eval_count when cached).
  Every HTTP call counts as 1 call. Caches on sha256(agent, model, system, user/messages, tools) in .cache/;
  a cache hit returns calls=0, tokens=0, cache_hits=1. Include a FakeLLM for tests (supports scripted tool_calls).
- common/usage.py: UsageTracker that records per-agent usage and writes usage.json.
Then check which installed Ollama model returns tool_calls for a simple tool, and set models.debugger in config.yaml.
Tests in tests/ with FakeLLM. Commit in small steps: skeleton, schemas, llm client, usage tracker, tests.
Author header: Yash <Last> (<ID>).
```

**Y2: MCP client, trace and tool servers** (branch `feat/y2-tool-servers`)
```
Read PLAN.md and CLAUDE.md. Implement:
1. common/trace.py: a Trace that collects TraceEvent records and writes trace.json.
2. common/mcp_client.py: an async context manager that starts N MCP servers over stdio (from a dict
   name -> module) and exposes call(server, tool, args) -> parsed JSON. Every call adds a TraceEvent
   (caller name, server, tool, argument size, latency, usage if the result has one). Agents and the
   orchestrator both use this client.
3. servers/workspace_server.py: tools write_file(run_id, path, content), read_file(run_id, path),
   list_files(run_id), zip_project(run_id) -> zip path. All paths are confined to output/<run_id>/;
   reject ".." and absolute paths.
4. servers/test_runner_server.py:
   - run_pytest(run_id, test_ids=None, timeout_s=60) runs pytest in output/<run_id> in a subprocess with a
     timeout (optionally only the given tests), and returns TestReport JSON (counts + up to 10 failure
     messages, each trimmed to 800 chars to save tokens). Write a conftest.py into the run folder (or set
     PYTHONPATH) so tests can import the generated modules.
   - run_app(run_id, args: list[str], timeout_s=30) runs the generated CLI with those args (cwd = run
     folder, no shell) and returns exit code, stdout and stderr (each trimmed).
All servers are runnable with `python -m servers.<name>`. Write tests that start each server with the
MCP client and call the tools. Commit the client, the trace, and each server with its tests separately.
Author header: Yash <Last> (<ID>).
```

**Y3a: walking skeleton** (branch `feat/y3a-skeleton-pipeline`, after Y2 and P2 are merged)
```
Read PLAN.md and CLAUDE.md, plus the existing agents/, servers/ and common/. Implement
orchestrator/pipeline.py: run_pipeline(description, requirements, on_progress=callback, use_cache=True,
fr_subset=None) -> RunResult. For now: requirements -> architect -> for each module, call coder_agent and
tester_agent (use a stub server in tests/ if Praharsha's coder/tester are not merged yet) -> run_pytest -> zip.
Add up Usage from every agent result in UsageTracker, merge each agent's trace into the run Trace, write
usage.json and trace.json, and return {run_id, files, test_report, usage_by_agent, totals, trace, zip_path}.
on_progress(stage, message) is called at each step so the UI can stream it.
Tests: run the pipeline with FakeLLM returning canned JSON.
Then run it once for real with Ollama on the CyberDefender inputs and write the total time and tokens
per stage in docs/results.md. Commit: pipeline happy path, tests, first timing.
Author header: Yash <Last> (<ID>).
```

**Y3b: full pipeline** (branch `feat/y3b-full-pipeline`, after P3 is merged)
```
Read PLAN.md, CLAUDE.md and orchestrator/pipeline.py. Extend run_pipeline:
- Repair loop: up to max_repair_rounds, call debugger_agent.fix with only the failing tests and the files
  involved. Record the pass rate after each round in test_report.rounds.
- After testing, call test_runner_server.run_app with a sample command (e.g. scan inputs/samples/auth.log,
  copied into the run folder) and return its output as app_run.
- fr_subset: pass only those FRs to the requirements agent (demo mode).
- use_cache: pass through to every agent call.
- A CLI: `python -m orchestrator.pipeline --desc inputs/cyberdefender_description.md --req
  inputs/cyberdefender_requirements.md [--no-cache] [--fr FR6,FR7]`.
Tests with FakeLLM for the repair loop (fail then pass), run_app, and fr_subset. Commit each feature
separately. Author header: Yash <Last> (<ID>).
```

**Y4: end-to-end and efficiency** (branch `feat/y4-e2e`)
```
Run the pipeline end to end on the CyberDefender inputs with Ollama, with the cache off. Fix integration
bugs in my files (orchestrator, servers, common). For bugs in agents/ or ui/, write the issue down in
ISSUES.md for Praharsha instead of editing their files. Then measure tokens/calls per agent, apply the
token-efficiency tactics in PLAN.md section 2 that are missing, and record in docs/results.md:
a before/after token table, the pass rate after each repair round, and total run time (full run and
demo-mode run). Copy one good run to output/sample_run/ (check that generated files have headers and
docstrings). Write README.md: setup, how to run the UI and CLI, architecture diagram, agent roles and
which tools each uses, collaboration pattern, MCP usage, LLM usage tracking, MCP trace, results, credits
for any adapted code. Commit each fix separately.
```

### Praharsha

**P1: requirements input and agent design doc** (branch `feat/p1-inputs`)
```
Read PLAN.md. Write inputs/cyberdefender_description.md (the CyberDefender description, scoped as in
PLAN.md section 3, including why some parts are simulated) and inputs/cyberdefender_requirements.md
(FR1–FR11 + NFRs, each with 2–3 testable acceptance criteria with IDs like FR6-AC2, written so a test
can check them). Add inputs/samples/: auth.log (with a brute-force pattern and a blocklisted IP),
flows.csv (with a port scan and one traffic outlier), malware_signatures.txt (SHA-256 list), and a small
harmless suspicious_file.bin whose hash is in that list. Then write docs/agents.md: for each agent
(requirements, architect, coder, tester, debugger) and tool server (workspace, test_runner), give its
role, MCP tools it exposes, MCP tools it calls, input/output JSON, and a sequence diagram (mermaid) of
the collaboration. Name the pattern (orchestrator–worker with tool-using workers) and explain why we
chose it over agents calling each other. Commit the description, the requirements, the samples, and
agents.md separately.
```

**P2: requirements and architect agents** (branch `feat/p2-planning-agents`, after Y1 is merged)
```
Read PLAN.md, CLAUDE.md, common/schemas.py and common/llm_client.py. Implement two FastMCP servers
runnable with `python -m agents.<name>`:
1. agents/requirements_agent.py: tool analyze(description, requirements, use_cache=True) -> AgentResult
   with a Spec (features, acceptance criteria with ids, constraints). Use json_mode, validate with
   pydantic, retry once on invalid JSON (the retry's usage counts too).
2. agents/architect_agent.py: tool design(spec_json, use_cache=True) -> AgentResult with an
   ArchitecturePlan: at most 8 modules, each with path, purpose, and exact function signatures, plus a
   cli entry point. Python only, standard library + scikit-learn + cryptography.
Keep system prompts under 150 words. Return Usage from llm_client in each result. Tests use FakeLLM.
Commit: requirements agent, its tests, architect agent, its tests. Author header: Praharsha Nelaturi (<ID>).
```

**P3: coder, tester and debugger agents** (branch `feat/p3-codegen-agents`; debugger after Y2 is merged)
```
Read PLAN.md, CLAUDE.md, common/schemas.py, common/mcp_client.py and agents/requirements_agent.py for
the style. Implement FastMCP servers. Each agent that uses tools opens its own MCP client (common/mcp_client.py)
to the tool servers PLAN.md section 2 allows, and returns its trace events in AgentResult.trace.
1. agents/coder_agent.py: tool write_module(run_id, module_plan_json, spec_slice_json, interfaces_json,
   use_cache=True) -> AgentResult with a FileArtifact. The prompt includes only this module's plan, the
   relevant acceptance criteria, and the signatures (not code) of the modules it imports. Strip markdown
   fences. The generated file must start with "# Generated by AI Coder (Praharsha Nelaturi, Yash <Last>)"
   and give every function a docstring. Save it with workspace_server.write_file.
2. agents/tester_agent.py: tool write_tests(run_id, module_plan_json, acceptance_criteria_json,
   use_cache=True) -> AgentResult with a FileArtifact tests/test_<module>.py using pytest and tmp_path,
   with no network access. Each test name contains its AC id (test_fr6_ac2_...). Same header and
   docstring rule. Save it with workspace_server.write_file.
3. agents/debugger_agent.py: tool fix(run_id, failures_json, file_paths_json, use_cache=True) ->
   AgentResult with the changed FileArtifacts. Run a tool-calling loop with the debugger model from
   config.yaml: expose read_file, write_file and run_pytest (for the failing tests only) as LLM tools,
   forward each tool call to the real MCP server, stop when the tests pass or after
   max_tool_calls_per_round. The LLM may fix the source file OR the test file, whichever is wrong.
   Count the usage of every loop step.
Tests use FakeLLM (scripted tool_calls for the debugger) and real tool servers. Commit each agent and its
tests separately. Author header: Praharsha Nelaturi (<ID>).
```

**P4: Streamlit UI** (branch `feat/p4-ui`, after Y3a is merged; add Run app and trace once Y3b lands)
```
Read PLAN.md, CLAUDE.md and orchestrator/pipeline.py. Build ui/app.py with Streamlit:
- Two text areas, "Software description" and "Requirements", plus a "Load CyberDefender example" button
  that fills them from inputs/. A multiselect for an FR subset (demo mode) and a "Use cache" toggle.
- A "Generate" button that runs run_pipeline with an on_progress callback, showing each stage live
  (st.status). Run the async pipeline so a Streamlit rerun cannot kill it, and keep the RunResult in
  st.session_state so clicking other widgets does not wipe the results.
- Results tabs: Code (file tree + syntax-highlighted viewer), Tests (test files, plus a table of which
  test covers which AC id), Test Results (pass/fail counts, pass rate per repair round, failures, a
  "Re-run tests" button calling test_runner), Run App (a command box with a sample filled in, calling
  run_app and showing stdout), LLM Usage (table per agent: calls, prompt tokens, completion tokens, cache
  hits, plus totals, a bar chart, and MCP tool calls per server), Agent Trace (every MCP call in order:
  caller -> server.tool, size, latency, tokens), and Download (zip).
Run it with `streamlit run ui/app.py`. Commit: layout, run + progress, code/test tabs, run app tab,
usage tab, trace tab, download. Author header: Praharsha Nelaturi (<ID>).
```

**P5: Q&A prep and demo script** (branch `docs/p5-qa-demo`)
```
Read PLAN.md, README.md, docs/agents.md, docs/results.md and the code. Write docs/qa_prep.md: the
questions a TA is likely to ask, each with a short answer and the file that proves it. Cover at least:
what MCP is and what it gives us over plain function calls; stdio vs Streamable HTTP and why stdio;
how a FastMCP tool's schema is exposed; how each agent is both server and client; why orchestrator–worker
and not peer-to-peer; how tokens and calls are counted (including retries, tool-loop steps, cache hits,
missing prompt_eval_count); how the repair loop stops; how the debugger decides to fix code or test; why
Ollama and which model; what is simulated in CyberDefender and why; limitations.
Then write docs/demo_script.md: a 5-minute demo flow for the TA (load example -> demo-mode generate with
cache off -> live stages -> Agent Trace -> code -> tests -> run tests -> Run App -> usage tab -> MCP
Inspector on one server), who says what, and a fallback (output/sample_run) if Ollama is slow.
```

### Both

**Slides and rehearsal** (branch `docs/presentation`)
```
Read PLAN.md, docs/agents.md, docs/results.md, docs/qa_prep.md and README.md. Draft an outline for the
in-class slides that fits the time limit (<N> minutes): problem; CyberDefender description and our
scoping choices; our functional requirements FR1–FR11; architecture; agent roles, the tools each uses,
and the collaboration pattern; MCP integration details (servers, clients, transport, trace); LLM usage
tracking; token-efficiency tactics with before/after numbers; pass rate per repair round; demo (or a
short recording as backup); limitations; who built what. Mark which speaker owns each slide so the time
is split evenly, and add one interactive moment (e.g. the audience picks the FR subset for the live run).
Keep slides clean: one idea per slide, diagrams over text.
```
Then do **2 timed rehearsals** with both speakers and the planned handoffs, and quiz each other from `docs/qa_prep.md`.
