# Verification method

Run these checks in order and retain the diff, source pin, workload identity, pack receipt, commands and outputs with
the task.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run the capsule's unittest suite. Exercise a good diff, a commented and a missing INFO marker, a stats line missing a field, a protected-path edit (a CUDA kernel, an architecture file), an inapplicable diff, a gate that enables by default and a gate without the literal `1`. Run `helpers/remap_ids.py` on a synthetic map: every expert appears once, the slots of each bank ascend, a miss reads a distinct zero slot, fewer zero slots than selected experts is refused, and the two-bank sum equals the single-bank result exactly for hot sets empty, partial and full. Replay the candidate's remap on the same map and ids and compare the per-bank id lists. |
| 2 | native CC execution | Call `verify` on the owned checkout and diff. Require a passing `git apply --check`, the path allowlist, the protected-path scan, an added default-off gate declaration, the three INFO marker signatures with every stats field named, and a `gate_unset_silence` result of `pass` or an explained `inconclusive`. Check by inspection what the scan cannot see: the gate is read once before the layer loop, no `-1` reaches a `mul_mat_id`, the combine sits before the bias, the post-expert norm and the router weights, a layer without a map takes the stock graph, and no kernel or encoder changed. |
| 3 | compile | Review the verifier's best-effort `g++ -fsyntax-only` result for new sources and headers. Then compile every changed translation unit under the configured engine build (CUDA, `121a-real`) and link a runnable binary. `llama-graph.cpp` and `llama-model.cpp` are part of the library; build the library and `llama-server`. |
| 4 | runtime acceptance | In one frozen configuration on a small MoE model, with the stock pack and a pack cut by the tool capsule: stock engine with the stock pack; patched, gate unset, stock pack; patched, gate set, stock pack (`inactive (stock pack)`); patched, gate set, split-only pack (hot type equal to cold type, so only the layout differs); patched, gate set, mixed pack. Require equal greedy stdout and equal logits for the first four, one `active` and one `stats` line for the last two with positive `banked_layers`, `hot_experts` and `hot_nodes`, `hot_experts + cold_experts == experts`, CUDA graphs still on (no `mul_mat_id` fallback that synchronizes the stream), and for a batch of several tokens that no id repeats within a token in any bank launch. Run a ubatch of one token and one of 8, 32 and 512 tokens: the three code paths (MMVQ, few-row MMQ, MMQ) all run. Stock engine with a banked pack must fail at load with the stock missing-tensor message. |
| 5 | hardware measurement | If authorized, on the DGX Spark: decode and prefill speed, storage reads, page faults, power and clocks of the banked pack against the stock pack and a uniform pack of the same size, same frozen workload and the factory's paired method, with the hot bank on the device and the cold bank on the host (design question 1). Report null and negative outcomes as measured. |
| 6 | quality | Perplexity or the contract's task score, with KL divergence against a higher-precision reference where one exists, of the banked pack against the stock pack and a random-hot control at the same size. The planner's hot set comes from routing counts, which need not predict sensitivity. |

Use the [CC v2 Host command](VALIDATION.md) for a receipt. The equivalent native stdin packet is
`{"capability":"verify","inputs":{"checkout":"/owned/llama.cpp","diff_path":"/owned/candidate.diff"}}`.
Relative patch paths resolve from the native process working directory. Omitting `diff_path` checks staged, unstaged
and nonignored untracked edits against HEAD. The verifier expects adjacent added C++ declarations equivalent to
`const char * gate = std::getenv("LLAMA_EXPERT_PRECISION_BANKS");` and
`const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;`
(either may carry `static`). Use `LLAMA_LOG_INFO` with each required literal prefix in added lines:
`expert_precision_bank: active`, `expert_precision_bank: inactive (` and `expert_precision_bank: stats`. The stats
literal must name every field in `layers, banked_layers, experts, hot_experts, cold_experts, hot_nodes, cold_nodes`.
For an existing part include the final declarations and log calls in the candidate diff, rather than relying on
strings outside the diff. The static scans check source shape. Inspect control flow and use runtime acceptance to
establish behavior. The syntax probe checks an isolated overlay of the patched files.

Any failed check makes verifier `done` false. A skipped syntax probe permits static completion and supplies no compile
evidence. A fixture pass establishes fixture coverage, an apply pass applicability, a configured compile compilation
and linking. Use runtime acceptance for parity, activation and observed fallback and hardware measurement for a speed
claim. Do not infer runtime engagement, output parity or speed from a fixture, a signature check or a compile.

## Gate-unset silence check

