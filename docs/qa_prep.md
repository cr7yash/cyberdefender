<!-- Author: Praharsha Nelaturi (94725656) -->
<!-- File: docs/qa_prep.md — likely TA questions with short answers and the file that proves each -->

# Q&A prep

Questions a TA is likely to ask, each with a short answer and the file that proves it. Quiz each
other from this before both rehearsals. **Who** is the person who answers first.

## MCP

**1. What is MCP, and what does it give you over plain function calls?** *(Yash)*
The Model Context Protocol is an open protocol for exposing tools to LLM applications: a server
lists its tools with JSON schemas, and a client calls them with JSON arguments over a transport.
Over plain function calls it gives us:
- **Process isolation:** each agent and tool server is its own process.
- **Discoverable, typed interfaces:** any MCP client, MCP Inspector included, can list and call our
  tools without our code.
- **One choke point:** every call goes through `MCPClient`, which records it in the trace.
- **Swappable parts:** an agent could be rewritten in another language or moved to another machine
  without changing the orchestrator.
*Proof:* `common/mcp_client.py`, `agents/*_agent.py` (`@server.tool()`), `servers/*.py`.

**2. stdio or Streamable HTTP? Why?** *(Yash)*
stdio. The orchestrator starts each server as a child process (`python -m agents.coder_agent`) and
talks over its stdin/stdout. Everything runs on one laptop, so stdio needs no ports, no auth and no
server to keep running, and a server exits with its client. Streamable HTTP is for remote or shared
servers; we would switch to it to run agents on other machines.
*Proof:* `common/mcp_client.py` (`StdioServerParameters(command=sys.executable, args=["-m", module])`).

**3. How is a tool's input/output schema exposed?** *(Praharsha)*
`MCPServer` builds the input JSON Schema from the tool function's type hints (and descriptions from
its docstring). The return type `AgentResult` is a pydantic model, so the SDK also publishes an
output schema and returns structured content. For example, the coder's `write_module` lists inputs
`run_id, module_plan_json, spec_slice_json, interfaces_json, use_cache` and output
`AgentResult {result, usage, trace}`. You can see it in MCP Inspector.
*Proof:* `agents/coder_agent.py` (`write_module`), `common/schemas.py` (`AgentResult`).

**4. How is an agent both a server and a client?** *(Praharsha)*
Each agent is an MCP **server** to the orchestrator: it exposes one tool (`analyze`, `design`,
`write_module`, `write_tests`, `fix`). Inside that tool, the coder, tester and debugger open their own
`MCPClient` to the **workspace** and **test_runner** servers and call `write_file`, `read_file` and
`run_pytest`. Their calls come back in `AgentResult.trace`, which is why the Agent Trace tab shows
agent → tool calls, not only orchestrator → agent calls.
*Proof:* `agents/codegen.py` (`save_file`), `agents/debugger_agent.py` (`repair`), `orchestrator/pipeline.py`.

