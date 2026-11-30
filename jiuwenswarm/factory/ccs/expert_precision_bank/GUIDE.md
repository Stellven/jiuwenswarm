# Expert precision bank builder

Build the engine side of per-expert precision in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. A pack cut by the tool `tool.expert_precision_pack` splits each banked MoE
layer's experts into a hot bank (higher-precision type) and a cold bank (the stock low-bit type) and carries a map from
expert id to (bank, slot). Stock llama.cpp has one stacked `ffn_{up,gate,down}_exps` tensor per layer with one type,
so it cannot load or run that pack. The component loads both banks and the map, remaps the router's expert ids per
layer, runs the matmul-by-id once per bank, and adds the two results, without touching a kernel, an encoder, the
router, the mixture weights or the sampler. It is gated off by default. With the gate unset, or with a stock pack, the
engine behaves and outputs exactly as stock.

The target is the DGX Spark (GB10, 128 GB of LPDDR5x shared by CPU and GPU, sm_121 Blackwell, one shared power
budget) running DeepSeek V4.1 Flash now and Muse Spark Open 816B-A42B next. [METHOD.md](METHOD.md) answers the design
questions with evidence from the source: where the banks live, which hot type, what the extra launches cost, and how
this meets the expert cache and placement capsules. Read it before writing code.

## Zero footprint when off

When `LLAMA_EXPERT_PRECISION_BANKS` is unset, use the stock path after one cached `getenv` check. Do zero component
work beyond that check: no allocation, no lock, no counter read or write, no extra log call, no extra graph node.
Emit zero lines with the `expert_precision_bank:` prefix, including at teardown. The `active`, `inactive (<reason>)`
and `stats` markers are emitted only when the gate is set. Keep the cached presence bit distinct from eligibility so a
set but invalid value can still report a reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_EXPERT_PRECISION_BANKS");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. The loader and
the graph builder are edited additively: a new file `src/llama-expert-banks.{h,cpp}` holds the registry of banks, the
map, the remap and the counters; the edits in `llama-model-loader.cpp`, `llama-model.cpp` and `llama-graph.cpp` are
hooks that call into it. Architecture files (`src/models/`, so `muse-spark.cpp` and the DeepSeek files), the MoE
cache sources, the CUDA kernels, `ggml/`, `include/`, `common/` and `tools/` stay read-only. The verifier reports
likely signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model, the pack (its `expert_precision.*` metadata and the receipt of the tool run),
the placement of the banks, and the load mode. Preserve explicit contract settings. A pack without
`expert_precision.version` is a stock pack.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Gate | `LLAMA_EXPERT_PRECISION_BANKS=1` | Off by default; any other value leaves the feature off. |
| Pack detection | The GGUF key `expert_precision.version` equal to 1 | A stock pack, or the gate unset, takes the stock loader and graph. |
| Bank naming | `blk.N.ffn_<up\|gate\|down>_exps_<hot\|cold>.<weight\|scale\|bias>` and `blk.N.expert_bank_map.weight` | The tool's format; an unbanked layer keeps the stock names. |
| Loader | For a banked layer the cold bank is created under the stock tensor name (the architecture file asks for that) with the expert-count check relaxed to `n_cold + zero_slots`; the hot bank is registered beside it | Keeps `src/models/` stock. |
| Map | Read once at load into host memory per layer: `n_expert` rows of `(bank, slot)`; build the two per-bank lookup tables from it (slot, or a member flag) as F32 for the graph | The router ids are produced on the device, so the remap is graph arithmetic. |
| Remap | Per bank: `ids_b = member ? slot : zero_slot`, where for `n_tokens == 1` every miss uses the first zero slot `n_b` and for `n_tokens > 1` the k-th selected slot of a token uses `n_b + k` | Never -1 on CUDA; MMQ finds one slot per expert per token. |
| Compute | Per bank run the whole chain (up and gate, the activation, down) with that bank's weights, scales and ids | The activation of a missed slot is exactly zero, so no mask is needed and each bank's down projection sees only its own values. |
| Combine | `ggml_add` of the two down results, placed where the MoE cache places its merge, before the down bias, the post-expert norm and the router-weight multiply | Same position the stock single-bank result has. |
| Placement | Hot bank on the device buffer, cold bank on the host buffer, through the stock `-ot` patterns on `_exps_hot` and `_exps_cold` | Resident hot experts; streamed cold experts (METHOD, question 1). |
| MoE cache | Given the cold bank tensors and the cold ids | The stock cache serves the cold bank unchanged. |
| Conflicts | `inactive (expert cache gate set)` when `LLAMA_EXPERT_CACHE` is set; `inactive (zero slots too few)` when the pack's `zero_slots` is below `n_expert_used + 1` and a ubatch has more than one token | The custom cache keys on stock expert ids; fewer zero slots cannot give distinct ids. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `expert_precision_bank: active banked_layers=<n> hot_experts=<n>` | Once, after the first banked pack is loaded with the gate set. |
| `expert_precision_bank: inactive (<reason>)` | Gate set but the bank path is off: stock pack, missing map, a bank type CUDA cannot run, conflict above, map not covering the experts. |
| `expert_precision_bank: stats layers=<n> banked_layers=<n> experts=<n> hot_experts=<n> cold_experts=<n> hot_nodes=<n> cold_nodes=<n>` | Once at teardown. `layers` counts MoE layers, `experts` the sum of `n_expert` over banked layers, `hot_nodes` and `cold_nodes` the bank `mul_mat_id` nodes of the most recent graph build. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace the expert tensor
   creation, the `build_moe_ffn` call path and the MoE cache hooks. If a bank implementation exists, revise it in place.
