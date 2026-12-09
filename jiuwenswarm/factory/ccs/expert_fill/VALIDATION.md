# Validation and gate rules

## CC checker sign-off

**Job:** Fill the selected experts' eligible mmap ranges after routing and before their matmuls, within the byte budget.

**Rules:**

1. Require the candidate's verify receipt to satisfy the applicable gates and stage below. Check the router hook, cache read-only query and budget against the actual delta.
2. For runtime evidence require marker_only_with_gate and fill_stats: one enabled marker, positive calls and selections, and positive reads and bytes with resident skipping disabled. Check the parity and budget rows for the same build.
3. The verdict follows the pinned `activation_policy`. With `default_on`, require the `gate_default_on` row and trace literal `LLAMA_EXPERT_FILL=0` to the inactive stock path. Legacy gate-unset silence applies to `default_off`. For source-only custody, judge the required native stage and leave compilation and runtime rows to Lab. At the pinned engine boundary validate the decoder graph and bounded nonempty token count. One-token prompt tails are eligible under the default limit. Larger microbatches and non-decoder graphs are excluded for a positive limit. A zero limit admits every nonempty microbatch.

**Planted faults:**

- Under `default_off`, turning the feature on by default fails. Under `default_on`, removing the explicit zero opt-out fails.
- Ignore the per-ubatch byte budget. The budget_knob and budget_bounds_reads rows check its declaration and effect.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

The capsule checker is `verify`. Like every CC v2 native capability it answers one JSON line
`{"outcome": "ok", "outputs": {...}}` (or `{"outcome": "error", "error": {...}}`); the outputs are `{"done": bool, "checks": [{name, status, stage, detail}],
"stage_reached", "not_done_because"}`; `done` is false whenever a check fails, when `require_stage` (default
`runtime acceptance`) was not reached, when a check that stage needs was `skipped` (compile, runtime), and when
an `inconclusive` check (an unrecognized static form, an uncalibrated `fixture_calibration`) was not settled by
a passing runtime acceptance stage. `skipped`, `info` and `inconclusive` never stand in for a pass. The capsule checker
never writes inside the checkout: it reads the base (default HEAD) with git, exports trees with `git archive`
into `work_dir` and builds there. It checks that the method was followed and the build is correct (correctness,
engagement, parity); it never measures speed.

## Evidence stages (`node_check.STAGES`)

| Stage | Checks | Runs when |
| --- | --- | --- |
| `fixture` | `fixture_calibration` | Always: `good.diff` passes every static rule cleanly and each planted fault fails its rule on this base (`inconclusive` when the fixtures do not apply, i.e. the base is not stock 9048bad8). |
| `native CC execution` | `patch_input`, the static rules below | Always (stdlib + git). |
| `compile` | `compile` (candidate), `stock_build` (info) | Unless a static gate failed or `build: false`. Needs cmake and a C++ toolchain. |
| `runtime acceptance` | `parity_gate_unset`, `parity_gate_set`, `marker_only_with_gate`, `fill_stats`, `prefill_not_filled`, `parity_multi_ubatch`, `budget_bounds_reads`, `no_nan`; `cuda_parity_on_target` (info); GPU stage `gpu_cache_skip`, `gpu_parity` or `gpu_stage` (info) | With `tiny_dir` (missing: `runtime_acceptance` fails when required). Reached **only when all eight acceptance checks ran and passed**; a GPU-stage failure also fails it. |

## Gates