**5. Why orchestrator–worker and not peer-to-peer agents?** *(Praharsha)*
- **Control:** one place decides the order, retries, repair limits and token budget.
- **Small context:** each agent gets only the JSON its step needs (a coder sees its own features
  and earlier modules' signatures), never a shared chat transcript, which saves tokens.
- **Easy to debug and show:** every hand-off is one MCP call with JSON in and out, so it lands in
  the trace.
- **Still agentic:** workers use tools themselves; the debugger chooses its own calls in a loop.
Peer-to-peer would need agents to know about each other and would make loops and costs harder to
bound.
*Proof:* README "Collaboration pattern", `orchestrator/pipeline.py`.

**6. What does each agent do, and why five?** *(Praharsha)*
- **requirements:** text → Spec with features and acceptance-criterion IDs, one call per FR.
- **architect:** Spec → modules and exact signatures, with the CLI as the entry point.
- **coder:** one module.
- **tester:** one test file per module, one short test per criterion.
- **debugger:** a tool loop that fixes failing tests.
Each step has a different input, output and failure mode, so each gets its own short prompt and its
own model settings.
*Proof:* `docs/agents.md`.

## LLM usage tracking

**7. How do you count calls and tokens?** *(Yash)*
Every model call goes through `common/llm_client.chat()`. For each HTTP call to Ollama it records
`calls=1`, `prompt_tokens = prompt_eval_count`, and `completion_tokens = eval_count`. Each agent sums
its calls into `Usage` and returns it in `AgentResult`. The orchestrator adds them up per agent and
per run, writes `usage.json`, and shows them in the LLM Usage tab.
*Proof:* `common/llm_client.py`, `common/usage.py`, `orchestrator/pipeline.py`, `ui/helpers.py` (`usage_rows`).

**8. Do retries and tool-loop steps count?** *(Yash)*
Yes. Every HTTP call counts:
- the retry after invalid JSON or code (`ask_json`, `generate_python`);
- every step of the debugger's loop, a tool call that did not parse included.
If an agent fails after spending tokens, it raises `agent_error(message, usage)`, which carries the
usage in the error, and the orchestrator still adds it to that agent's row.
*Proof:* `agents/llm_json.py`, `agents/codegen.py`, `agents/debugger_agent.py`, `common/mcp_client.py` (`agent_error`).

**9. What about cache hits?** *(Yash)*
A cached answer adds `cache_hits=1` and 0 calls and 0 tokens, because nothing was sent to the model.
The cache key is a SHA-256 of the whole request: agent, model, messages, temperature, token cap,
JSON mode and tools. So any change to a prompt, input or setting misses the cache. The UI's
**Use cache** switch turns it off for real measurements.
*Proof:* `common/llm_client.py` (`chat`, `_cache_get`).

**10. What if Ollama leaves out `prompt_eval_count`?** *(Yash)*
Ollama can omit it when the prompt was already in its KV cache. We count it as 0 (`or 0`), so the
call still counts and the token total is a lower bound for that call. We don't estimate tokens we
weren't told about.
*Proof:* `common/llm_client.py` (`OllamaBackend.complete`).

**11. How did you make it token-efficient?** *(Yash)*
- JSON hand-offs, not transcripts.
- Per-module context.
- One short call per FR.
- Repairs capped at 2 rounds and 4 tool calls, with at most 3 trimmed failures per test file and
  library frames removed.
- Per-agent token caps.
- The cache.
Measured effects are in `docs/results.md`, for example the warm-cache replay: 194 s → 10 s, 0 LLM
calls.
*Proof:* `config.yaml`, `docs/results.md`.

## Repair loop and debugger

**12. How does the repair loop stop?** *(Praharsha)*
The orchestrator stops when any of these is true:
- no test fails or errors;
- no failure points at a generated test file;
- it has done `max_repair_rounds` (2).
Inside one `fix` call, the debugger stops when:
- the failing tests pass;
- the model stops calling tools;
- it reaches `max_tool_calls_per_round` (4); a tool call that does not parse counts toward this.
Both limits are in `config.yaml`, so the loop is always bounded.
*Proof:* `orchestrator/pipeline.py` (`_repair`), `agents/debugger_agent.py` (`repair`).

**13. How does the debugger decide whether to fix the code or the test?** *(Praharsha)*
The acceptance criterion is the truth. Each test's name and docstring carry its AC ID and text, and
the system prompt says:
- fix the module when it breaks the criterion;
- fix the test when the test expects something the criterion doesn't say, or calls the module wrongly.
The debugger sees both files, plus the module where the traceback ends. It may edit any of them and
re-runs the failing tests to check.
*Proof:* `agents/debugger_agent.py` (`SYSTEM`, `build_prompt`).

**14. What stops the debugger from making things worse?** *(Praharsha)*
Three checks:
- A write that doesn't parse, or that removes a function or class the file already has, is refused,
  and the model is told why. If a write drops imports the code still uses (run 4 lost `import re`),
  they are put back.
- After every `fix`, the orchestrator re-runs all tests. If fewer pass, more error, or a failing test
  now hits a missing name (`NameError`, `ImportError`), it writes the old files back.
- Edits go only to the files the orchestrator passed in.
*Proof:* `agents/debugger_agent.py` (`_save`), `agents/codegen.py` (`restore_imports`),
`orchestrator/pipeline.py` (`_keep_if_not_worse`).

**15. Why small edits (`replace_in_file`) instead of rewriting files?** *(Praharsha)*
A whole file in one JSON tool call often hit the token cap and arrived cut off. A small exact edit
costs a few dozen tokens, and the agent checks that the old text appears exactly once in the file.
`write_file` is still there for short files.
*Proof:* `agents/debugger_agent.py`, `docs/results.md` §2.

**16. How do you keep generated code runnable?** *(Praharsha)*
- **coder** retries once if the file doesn't parse, misses a planned function, or uses a name it
  never imported.
- **tester** retries once if a criterion has no test, or the test doesn't import the module.
- **Cut-off replies** keep the part that parses.
- **Every file** gets a header, docstrings and `from __future__ import annotations`.
*Proof:* `agents/codegen.py`, `agents/coder_agent.py`, `agents/tester_agent.py`.

## Models and infrastructure

**17. Why Ollama, and which models?** *(Yash)*
- **Local and free:** no API key, no cost, no data leaves the laptop, and the demo doesn't depend on
  the network.
- **Models:** `qwen2.5-coder:7b` for requirements, architect, coder and tester (good code for its
  size, about 20 tokens/s on the Mac).
- **Debugger:** `llama3.1:8b`, because it needs real structured tool calls. In our check it made
  correct tool calls 3 out of 3 times, while qwen2.5-coder wrote them as text (0 out of 3).
*Proof:* `config.yaml` (comments), `docs/results.md` §1.

**18. Why is the demo run cached?** *(Yash)*
A cache-off run of 3 FRs takes about 25 minutes on a laptop. The warm-cache replay still runs every
MCP call, the tests and the app for real; only the model's answers are replayed. The cache-off
numbers are in `output/sample_run`.
*Proof:* `docs/results.md` "Warm-cache replay".

**19. How do you run untrusted generated code safely?** *(Yash)*
- The workspace server confines every path to `output/<run_id>/` and rejects `..` and absolute paths.
- Tests and the app run in a subprocess with a timeout.
- The generated app touches only files in its run folder.
It isn't a sandbox (no container), which is a limitation we'd name.
*Proof:* `servers/paths.py`, `servers/workspace_server.py`, `servers/test_runner_server.py`.

**20. How do you test the AI Coder itself without a model?** *(Both)*
`FakeLLM` (set by `AI_CODER_FAKE_LLM`) replays scripted replies, and the tests start the real MCP
servers. `pytest -q` covers every agent, both tool servers, the pipeline and the UI helpers, with no
Ollama.
*Proof:* `common/llm_client.py` (`FakeLLM`), `tests/`.

## CyberDefender (the input app)

**21. What is simulated in CyberDefender, and why?** *(Praharsha)*
- **Threat response:** "blocking" an IP writes it to a blocklist file, and "neutralizing" a file
  moves it to `quarantine/`. The generated code must never change a real firewall or delete files.
- **Malware detection:** uses a SHA-256 signature list and filename rules, not an antivirus engine.
  `suspicious_file.bin` is harmless, but its hash is on the list.
- **Logs and flows:** come from small sample files, not live capture.
This keeps the generated app safe to run during the demo and makes its behaviour testable.
*Proof:* `inputs/cyberdefender_description.md`, `inputs/samples/`.

**22. Why CyberDefender as the input?** *(Praharsha)*
It has 11 FRs of different kinds: parsing, rules, a small ML anomaly model, crypto, file handling and
a CLI. It has 31 acceptance criteria with concrete thresholds the tester can assert, and it runs
offline with sample files.
*Proof:* `inputs/cyberdefender_requirements.md`.

## Limitations (say them before the TA does)

**23. What doesn't work yet?** *(Both)*
- **Few generated tests pass** (4 of 24 in `sample_run`). Shared record shapes from the architect
  fixed the dict-key mismatches, but not the values: the parser returns `'Failed'` where the rules
  and tests expect `'failed_login'`.
- **Slow:** a cache-off run takes about 25 minutes for 3 FRs and about an hour for all 11, mostly
  in the debugger (82% of the tokens in `sample_run`).
- **Results vary** from run to run (temperature 0.2), so we report measured runs, not best cases.
- **No container sandbox** for generated code.
- **Only Python and pytest**, and a single machine (stdio).
*Proof:* `docs/results.md`.

**24. What would you do with more time?** *(Both)*
- The shared record shapes.
- Run coders in parallel (`OLLAMA_NUM_PARALLEL`).
- A larger or hosted model for the debugger.
- Streamable HTTP to spread agents across machines.
- Container sandboxing.
- Mutation testing to check the generated tests.

## Process

**25. How did you split the work?** *(Both)*
- **Yash:** LLM client and usage, MCP client and trace, tool servers, orchestrator, CLI, runs and
  results.
- **Praharsha:** inputs, agent design, all five agents, UI, demo and Q&A docs.
One branch per task and a pull request for every change. Most PRs were reviewed and merged by the
other person; near the end Yash merged some of his own to keep the test runs moving and asked for a
review afterwards. Bugs in each other's files went into `ISSUES.md` or review comments, not direct
edits.
*Proof:* `PLAN.md` §4, GitHub PR history.
