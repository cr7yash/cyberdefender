<!-- Author: Praharsha Nelaturi (94725656) -->
<!-- File: docs/demo_script.md — 5-minute TA demo: steps, who says what, timing and fallbacks -->

# Demo script (5 minutes)

**Speakers.** Praharsha drives the UI and explains the agents. Yash explains the MCP layer and LLM
usage. Both answer questions; the likely ones are in [`qa_prep.md`](qa_prep.md).

**Why the live run uses a warm cache.** A cache-off run of 3 FRs takes about 25 minutes
([`results.md`](results.md), run 5), more than the whole demo. So the live run replays cached LLM answers:
every agent and tool still runs as a real MCP call, and the tests and the app run for real; only the
model's answers come from the cache. The real call and token counts come from `output/sample_run`,
which was recorded with the cache off.

---

## Before the demo (same day, about 30 minutes)

1. `ollama serve`, then warm both models:
   `ollama run qwen2.5-coder:7b "hi"` and `ollama run llama3.1:8b "hi"`.
2. `source .venv/bin/activate && pytest -q`. It must pass.
3. `streamlit run ui/app.py`. Click **Load CyberDefender example**. Pick **FR1, FR2, FR9** under
   **Demo mode: only these FRs**. Keep **Use cache** on. Click **Generate** and let it finish (about
   25 minutes; this fills the cache).
4. Click **Generate** again with the same inputs. It must finish in seconds, and **LLM Usage** must
   show 0 calls with cache hits only. If it calls the model, something changed (inputs, FRs, a
   prompt, a model, `config.yaml`); fix that, then repeat steps 3 and 4.
5. Check that `sample_run` opens under **Past runs** and that every tab shows data.
6. In a second terminal, start MCP Inspector once to be sure it opens:
   `PYTHONPATH=. mcp dev agents/coder_agent.py`. Leave it running in a browser tab.
7. Browser zoom about 125% so the TA can read the tables. Close other apps (the models need the memory).

Do not edit prompts, `config.yaml` or the inputs after step 4: any change misses the cache.

---

## During the demo

| # | Time | Who | Screen | What to say |
|---|---|---|---|---|
| 0 | 0:00–0:20 | Praharsha | UI, empty | "This is the AI Coder. It takes a software description and requirements and generates a runnable Python project plus pytest tests, using five LLM agents that talk over MCP. Our input app is CyberDefender, a small security toolkit." |
| 1 | 0:20–1:10 | Praharsha | **Load CyberDefender example**, pick FR1, FR2, FR9, **Generate** | "Each agent is its own MCP server process. The orchestrator calls requirements, then architect, then a coder and a tester per module, runs the tests through the test_runner server, and sends failures to the debugger." While the stages update: "requirements makes one small call per FR, architect plans modules and exact signatures, coder and tester each save their file through the workspace server." |
| 2 | 1:10–1:50 | Praharsha | **Code**, then **Tests** | "Every generated file has a header and docstrings. Each test name carries its acceptance-criterion ID, like `test_fr1_ac1_...`, so we can map tests back to requirements." Point at the coverage table. |
| 3 | 1:50–2:30 | Praharsha | **Test Results**, then **Run App** | "This is the pass count after the first run and after each repair round. The debugger gets only the failures of one test file and may fix the code or the test. If a fix makes things worse, the orchestrator writes the old files back." In **Run App**: "This runs the generated CLI on a sample log." Hand over: "Yash will show what happened over MCP." |
| 4 | 2:30–3:20 | Yash | **Agent Trace** | "Every MCP call is one row: caller, server, tool, size and latency. Orchestrator → agent calls and agent → tool calls are both here, because each agent sends its own trace back. Here the debugger calls `workspace.read_file` and `test_runner.run_pytest` itself; the model chose those calls." Point at MCP calls per server. |
| 5 | 3:20–4:10 | Yash | **LLM Usage** of the live run, then **Past runs → sample_run → LLM Usage** | "The live run shows only cache hits and 0 tokens: answers came from the cache. This is the same input recorded with the cache off: calls, prompt and completion tokens per agent. Every HTTP call counts, including retries and each step of the debugger's tool loop." |
| 6 | 4:10–4:50 | Yash | MCP Inspector tab | "These are real MCP servers. Here is the coder's `write_module` tool with its input schema, generated from the function's type hints, and the `AgentResult` output schema." |
| 7 | 4:50–5:00 | Praharsha | **Download** | "And the whole project downloads as a zip. Questions?" |

Hand-offs: Praharsha → Yash after step 3 ("Yash will show what happened over MCP"), Yash →
Praharsha after step 6.

---

## If something goes wrong

| Problem | What to do | Who says |
|---|---|---|
| Generate calls the model (cache miss) and is slow | Let it run in the background; open **Past runs → sample_run** and do steps 2–5 from it. Come back to the live run at the end if it finished. | Praharsha: "That run missed the cache, so it is calling the model for real; meanwhile here is the same input recorded earlier." |
| Ollama is down | Same as above: `sample_run` needs no model. | Praharsha |
| The UI errors | Restart `streamlit run ui/app.py` and open `sample_run`. | Praharsha |
| MCP Inspector does not start | Show `output/sample_run/trace.json` and `agents/coder_agent.py` (`@server.tool()` on `write_module`). | Yash |
| Out of time | Skip step 6 and mention it: "Each server can also be opened in MCP Inspector." | Yash |

## Honest answers about the current results

- **"Why do so few tests pass?"** The pipeline runs end to end, and since the architect plans shared
  record shapes, the modules agree on dict keys and the app exits with 0. But in `sample_run` only 4
  of 24 tests pass: the records name `type (str)` without its values, so the parser returns
  `'Failed'` where the rules and tests expect `'failed_login'`. Listing allowed values in the records
  is the next step; the numbers per run are in [`results.md`](results.md).
- **"Why is the live run cached?"** A cache-off run takes about 25 minutes on a laptop; the cache-off
  numbers are in `sample_run`, and the cache key is explained in `qa_prep.md`.