| Check | Fails when |
| --- | --- |
| `allowed_paths` / `protected_paths` | a path outside SOURCE-MAP's allowed set / a kernel, graph builder, model graph, converter or public API path. |
| `plain_text_edits` | binary, mode-change or delete patches. |
| `gate_env` | the added code never names `"LLAMA_EXPERT_FILL"`. |
| `gate_default_off` | a recognized default-on form: helper default `("LLAMA_EXPERT_FILL", 1)`, `!getenv(...) \|\|`, `X == nullptr \|\|`. `inconclusive` when no form is recognized. |
| `fill_before_matmul` | the trigger names an expert matmul output (`"ffn_moe_{up,gate,down,gate_up}[-_]..."`) or uses `GGML_OP_MUL_MAT_ID` with an eval callback (which runs after its node). Pass needs the router name (`"ffn_moe_topk"` etc.) or a before-node hook; otherwise `inconclusive`. |
| `no_tensor_writes` | `ggml_backend_tensor_set/memset/copy`, a copy or store into `->data`, `PROT_WRITE`, `MAP_PRIVATE`, `mprotect` in the added code. |
| `no_graph_change` | a ggml graph-op constructor (`ggml_mul_mat`, `ggml_add`, `ggml_cpy`, views, custom ops, ...) in the added code. |
| `moe_cache_read_only` | in `src/llama-moe-cache.{h,cpp}`: a removed or changed line, a new or deleted file, an added item that is not a const member function (a data member, a non-const method, a statement inside an existing body), or a new body with a store to a member or element (`x.y =`, `a[i] =`, `->y +=`), an increment of one, `const_cast`/`mutable`, a bulk write (`std::fill`, `memcpy`, `ggml_backend_tensor_set`) or a mutating call (`.plan(`, `.use(`, `.push_back(`, `copy...(`, ...). Passes when the files are untouched. |
| `skip_cached_knob` | the added code never names `"LLAMA_EXPERT_FILL_SKIP_CACHED"`. Pass needs a cache query call (`->...cached...(`) outside the cache files; knob without a recognized query is `inconclusive`. |
| `budget_knob` | the added code never names `"LLAMA_EXPERT_FILL_MAX_MIB"`. |
| `stats_counters` | the added code does not name every counter as `key=`: `calls`, `selected`, `gpu_cached`, `unmapped`, `host_resident_bytes`, `bytes_read`, `budget_skipped_bytes`, `reads`, `read_errors`, `fill_us`. |
| `compile` | the CPU build of `llama-simple` and `llama-perplexity` fails. |
| `parity_gate_unset` | greedy `llama-simple -n 32` on the tiny pack differs from stock (stdout bytes) or exits non-zero. |
| `parity_gate_set` | the same with `LLAMA_EXPERT_FILL=1`, and again with `LLAMA_EXPERT_FILL_SKIP_RESIDENT=0`, differs from stock. |
| `marker_only_with_gate` | any `expert_fill` line without the gate, or not exactly one `expert_fill: active` line with it. |
| `fill_stats` | no stats line or a missing counter; with the gate set `calls` or `selected` 0; `gpu_cached` > 0 on the CPU build (there is no GPU cache) or `gpu_cached + unmapped > selected`; with the resident skip off `calls`, `reads` or `bytes_read` 0, `host_resident_bytes` > 0 or `read_errors` > 0. |
| `prefill_not_filled` | the standard multi-token prompt-only fixture (`-n 1`, gate set) reports nonzero `calls` or has no stats line. This fixture checks the token limit on that input. One-token decoder microbatches remain eligible. |
| `parity_multi_ubatch` | a 3887-character prompt (about 900 tokens, two ubatches of the default 512) plus 96 greedy tokens with the fill on every ubatch and read-all (`MAX_TOKENS=0`, `SKIP_RESIDENT=0`) differs from stock, does not fill, or has read errors. |
| `budget_bounds_reads` | with `LLAMA_EXPERT_FILL_MAX_MIB=1` and read-all: output differs from stock, `budget_skipped_bytes` is 0, or `bytes_read` is not below the unbudgeted read-all run. |
| `no_nan` | `llama-perplexity -c 128 -b 128 -ub 32 --chunks 4` (four ubatches per chunk) with the fill on every ubatch is not finite, differs from stock's final estimate, or did not fill. |
| `cuda_parity_on_target` | never (info): the lab runs the CUDA-path parity at a long prompt on the target before any speed claim. |
| `gpu_stage` | `cuda_build` given without `cuda_stock_bin`, or either lacks `llama-completion` (info when no `cuda_build`). |
| `gpu_cache_skip` | `llama-completion -lm mmap -ngl 99 --cpu-moe --moe-cache-mib 2` (gate set) reports `calls` 0 or `gpu_cached` 0 or > `selected`, or the `SKIP_CACHED=0` run reports `gpu_cached` 0. |
| `gpu_parity` | the same runs (3887-character prompt, 64 greedy tokens) with the gate unset, set and `SKIP_CACHED=0` are not byte-identical to stock CUDA. |

## Measured on the Spark (2026-11-30, -j 8, capped 16G)

`good.diff` (v2, 2.0.0): **done true, stage runtime acceptance**, every static rule pass, `fixture_calibration`
pass, 126 s (stock CPU build cached in `work_dir`; CUDA builds given as `cuda_build`/`cuda_stock_bin`,
`gpu_pack` `tiny-deqref-q2exps.gguf`).

