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

## 2. Full pipeline timing
To do once P2 and P3 are merged: one cache-off CyberDefender run and one demo-mode run, with time
and tokens per stage from `result.json` (`stage_seconds`, `usage_by_agent`).

## 3. Before/after optimisation
To do in Y4.
