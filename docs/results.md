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

### Demo mode on main, after #10 and #12 were merged (run 3, 2026-11-22)
Same command. 3 modules (`log_parser`, `rules`, `cli`).

| Stage | Run 1 s | Run 2 s | Run 3 s | Run 3 calls | Run 3 prompt tok | Run 3 output tok |
|---|---|---|---|---|---|---|
| requirements | 83 | 68 | 78 | 4 | 2,807 | 1,098 |
| architect | 61 | 18 | 18 | 1 | 1,115 | 251 |
| coder | 176 | 133 | 123 | 3 | 1,718 | 2,265 |
| tester | 625 | 257 | 246 | 3 | 1,487 | 4,706 |
| debugger | 498 | 355 | 268 | 15 | 47,927 | 2,558 |
| **Total** | **1,449** | **835** | **737 (~12 min)** | **26** | **55,054** | **10,878** |

| Tests (passed / failed / errors) | Run 1 | Run 2 | Run 3 |
|---|---|---|---|
| initial | 0 / 0 / 3 | 0 / 0 / 3 | **3 / 18 / 0** |
| after 2 repair rounds | 0 / 0 / 3 (re-counted: 0 / 7 / 3) | 0 / 0 / 2 | 3 / 18 / 0 |
| app (`scan auth.log`) exit code | 1 | 1 | 2 |

Runs 1 and 2 used the runner that stopped at the first collection error, so their failed counts are
too low; run 1's final state was re-counted with the fixed runner.