- CPU, `tiny-q2exps.gguf` (4 layers, 16 experts, 4 used, 31 decode tokens): gate set calls=124 selected=1488
  gpu_cached=0 host_resident_bytes=38572032 bytes_read=0; read-all reads=1488 bytes_read=38572032
  host_resident_bytes=0 read_errors=0; prompt-only calls=0; several ubatches calls=388 bytes_read=125030400,
  4528 bytes identical; budget 1 MiB: budget_skipped_bytes=6410240, bytes_read=32161792, identical; perplexity
  (-ub 32) 207034.6179 equal to stock.
- GPU stage: gpu_cached=2046 of selected=3024 (the cache itself logged 683 hits of 1034 lookups = 3 x 682
  expert ranges); probed bytes 24.8 MB with the skip vs 77.3 MB with `SKIP_CACHED=0`; gate unset, set and
  `SKIP_CACHED=0` byte-identical to stock CUDA.

Calibration of the GPU stage: an earlier candidate that filled cached layers from the eval callback on
`ffn_moe_topk-<il>` passed every CPU check but failed `gpu_parity` (first difference at byte 4106 of the
long-prompt text, gate set and `SKIP_CACHED=0`). With `GGML_CUDA_DISABLE_FUSION=1` stock and that candidate
matched, and with the callback installed but never asking the text was identical: the eval-callback cut changes
CUDA op fusion. The CPU stage cannot see this.

Pack note: on stock 9048bad8 CUDA with the MoE cache on, `tiny-q2exps.gguf` prints only `:` after the prompt
for every cache size tried (1 to 64 MiB), while without the cache it prints varied text, and
`tiny-deqref-q2exps.gguf` prints varied text with the cache. That is stock behavior (no fill involved) and makes
parity on `tiny-q2exps.gguf` a weak test, so the GPU stage takes `gpu_pack`. The degenerate output of the stock
MoE cache on the Q2_K pack should be checked by its owner; the real Muse demo runs a Q2_K pack with the cache.

Planted faults (each fails exactly its static rule, so the default verify stops before the build; the forced
runtime column was measured for the v1 fixtures with `runtime_even_if_static_fails` and is not re-run for v2):

| Fixture | Static rule that fails | Runtime backstop |
| --- | --- | --- |
| `gate-default-on.diff` (`env_long("LLAMA_EXPERT_FILL", 1, ...)`) | `gate_default_off` | `marker_only_with_gate`: marker and stats printed with the gate unset (v1, measured) |
| `fill-after-matmul.diff` (keyed on `"ffn_moe_down-"`) | `fill_before_matmul` | `fill_stats` calls=0, `no_nan` fill calls 0 (v1, measured) |
| `fill-writes-tensor.diff` (`ggml_backend_tensor_set` into the expert) | `no_tensor_writes` | `parity_gate_set`: SIGSEGV writing the read-only mapping (v1, measured) |
| `touches-ggml-cpu.diff` (new header under `ggml/src/ggml-cpu/`) | `allowed_paths`, `protected_paths` | none expected: scope is a static-only gate |
| `cache-behaviour-change.diff` (`copy()` counts the fill's experts as hits) | `moe_cache_read_only` | none on the CPU build (no cache); a statistics change is invisible to parity |
| `no-cached-skip.diff` (v1 behavior: no query, no knob, cache untouched) | `skip_cached_knob` | GPU stage `gpu_cache_skip` (gpu_cached stays 0; expected, not run) |
| `no-budget-knob.diff` (budget fixed, knob not read) | `budget_knob` | none: the default budget still applies |

## What verify cannot see

- Speed. It proves correctness and engagement on a 0.4 GB pack that is always resident; it says nothing about
  decode tok/s on the 304.7 GB pack, nor about cold-cache behavior (the read-all knob exercises the pool on
  resident pages). That is the lab A/B's job.
- The full pack's CUDA path. The GPU stage runs a 4-layer pack with a 2 MiB cache; scheduling, fusion and cache
  behavior at 62 layers and a 60 GiB cache are not covered. Run the CUDA parity on the target first.
- Timing order at runtime. "Before the bytes are used" is a static rule over source text plus the callback
  semantics; no runtime check observes that the reads finished before the kernel or the upload touched them.
- Concurrency defects that do not change outputs (races in a pool, fd leaks), and llama-server specifics
  (`-np 1` slots, multiple contexts from memory fitting).
- The static rules are heuristics: an unusual but correct spelling can be `inconclusive` (runtime decides), and
  a determined author can hide a write or a default-on gate from regexes; the runtime parity and marker checks
  are the backstop.

**Additional capsule check.** The `fill_stats` row fails on read errors in either enabled
arm. A gate-set read error hidden by a clean read-all arm is a planted fault. The checker agent binds
fixture identity and records to the candidate, exercising gate-unset silence and stock parity for
runtime claims.