Inspect `verify` result `gate_unset_silence` and trace any inconclusive call through the local code and its callers.
Review first use, fallback and teardown for an early stock return with no component work beyond one cached `getenv`
check. Inspect `gate_read_cached`: a read inside `build_moe_ffn` or the layer loop runs once per graph build and must be
`static`. In the gate-unset arm at `-lv 4`, require the saved server log to pass:

```sh
python helpers/check_markers.py candidate-unset.server.log --name expert_precision_bank --expect-silent
python helpers/compare_outputs.py stock.stdout candidate-unset.stdout candidate-stockpack-set.stdout
```

Require all component marker lines to come from gate-set arms.

## Design questions, answered from the pinned source

Everything below is at `9048bad8d6e3a0f9f1726e238e451181c7e02613` (b12493) with file and line from
[SOURCE-MAP.md](SOURCE-MAP.md). What is arithmetic or inference is marked; no number here is a measurement on the
Spark.

### The id mechanism the pin gives us

`ggml_mul_mat_id` documents that an id of -1 skips a slot and zeroes its output (`ggml.c:3401`), but the commit that
added the rule excluded CUDA, and the CUDA kernels index the matrix with the id as given (`mmvq.cu:668`, `mmvq.cu:948`;
`mmid.cu:57` groups slots by `expert_used == expert`, so, by inference from that comparison, a -1 matches no expert and its output slot is never written). The CPU
backend honors -1 (`ggml-cpu.c:1672`). The stock MoE cache already solves the same problem for CUDA with zero slots:
`llama-moe-cache.cpp:451` appends `n_zero` slots that stay zero (up to `n_expert_used`, at most 64) plus one padding
slot "because CUDA MMQ can read past the last expert" (`:452`), a zero slot is used at most once per token (`:185`),
and the cached and the host-computed halves are summed, "each reads the others as zero"
(`llama-moe-cache.cpp:958`, from `build_experts` at `:949`). The banks reuse that mechanism: the tool writes
`zero_slots` all-zero slabs at the end of each bank, the remap sends a slot whose expert is in the other bank to a
zero slot of this bank, and the add is exact. Zero bytes dequantize to exactly zero in every type on the ladder
(their scales are zero), the activation of a zero projection is `silu(0) * 0 = 0`, and `x + 0 = x`, so a banked layer
gives the same value as one stacked tensor of the same expert bytes. That is also the strongest acceptance test: a
split-only pack must reproduce the stock logits.

### 1. Hot bank resident, cold bank streamed?

Yes. Evidence and reasoning:

- Placement is decided per tensor name by the stock override scan (`llama-model-loader.cpp:1330`; `-ot` at
  `arg.cpp:2729`, `--cpu-moe` at `arg.cpp:2735`). The new tensor names make `ffn_.*_exps_hot=CUDA0` and
  `ffn_.*_exps_cold=CPU` expressible with no change to the option parser. The placement capsule's byte-budget plan
  already installs overrides this way.
- A CUDA buffer cannot wrap the model mmap: the CUDA device reports no `buffer_from_host_ptr`
  (`ggml-cuda.cu:6189`, `6773`), which `llama-model.cpp:2063` requires, and `integrated` is forced to false at this
  pin (`ggml-cuda.cu:345`), so GB10 is handled as a discrete device for buffers. A hot bank on the device is a
  one-time copy at load, never evicted (nothing caches or evicts a plain weight tensor), and charged once to the
  shared 128 GB pool. A cold bank on the CPU buffer type keeps the mmap, whose page cache the kernel can evict and
  that `llama-mmap.cpp:738` advises (`POSIX_MADV_RANDOM`, `WILLNEED` ranges).
- The stock MoE cache serves exactly the host-resident part (`llama-moe-cache.cpp:891`, `build_lookup` works only for
  layers whose experts are in host memory, enabled by `--moe-cache-mib`, `arg.cpp:2752`). With banks it caches the
  cold bank only, so its misses cost cold-bank bytes (IQ2_XXS) and the hot experts never pay for a miss.
- On Muse the expert bytes (191.81 GiB) exceed memory, so the cold bank must stream. The streamed bytes per token and
  layer fall to `n_expert_used x (1 - hot coverage) x 12.375 MiB` (inference from the tool's per-expert size, where
  hot coverage is the share of routed slots that land in the hot bank, taken from the profile and to be measured).
- The two copies at load (page cache and the device buffer) are transient: the page cache is evictable.
  Record the effective buffer type of every bank tensor; a hot bank left on the host loses the point.

### 2. Which higher-precision type suits hot experts on sm_121?

Default IQ4_XS, with Q4_K and NVFP4 as measured alternatives. Evidence:

- Every candidate has a CUDA `mul_mat_id` path at this pin (`ggml-cuda.cu:6324` list, `mmq.cu:395` list), so none
  leaves the CUDA path; MMVQ accepts all of them up to batch 8 on this architecture (`mmvq.cu:281`, `mmvq.cuh:3`).
- The Spark has device-specific tuning for the few-row MMQ: for `GGML_CUDA_CC_DGX_SPARK` (1210, `common.cuh:62`) it
  returns a minimum of 8 columns for IQ4_XS and IQ4_NL and 2 for the other listed types (`mmq-few.cu:891`), and it is
  built only for the device code `121a` (`ggml-cuda/CMakeLists.txt:68`, the comment at `mmq-few.cu` states the L2
  prefetch is in that device code). The listed types are Q8_0, Q3_K to Q6_K, IQ3_S, IQ4_NL and IQ4_XS
  (`mmq-few.cu:29`); IQ2_XXS (the cold type), MXFP4 and NVFP4 are not in it. So a hot IQ4_XS bank runs on the
  tuned kernel for the small batches speculative verification produces, and the IQ2_XXS cold bank cannot.
- IQ4_XS is 4.25 bits (25.5 MiB per Muse expert), needs no importance matrix (`llama-quant.cpp:933`) and has a
  256-value block that Muse's 4096-wide rows satisfy. Q4_K costs 4.5 bits and has the same few-row tuning at 2 columns.
- MXFP4 and NVFP4 are the Blackwell-native option: `blackwell_mma_available` (`common.cuh:397`) and
  `mmq.cu:127` switch them to native FP4 tensor core instructions with 4-bit activations by default. That may be the
  fastest prefill type on GB10 and it changes numerics (the activations are FP4, an effect `GGML_PREC_Q8` can undo,
  `mmq.cu:115`). It is not measured here, and NVFP4 carries per-expert scale tensors (`llama-model.cpp:1897`) that
  the pack splits and the graph applies per bank (`llama-graph.cpp:1783`).
- Verdict: ship IQ4_XS as the hot default; the first hardware arms are IQ4_XS, Q4_K and NVFP4 on the same hot set,
  scored on quality and on tokens per second under the shared power budget.

### 3. What does the extra matmul-by-id cost per layer?