No circular imports and no import errors: every test file now runs. The repair rounds still changed
nothing, for three reasons:
- **The agents do not agree on dict keys.** Events and alerts are plain dicts, and the plan lists only
  function signatures. The `rules` coder wrote alerts with `alert_level`, its tester read `severity`;
  `rules` read `event_type`, `log_parser` wrote `type` (the app's `KeyError`). FR1 names the event
  fields, but the `rules` agents see only FR2. **Proposed fix:** the architect writes the shared
  record shapes once (e.g. `event: type, user, src_ip, timestamp`) and the coder and tester get them.
  This is a schema change, so both owners agree on it first.
- **The debugger's text tool calls were invalid JSON.** Re-running one round with every reply logged:
  4 of 4 calls failed to parse. The first was a sensible whole-file fix (535 tokens, under the 2048
  cap), rejected only because `llama3.1:8b` escaped `'` as `\'`, which JSON does not allow. The
  agent then treated it as cut off and told the model not to send whole files, and the model's small
  `replace_in_file` calls were malformed too. **Fix (P3):** accept `\'`, and say "cut off" only when
  the reply reached the token cap.
- **The test runner sent the debugger only 10 failures in total**, in file order: none of
  `test_rules.py`'s 8, and 2 of `test_log_parser.py`'s 6. **Fixed:** at most 3 failures per test
  file, so every failing file is repaired, with a shorter debugger prompt.

### Warm-cache replay, for the live demo (2026-11-22)
Same input with the cache on: one run fills the cache, the next replays it. Every stage still runs as
an MCP call, and the tests and the app run for real; only the LLM answers come from the cache.

| Run | Wall time | LLM calls | Tokens | Cache hits | Tests per round (passed / failed / errors) |
|---|---|---|---|---|---|
| Cold, cache on (fills it) | 1,043 s | 23 | 76,063 | 4 | 3/20/0 → 1/13/1 → 0/14/1 |
| Warm, before the fix | 194 s | 4 (debugger) | 18,757 | 24 | 3/20/0 → 1/13/1 → 0/14/1 |
| Warm, after the fix | **10 s** | **0** | **0** | 31 | 3/20/0 → 1/22/0 → 1/22/0 |

Before the fix, the debugger missed the cache: its prompt holds the failure messages, which contained
pytest's numbered temp folder (`pytest-4`, then `pytest-9`) and object addresses (`at 0x10b521d10`).
The test runner now writes `<tmp>/` and drops addresses, so the same failure gives the same prompt.
(The last row's rounds differ from the first two because the debugger cache was refilled once with
the new prompts; the replay then matched that run exactly.)

Also seen in both cache-on runs: **the debugger made things worse**, from 3 passing tests to 0 or 1.
Its edits to `alert_engine.py` broke tests that had passed.
The orchestrator now undoes a debugger change that leaves fewer tests passing (PR #15); run 4 below is the first real run with it.

### Demo mode on main, after the debugger fixes (run 4, 2026-11-23)
Same command, cache off, on `main` at `de7eba2`: the debugger parses llama's tool calls and refuses a
write that drops a function or class (#17), failed agents report usage (#18), and the orchestrator
undoes a fix that leaves fewer tests passing (#15). No shared records yet (#22 and the prompts are
still open). 3 modules (`log_parser`, `rule_engine`, `cli`).

| Stage | Run 3 s | Run 4 s | Run 4 calls | Run 4 prompt tok | Run 4 output tok |
|---|---|---|---|---|---|
| requirements | 78 | 68 | 4 | 2,807 | 1,100 |
| architect | 18 | 43 | 2 (1 retry) | 2,283 | 762 |
| coder | 123 | 176 | 4 (1 retry) | 2,298 | 3,408 |
| tester | 246 | 253 | 3 | 1,499 | 4,916 |
| debugger | 268 | 612 | 18 | 66,526 | 6,777 |
| **Total** | **737** | **1,158 (~19 min)** | **31** | **75,413** | **16,963** |

| Tests (passed / failed / errors) | Run 3 | Run 4 |
|---|---|---|
| initial | 3 / 18 / 0 | 3 / 18 / 0 |
| after repair round 1 | 3 / 18 / 0 | 3 / 18 / 0 |
| after repair round 2 | 3 / 18 / 0 | 3 / 18 / 0 |
| app (`scan auth.log`) exit code | 2 | 1 |

**The debugger now acts.** In run 3 none of its tool calls parsed, so it wrote nothing. In run 4 its
6 `fix` calls made 20 tool calls (12 `read_file`, 5 `run_pytest`, 3 `write_file`) and changed
`cli.py` once and `log_parser.py` twice. It is now 79% of the run's tokens (73,303 of 92,376), mostly
prompt tokens, because each loop step re-sends the whole conversation.

**But its writes dropped imports.** After round 0, the CLI and parser tests failed on wrong values
(`assert 'unknown command' in "usage: ..."`, `{'type': 'Failed ...'} == {'type': 'failed_login', ...}`).
After round 1, `cli.py` had lost `import argparse` and `log_parser.py` had lost `import re`, so the
same tests failed with `NameError`. Round 2 put `re` back in `log_parser.py`; `cli.py` stayed broken,
which is also why the app exits with `NameError: name 'argparse' is not defined`.

**Why neither check caught it:**
- The write guard (#17) compares functions and classes only. The model rewrote whole files, kept
  every `def`, and left out the import lines. **Fix (P3, in ISSUES.md):** count imported names as
  definitions too, so a write that drops `import argparse` is refused like one that drops a function.
- The rollback (#15) compares the pass and error counts. The broken tests were failing already, and
  a `NameError` inside a test is a failure, not an error, so the counts stayed 3 / 18 / 0 and the
  change was kept.
  **Fixed:** at the same pass count, the rollback now also undoes a change after which a failing
  test newly fails with `NameError` or `ImportError` (a backup for the write guard).

The remaining failures are the dict-key mismatch from run 3: the parser returns `{}` or
`'type': 'Failed ...'` where the tests expect `'type': 'failed_login'`, and the rule engine's tests
read `severity`, which its alerts do not have (`KeyError: 'severity'`). Shared records (#22 plus the
architect, coder and tester prompts) target exactly this.

### Demo mode with shared records: `output/sample_run` (run 5, 2026-11-26)
Same command, cache off, on `main` at `d47ff9f`: the architect plans shared records (#22, #25), the
coder and tester get them, and the debugger puts back imports an edit dropped (#26). This run is the
committed `output/sample_run/`. 3 modules (`log_parser`, `rules`, `cli`).

| Stage | Run 4 s | Run 5 s | Run 5 calls | Run 5 prompt tok | Run 5 output tok |
|---|---|---|---|---|---|
| requirements | 68 | 76 | 4 | 2,807 | 1,074 |
| architect | 43 | 46 | 2 (1 retry) | 2,431 | 787 |
| coder | 176 | 137 | 3 | 2,022 | 2,425 |
| tester | 253 | 302 | 3 | 1,799 | 5,049 |
| debugger | 612 | 828 | 19 | 74,722 | 10,894 |
| **Total** | **1,158** | **1,484 (~25 min)** | **31** | **83,781** | **20,229** |

| Tests (passed / failed / errors) | Run 4 | Run 5 |
|---|---|---|
| initial | 3 / 18 / 0 | 4 / 20 / 0 |
| after repair round 1 | 3 / 18 / 0 | 4 / 20 / 0 |
| after repair round 2 | 3 / 18 / 0 | 4 / 20 / 0 |
| app (`scan auth.log`) exit code | 1 | **0** (prints `0 alerts`) |

The architect planned 3 records:

```
SSHEvent:  dict: type (str), user (str), src_ip (str), timestamp (datetime)
FlowEvent: dict: timestamp (datetime), src_ip (str), dst_ip (str), dst_port (int), protocol (str), bytes (int), packets (int)
Alert:     dict: rule (str), severity (str), src_ip (str), timestamp (datetime)
```

**Keys now agree.** The parser, the rules and their tests use the same keys; the `KeyError:
'severity'` and `event_type`/`type` mismatches of runs 3 and 4 are gone, and no import was dropped.
The app runs to the end for the first time.

**Values still do not.** The records give `type (str)` but not its values, so the parser returns the
log word (`'Failed'`, `'Accepted'`) while the rules and tests expect `'failed_login'` and
`'successful_login'`. That one mismatch fails the parser tests and is why the app finds `0 alerts` in
`auth.log`. The same gap breaks port scans: the rules check `event['type'] == 'flow'`, a key
`FlowEvent` does not have. The other failures are test-side: the CLI tests call `main([log])`
without the `scan` command, and the parser tests expect year 2023 from syslog lines that have no
year (the parser gives 1900).

**The debugger did not help this time.** 6 `fix` calls: 4 changed nothing, 1 changed `rules.py`
without changing the counts, and 1 failed with Ollama's `token repeat limit reached`. It used 82% of
the run's tokens (85,616 of 104,010).

## 3. Full pipeline timing
All 11 CyberDefender FRs, cache off, on `main` at `3d57281` (rollback with the missing-name check,
#24; before shared records and the import restore). It made 11 modules. Ollama was stopped during
repair round 2, so the run wrote no `result.json`: times are from the progress log and there are no
token counts. The demo-mode column is run 4 (§2).

| Stage | Full, 11 FRs (s) | Demo, 3 FRs, run 4 (s) | Full per module (s) |
|---|---|---|---|
| requirements | 186 | 68 | — |
| architect | 65 | 43 | — |
| coder | 816 | 176 | 74 |
| tester | 643 | 253 | 58 |
| tests, initial | 8 | — | — |
| debugger, round 1 | 1,292 | — | 117 per failing file |
| **Up to the end of round 1** | **~3,014 (50 min)** | 1,158 (both rounds) | |

| Tests (passed / failed / errors) | Full, 11 FRs |
|---|---|
| initial | 7 / 22 / 4 |
| after repair round 1 | 8 / 21 / 4 |

- **Writing code and tests scales linearly:** 130–145 s per module (11 modules in 1,459 s, 3 in
  429 s). The debugger scales with the number of failing test files: 11 `fix` calls in round 1.
- **The rollback fired for real.** Of the 11 `fix` calls in round 1, 6 changed nothing and 5 changed
  a file; 3 of those 5 left fewer tests passing (`anomaly_detection.py` 8 → 7, `log_parser.py`
  8 → 6, `rules.py` 8 → 7) and were undone. The 2 kept changes raised the count from 7 to 8.
- **Round 2 did not finish.** Its first call failed with Ollama's `token repeat limit reached` (the
  model looped on the same tokens; the pipeline logged it and went on), and the next calls found
  Ollama stopped.
- A full run is about 1 hour, which is why the demo uses 3 FRs.

## 4. Before/after optimisation
Every row is measured on a real run above, with the same inputs before and after; the section it
comes from is in the last column.

### Tokens and time
| Change | Before | After | From |
|---|---|---|---|
| Requirements: one call per FR instead of one spec call | 1 call, 3,598 prompt + 3,072 output tok (cap), 183 s, **cut off, invalid JSON** | 12 calls, 6,242 + 3,435 tok, 286 s, all 31 criteria word for word | §1, §2 |
| Architect prompt fixes (#9) | 0 of 4 plans valid; run 1: 2 calls, 61 s | 5 of 5 valid; run 2: 1 call, 18 s | §2 |
| Tester: higher cap, shorter tests, keep what parses (#10, #12) | run 1: 625 s, 10,880 output tok, 2 of 4 files cut off | run 2: 257 s, 4,838 tok, none cut off | §2 |
| Library frames hidden in failure messages | collection error ~1,500 chars | 232 chars | §2 |
| Response cache (demo mode, 3 FRs) | cold: 1,043 s, 23 calls, 76,063 tok | warm: 194 s, 4 calls, 18,757 tok | §2 warm-cache |
| Same failure gives the same message (no temp paths or addresses) | warm: 194 s, 4 calls, 18,757 tok | warm: **10 s, 0 calls, 0 tok** | §2 warm-cache |

Demo-mode wall time went from 1,449 s (run 1) to 737 s (run 3), -49%. Run 4 took longer (1,158 s)
because the debugger finally works: its tool calls parse, so it runs its full loop (612 s, 79% of the
tokens). Each debugger step re-sends the whole conversation, so its prompt tokens grow with every
tool call; it is now the main cost to cut.

### Correctness
| Change | Before | After | From |
|---|---|---|---|
| Keep running other test files after a collection error | runs 1-2: 0 / 0 / 3 (one broken file hid the rest) | run 3: 3 / 18 / 0, every test file runs | §2 |
| Build modules CLI-last, each coder sees only earlier modules | run 2: every test file failed with a circular import | runs 3-4: no circular imports | §2 |
| At most 3 failures per test file (was 10 in total) | `test_rules.py` sent 0 of its 8 failures | every failing file reaches the debugger | §2 run 3 |
| Lenient tool-call parsing, "cut off" only at the cap (#17) | run 3: 0 of 4 tool calls parsed, 0 writes | run 4: 20 tool calls, 3 writes | §2 run 4 |
| Undo a debugger change that makes tests worse (#15, #24) | cache-on runs: 3 passing → 0 or 1 | full run: 3 of 5 changes undone (8 → 7, 8 → 6, 8 → 7), the count rose 7 → 8; not triggered in run 4 (the counts never fell; #24 would have undone the dropped imports) | §2 run 4, §3 |
| Shared records in the plan, given to every coder and tester (#22, #25) | runs 3-4: `type` vs `event_type`, `KeyError: 'severity'`; 3 / 18 / 0; app exit 2, then 1 | run 5: keys agree across modules; 4 / 20 / 0; app exit 0 | §2 run 5 |

### Not better yet
Generated tests passing went from 3 of 21 (runs 3-4) to only 4 of 24 (run 5). Shared records fixed
the key mismatches, but not the values: the records name `type (str)` without its allowed values, so
the parser returns `'Failed'` where the rules and tests expect `'failed_login'`. The next step is to
have the architect list allowed values for fields like `type` in the records (its prompt already
shows the form, `status (str: 'open' | 'paid')`, but the model left it out). The debugger, now the
main cost (82% of tokens), did not fix any of these in run 5.
