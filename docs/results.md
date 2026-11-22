# Results: timing, tokens and efficiency

Measured on the dev Mac (Apple Silicon, model 100% on GPU), Ollama 0.40.17, `qwen2.5-coder:7b`,
temperature 0.2, cache off. Usage numbers come from Ollama (`prompt_eval_count`, `eval_count`)
through `common/llm_client.py`.

## 1. First timing (Y3a, 2026-11-21)

The real requirements/architect/coder/tester agents are not merged yet, so the full pipeline was
verified with stub agents (`tests/test_pipeline.py`). These single calls use the real model on the real
CyberDefender inputs to check that the scope fits.

| Call | Prompt tok | Output tok | Time | Result |
|---|---|---|---|---|
| Spec, verbatim, cap 1536, default context 4096 | 3,598 | 1,536 (cap) | 98 s | **cut off** at FR9, invalid JSON |
| Spec, verbatim, cap 3072, context 8192 | 3,598 | 3,072 (cap) | 183 s | **cut off**, invalid JSON |
| Spec, compact prompt (short texts) | 3,624 | 1,423 | 96 s | valid, 11 FRs, but thresholds dropped from criteria |
| One module (`passwords.py`, FR7) | 172 | 544 | 27 s | 67 lines |
| Tool-calling check, `llama3.1:8b` (debugger) | ~270 | ~23 | 3–8 s | correct tool call 3/3 |

**Speed:** about 20 output tokens/s, plus about 15–20 s to read a 3.6k-token prompt.

### What we changed because of this
- **Context window:** Ollama's default context is 4096 tokens, and it silently drops the start of a
  longer prompt. The requirements prompt alone is about 3.6k tokens. `llm_client` now always sends
  `num_ctx` (8192, set in `config.yaml`).
- **Token caps:** requirements 1536 → 4096, architect 1536 → 2048. A verbatim spec plus its prompt
  (~7.7k) now fits in the 8k context.

### Open: the requirements agent's output size (P2)
Re-emitting all 31 acceptance criteria word for word makes the spec about as long as the input
(3k+ output tokens, ~3–4 min). It is the most expensive call of the run. Options:
1. **Verbatim with the 4096 cap.** Simplest, about 3.5–4 min, keeps every threshold for the tester.
2. **Compact prompt.** About 1.5 min, but the 7B model drops numbers ("Flag brute-force logins."
   lost "5 failures in 60 s"). The tester then cannot write the right asserts.
3. **One call per FR section.** 11 small calls (~300 output tokens each), verbatim and never cut off.
   About the same total tokens, more calls, and each call can be cached and re-run separately.

### Estimate for a full run
| Stage | Estimate |
|---|---|
| requirements | 1.5–4 min (depends on the option above) |
| architect | 1–1.5 min |
| coder + tester, 8 modules | 8–13 min (each about 30–50 s) |
| tests + 2 debugger rounds | 2–3 min |
| **Full CyberDefender** | **about 15–20 min** |
| **Demo mode (2 FRs, 2–3 modules)** | **about 4–6 min** |

So the live demo uses **demo mode** (an FR subset, Y3b), and the full run is shown from
`output/sample_run/`. Running coder and tester at the same time (`OLLAMA_NUM_PARALLEL`) may cut wall
time; we will measure it in Y4.

## 2. First real runs of the agents (review of P2/P3, 2026-11-21)

### Requirements and architect (PR #9), full CyberDefender inputs, cache off
| Agent | Calls | Prompt tok | Output tok | Time | Result |
|---|---|---|---|---|---|
| requirements (1 overview + 1 per FR) | 12 | 6,242 | 3,435 | 286 s | 11 FRs, all 31 criteria word for word, nothing cut off |
| architect, as submitted | 2 per try | ~3,000 | 500–750 | 65–134 s | **0 of 4 valid** (copied the `pkg/name.py` placeholder; 9–10 modules over the cap of 8) |
| architect, package name + cap 12 + CLI added in code | 1 | ~3,000 | ~700 | 68–102 s | **5 of 5 valid** on the first call, 11 modules |

Splitting the spec into one call per FR solved the cut-off problem from §1, for about the same
total tokens (option 3).

### Demo mode, all real agents (PR #10, architect patched as above)
`--fr FR1,FR2,FR9`, cache off, then `scan inputs/samples/auth.log`. 4 modules.