Count from the graph. Stock `build_moe_ffn` builds, per layer, the up and gate `mul_mat_id` and the down
(`llama-graph.cpp:2445`); CUDA fuses up, gate and the GLU into one launch when the pattern matches
(`ggml-cuda.cu:2143`), so stock is about two `mul_mat_id` launches. A banked layer adds, from the design above
(inference, to be confirmed from the built graph's node list):

- one more up/gate/GLU launch and one more down launch, one `ggml_add` of the two results;
- the remap: one `get_rows` of the per-layer table by the router ids, then for each bank a multiply, an add and a cast
  to I32, about 7 small element-wise nodes.

That is about ten extra nodes per layer, 620 for Muse's 62 layers per decode token, each a small kernel with no
weight traffic. They stay inside one CUDA graph only if no `mul_mat_id` takes the stream-synchronizing fallback
(`ggml-cuda.cu:2517`, which disables graph capture for the whole graph at `ggml-cuda.cu:3239`); both bank types must
therefore stay on MMVQ, MMQ or few-row MMQ. The per-node time on GB10 is not measured and is not estimated here: take
it from a profile of the built graph (`hot_nodes` and `cold_nodes` give the counts to multiply).

The weight traffic matters more than the launches on decode, which is memory-bound. A slot that misses a bank still
runs a block that reads a zero slab (`mmvq.cu:668`: one block per slot). If each miss used its own zero slot, a
decode token would read up to `n_expert_used` extra slabs per bank. For `n_tokens == 1` MMVQ handles slots
independently, so the remap points every miss at the same zero slot and the bytes read are one slab that stays
cache-resident; for `n_tokens > 1` the distinct zero slots are needed for MMQ (inference from `mmid.cu:57` and the
MoE cache rule at `llama-moe-cache.cpp:185`), where a batch reads each expert slab once anyway. Whether MMQ tolerates
repeated ids is not established at this pin; running that probe on the target would let the pack carry 2 zero slots
instead of `n_expert_used + 1` (about 16 GiB less on Muse, see the tool's METHOD).

### 4. How does it interact with the expert weight cache and placement capsules?

- Stock MoE cache (`llama-moe-cache.h:35`): it takes the layer's expert tensors and the selected experts
  (`llama-graph.cpp:2432`). With banks, pass it the cold bank and the cold ids: its slot map is sized from the
  tensor's expert axis (`n_cold + zero_slots`), the zero slabs are ordinary slots to it (they upload once and stay),
  and the hot bank bypasses it. Its merge add (`llama-moe-cache.cpp:958`) and the bank add compose: cold chain =
  cache result; the bank add comes after.
- Expert weight cache capsule (`engine.build_expert_weight_cache`, gate `LLAMA_EXPERT_CACHE`): it keys staged slices
  by the stock expert ids. v1 refuses to combine them: `inactive (expert cache gate set)`. Combining needs that
  capsule to accept bank-local ids; leave it as a follow-up task.
- Weight placement planner (`placement.build_weight_placement_planner`): its offline plan is by tensor name and byte
  budget. With banks its regexes must match `_exps_hot` and `_exps_cold`, the hot bank is a fixed resident class to
  charge before the cache size is chosen, and bank tensor sizes include the zero slots.
- Capacity ledger: the hot bank bytes plus the zero slabs are a fixed claim on the shared pool, in the same ledger as
  KV, compute buffers and the cache.

## Muse Spark Open facts the method relies on

Read from the GGUF headers of the UD-IQ2_XXS shards on the Spark (details in the tool capsule's METHOD): 62 MoE
blocks, 256 experts, 8 used per token, expert tensors `[4096, 4096, 256]` of type IQ2_XXS in all 186 expert tensors,
12.375 MiB per expert, 3168 MiB per layer, 191.81 GiB in all, no shared expert and no per-expert scale tensors,
`moe_latent_size` 4096. `muse-spark.cpp:172` passes the three expert tensors and `probs_in` (the router logits) to
`build_moe_ffn`, whose `post_exp_norm` (`llama-graph.cpp:2622`) runs after the experts: the bank add must come before it.
All 62 layers are routed, so 62 layers x about ten extra nodes is the launch count to measure.

## Real effect: what to compare against

A component can be on and do nothing. Compare the candidate with stock under identical settings and report the
difference, including a null or negative one:

- Stock engine and stock pack (the arm the banked pack must match when it is split-only, and beat on quality at equal
  size when it is mixed).
- The same pack content unbanked at one uniform type of equal total bytes.
- A random-hot control with the same hot count, and the planner's hot set.
- Same model, flags, placement, load mode, thread count, power mode, prompt, seed and length in every arm; only the
  gate and the pack change. Require `hot_nodes` and `banked_layers` positive before reading any timing.

## Resource admission

The hot bank is a fixed device claim: its bytes (and the zero slabs of both banks) come from the shared capacity
ledger before the MoE cache size and the KV cache are chosen. The component reads the bank sizes from the tensors,
and refuses to load with `inactive (<reason>)` when the hot bank does not fit the free device memory minus the
headroom the contract names; the stock fallback is the stock pack, not a smaller bank.

## Gates

Plain-English pass and fail conditions for a node check and a release gate. Each is checkable from the diff, the logs
or the counters.

**Pass** when all of these hold:

- With `LLAMA_EXPERT_PRECISION_BANKS` unset, the `expert_precision_bank: ` prefix appears nowhere in a `-lv 4` server
  log, stdout is byte-identical to stock, and the diff shows only one cached `getenv` check on that path.
- With the gate set and a stock pack, the log carries one `inactive (stock pack)` line and stdout is byte-identical
  to stock.
- With the gate set and a banked pack, the log carries one `expert_precision_bank: active` line and one
  `expert_precision_bank: stats` line whose fields satisfy `helpers/check_stats.py` (`hot_experts` plus
  `cold_experts` equal to `experts` is checked from the pack's map).
- A split-only pack gives greedy tokens and logits equal to the stock pack; a mixed pack differs only where its hot
  experts are selected.
- Ids reaching `mul_mat_id` are never -1 and, for more than one token, never repeat within a token in a bank launch;
  CUDA graphs are not disabled by the banks.
- `verify` returns `done: true` with no failed check, and every `inconclusive` or `skipped` result has a written
  explanation.

**Fail** when any of these hold:

- Any `expert_precision_bank: ` line with the gate unset, any extra work on the unset path (a counter read, an
  allocation, a lock, a log call, a graph node) or any change to stock output.
- A banked layer loaded with a map that omits or repeats an expert, or a bank of the wrong size, run anyway.
- A -1 id passed to a CUDA `mul_mat_id`, or a combine placed after the bias, the post-expert norm or the router weights.
- An edit to a kernel, an encoder, the router, the mixture weights, the sampler, an architecture file or the MoE
  cache sources; an edit outside the allowlist or inside a protected path; a diff that does not apply; a syntax error
  in a new file.
- A claim of engagement from a log that has only `inactive (...)`, or counters that are all zero on a workload built
  to engage the component.
- A quality or speed claim without a same-flag stock comparison on the target hardware, or from counters alone.
- The hot bank placed on the host buffer or the cold bank on the device, without that being the stated arm.