2. Put the registry, the pack reader, the map tables, the remap graph builder and the counters in
   `src/llama-expert-banks.{h,cpp}`. The remap and the combine are pure functions of the map and the router ids.
3. At load, behind the gate and the pack key, read the map and the bank tensors, check that the map covers every expert
   once, that the bank sizes equal the map plus the zero slots and that both bank types pass
   `ggml_backend_supports_op` for a `mul_mat_id` on the placed device; otherwise report `inactive (<reason>)` and
   refuse to load rather than run wrong experts.
4. In `build_moe_ffn`, when the layer is banked and the gate is on, build the router ids as stock, remap them for each
   bank, run the stock expert-building lambda once per bank with that bank's weights, scales and ids, and add the
   results. Every other layer and every gate-unset call returns the stock graph.
5. Hand the cold bank and the cold ids to the MoE cache lookup when it is active.
6. Print the active and stats lines when the gate is set. Never log per token or per layer in the hot path.

## Runtime pitfalls

- A stock engine cannot load a banked pack (it asks for `blk.N.ffn_up_exps.weight`). That is a stock load error, not a
  component fault; keep the stock pack for the gate-unset arm.
- Do not pass -1 to `GGML_OP_MUL_MAT_ID` on CUDA. Only the CPU backend skips it.
- Both banks must stay off the stream-synchronizing fallback of the CUDA `mul_mat_id`, or CUDA graphs are disabled
  for the whole graph. Check every hot type with `ggml_backend_supports_op` and confirm graphs stay on.
- The hot type changes the kernel: IQ4_XS and Q4_K are in the Spark-tuned few-row MMQ list, the FP4 types are not and
  use FP4 activations on Blackwell. Quality and speed differ by type; measure, do not assume.
- A hot bank that is not on the device is a slower stock-like path; a cold bank placed on the device defeats the
  streaming. Record the effective buffer type of every bank tensor in the run.
- The pack's quality is the pack's: banking is a re-arrangement of the stored experts. A quality claim needs the
  measurement in METHOD stage 6, never the counters.
- Library INFO lines appear at the default log level. Capture stderr from the same run and require the
  `expert_precision_bank: active` line.

[Samples](samples/) illustrate the gate, the INFO lines, the id remap and the two-bank matmul.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the remap and combine arithmetic.

## Node contract

Use this snippet in a task's node contract. The verifier checks the `diff` output up to the named stage and an
independent reviewer judges it against the criteria, reading this capsule's method, validation and guide.

```json
{
 "node_id": "integrate_expert_precision_bank",
 "kind": "integrate",
 "objective": "Add the expert precision bank to the owned checkout by following its builder capsule, off by default.",
 "requirement_ids": [
  "gate_unset_parity",
  "gate_set_activation"
 ],
 "predecessors": [
  "inspect_engine"
 ],
 "inputs": [
  {
   "name": "engine_map",
   "from": "inspect_engine.engine_map"
  }
 ],
 "outputs": [
  {
   "name": "change",
   "kind": "diff",
   "criteria": [
    "With its switch unset, the engine behaves exactly like stock: no map is read, no bank graph is built, no expert_precision_bank line is printed and stdout is byte-identical.",
    "With its switch set and a stock pack, the engine reports inactive (stock pack) and its stdout is byte-identical to stock.",
    "With its switch set and a banked pack, it prints expert_precision_bank active and a stats line with positive banked_layers, hot_experts and hot_nodes, hot_experts plus cold_experts equal to experts, and a split-only pack (hot type equal to cold type) gives the same greedy tokens and logits as the stock pack.",
    "Ids are remapped per layer to bank slots with zero slots for the other bank's experts, never -1, the two bank results are added before the bias, the post-expert norm and the router weights, and no kernel, encoder, router or sampler changes.",
    "Only the allowed files change, the architecture files are untouched, and the diff applies to the pinned checkout."
   ]
  }
 ],
 "evidence_obligations": [
  "captured_input_and_output",
  "mandatory_checks",
  "semantic_assessment"
 ],
 "node_limits": {
  "turns": 40,
  "build_attempts": 0
 },
 "authority_ceiling": {
  "effects": [
   "workspace.read",
   "workspace.write",
   "process.exec"
  ],
  "workspace": "write"
 },
 "work": {
  "helpful_ccs": [
   "weights.build_expert_precision_bank",
   "tool.expert_precision_pack",
   "factory.integration_skill",
   "factory.source_workbench"
  ],
  "capability": "weights.build_expert_precision_bank.verify"
 },
 "verifiers": [
  {
   "output": "change",
   "verifier": "weights.build_expert_precision_bank.verify",
   "stage": "native CC execution",
   "review": true
  }
 ],
 "hands_to": "combine"
}
```

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers static
checks. Builder completion also requires a configured compile of every touched translation unit, runtime marker
evidence including the gate-unset silence arm, output parity (stock pack with the gate unset and set, and a
split-only banked pack), and the id replay in METHOD stage 1. A speed or quality claim requires measurements on the
target hardware under the same frozen workload. If an obligation cannot be checked, report the evidence available and
leave builder completion open.