| Stage | Seconds | Calls | Prompt tok | Output tok |
|---|---|---|---|---|
| requirements | 83 | 4 | 2,807 | 1,152 |
| architect | 61 | 2 | 2,331 | 723 |
| coder | 176 | 4 | 2,368 | 2,709 |
| tester | 625 | 6 | 2,792 | 10,880 |
| tests (3 runs) | 1 | – | – | – |
| debugger (2 rounds) | 498 | 11 | 36,263 | 7,113 |
| **Total** | **1,449 (~24 min)** | **27** | **46,561** | **22,577** |

Tests: 0 passed / 3 errors in the initial run and after both repair rounds. The app exited with 1.
(Correction: pytest stops at the first collection error, so the test runner also hid the 7 tests of
the one test file that did import. Re-run with `--continue-on-collection-errors`, the first run is
7 failed, 3 errors. The runner now always passes that flag.)

Why it failed, and what changes:
- **Tester cut off at 2048 tokens:** 2 of 4 test files stop mid-string (SyntaxError). Tester cap
  raised to 3072. P3 will ask for shorter tests and keep the part that parses.
- **Coder used names it never imported** (`Set`, `Path`). The import chain broke the CLI's tests
  and the app run. P3 will add an undefined-name check before its retry.
- **Debugger cut off at 1024 tokens:** `llama3.1:8b` writes the whole file as one JSON tool call,
  which stopped mid-file, could not be parsed, and ended the loop. 5 of 6 `fix` calls ended this way,
  and they used 63% of the run's tokens. Cap raised to 2048. P3 will add a small-edit tool.
- **The bug was in a third file:** the traceback ended in `blocklist_manager.py`, but the debugger
  only got the test and the CLI. The pipeline now also passes the module where the traceback ends.
- **Noisy failure messages:** a collection error was about 1,500 characters, mostly pytest internals.
  The test runner now hides library frames (232 characters for the same error).
- **Usage lost on failure:** an agent that gave up after its retry reported no usage. Agents can now
  attach it to the error (`agent_error()`), and the pipeline counts it.

**For the demo:** even 3 FRs took 24 minutes, far over the 4–6 minute estimate in §1. The tester
and the debugger use 78% of the time. The live demo will need a warm cache or a recorded
`output/sample_run/`. We re-measure after the fixes.

### Demo mode again, after the first round of fixes (#10 updated, #12)
Same command, all real agents (architect as merged in #9, no patching). 3 modules.

| Stage | Run 1 s | Run 2 s | Run 2 calls | Run 2 prompt tok | Run 2 output tok |
|---|---|---|---|---|---|
| requirements | 83 | 68 | 4 | 2,807 | 1,068 |
| architect | 61 | 18 | 1 | 1,083 | 245 |
| coder | 176 | 133 | 4 | 2,461 | 2,417 |
| tester | 625 | **257** | 3 | 1,482 | 4,838 |
| debugger | 498 | 355 | 17 | 52,350 | 3,159 |
| **Total** | **1,449** | **835 (~14 min)** | **29** | **60,183** | **11,727** |

What improved: the architect produced a valid plan on its first call; no test file was cut off (the
tester's output fell from 10,880 to 4,838 tokens); the debugger now edits files (6 of 6 calls
changed a file; run 1: 1 of 6). 42% less wall time.

Still 0 tests passing, for two new reasons:
- **Circular imports.** Every coder saw every other module's signatures and imported them:
  `log_parser` imported `alert_engine` and even `cli`, and `alert_engine` imported `log_parser`.
  Every test file failed with "partially initialized module". **Fix (pipeline):** modules are built
  in plan order with the CLI last, and each coder sees only the modules before it, so a cycle
  cannot be written.
- **The debugger wiped a module.** It rewrote `alert_engine.py` with `write_file` and a
  `# ... (rest of the function remains the same)` placeholder, deleting 2 of its 3 functions. The
  file parsed, so it was accepted. **Fix (P3):** refuse a write that removes existing definitions.

## 3. Full pipeline timing
To do once P2 and P3 are merged: one cache-off CyberDefender run and one demo-mode run, with time
and tokens per stage from `result.json` (`stage_seconds`, `usage_by_agent`).

## 4. Before/after optimisation
To do in Y4.
