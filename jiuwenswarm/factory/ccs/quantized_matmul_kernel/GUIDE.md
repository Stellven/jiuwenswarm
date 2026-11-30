# Quantized matmul kernel

Build the vector-to-tile switch of the quantized matmul kernels in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. For a quantized weight, the CUDA backend multiplies with a matrix-vector
kernel (MMVQ) up to a batch width and with a tiled kernel (MMQ) above it; for a MoE layer the same choice is made per
expert group. Stock fixes the switch per type and architecture, tuned for other formats and GPUs: on Blackwell every
type uses MMVQ up to `MMVQ_MAX_BATCH_SIZE`, and IQ2_XXS has no entry. The component adds a gated override table keyed
by type and architecture, reads it from the two host decision functions, and counts which path ran, so a switch point
chosen by a sweep is applied and shown to have changed behavior. Device arithmetic is untouched.

## Zero footprint when off

When `LLAMA_QMM_SWITCH` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `quantized_matmul_kernel:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_QMM_SWITCH");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the supported formats, the GPU architecture (compute capability) and the permitted
error, the model and workload, and the greedy stdout baseline. The component allocates no device memory; it needs no
ledger entry. Preserve explicit contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Formats | Those named in the contract; the first version covers IQ2_XXS `MUL_MAT_ID` and dense `MUL_MAT` | The format of a DeepSeek V4.1 Flash pack. |
| Override table | Rows of `(type, compute capability, max_vector_batch)` read once at first use from `LLAMA_QMM_SWITCH_TABLE` (for example `iq2_xxs:121:4`); absent rows keep the stock value | The table is data from a sweep, not a constant guessed in code. |
| Ceiling | No override above `MMVQ_MAX_BATCH_SIZE`; a larger value is clamped and reported as `inactive (override above kernel ceiling)` | The MMVQ kernels are compiled for at most that width. |
| Agreement | `ggml_cuda_should_use_mmvq`, `get_mmvq_mmid_max_batch` and the fusion checks must return the same answer for the same input | A disagreement launches a kernel that the fusion planner did not expect. |
| Fallback | Where no quantized kernel applies the dequantize-then-cuBLAS path runs unchanged and is counted in `fallback_path` | Stock behavior preserved and made visible. |
| Counters | Process-wide atomics, incremented only after the cached gate is true | The unset path touches nothing. |
| Memory | None allocated; the table is a few dozen bytes of host data | Stated so a reviewer does not look for an admission that does not apply. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `quantized_matmul_kernel: active arch=<cc> formats=<list>` | Once, at first use. `arch` is the compute capability, `formats` the types with an override. |
| `quantized_matmul_kernel: inactive (<reason>)` | Gate set but no override applies: empty or invalid table, override above the ceiling, unsupported architecture. |
| `quantized_matmul_kernel: stats calls=<n> vector_path=<n> tile_path=<n> fallback_path=<n> switch_changed=<n>` | Once per CUDA backend at teardown. `switch_changed` counts decisions that differ from stock. `fallback_path` counts dequantize fallbacks. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace `ggml_cuda_mul_mat`, `ggml_cuda_mul_mat_id`, `ggml_cuda_should_use_mmvq`, `get_mmvq_mmid_max_batch` and `ggml_cuda_should_use_mmq`. If an override or a path counter already exists in the owned tree, revise it in place.
2. Put the table parser, the lookup and the counters in `ggml/src/ggml-cuda/qmm-switch.cuh`, host C++ only. Keep device code out of it so the file passes a plain `g++ -fsyntax-only`.
3. Run the sweep from `helpers/switch_sweep.py` on the real GPU for the stock path, record where the vector path stops winning for each format, and write the result as the override table. The value is measured, not assumed.
4. Wrap the two host decision functions: read the cached gate first, and only when it is true consult the table and update counters. With the gate unset both functions run their stock bodies with one cached boolean test.
5. Make `get_mmvq_mmid_max_batch`, `ggml_cuda_should_use_mmvq` and the fusion checks consult the same lookup so they cannot disagree. Clamp to the ceiling.
6. Count `calls`, the path taken and `switch_changed` per decision. Print `active` once at first use and the stats line from `ggml_backend_cuda_free`. Never log per call.

## Runtime pitfalls

- These host functions run for every matmul and every fusion check. A non-static `getenv`, a mutex or an unconditional counter read on the unset path is a failed gate even when output is identical.
- A threshold that wins at one batch width can lose at the next. Sweep batch widths on both sides of the switch and uneven expert groups, not one shape.
- Output equality is within the format's error budget, not always byte equality: a different kernel sums in a different order. Compare to the dequantize-then-FP64 reference with the NMSE limit, and compare greedy stdout with the gate unset for byte equality.
- Do not tune against a single model or a single prompt. A threshold tuned for decode can slow a batch-8 prefill chunk.
- Compile for the Spark architecture (`sm_121`) and keep the JIT or fatbin choices of the existing build.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `quantized_matmul_kernel: active` line from the same run.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Node contract

Use this snippet in a task's node contract. The verifier checks the `diff` output up to the named stage and an
independent reviewer judges it against the criteria, reading this capsule's method, validation and guide.

```json
{
 "node_id": "integrate_quantized_matmul_kernel",
 "kind": "integrate",
 "objective": "Add the quantized matmul kernel to the owned checkout by following its builder capsule, off by default.",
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
    "With its switch unset, the engine behaves exactly like stock: the two decision functions return stock answers after one cached boolean test, no counter is touched, no quantized_matmul_kernel line is printed and output is identical.",
    "With its switch set, it prints quantized_matmul_kernel active and a stats line with positive switch_changed on a workload whose batch widths cross the override, and the kernels match the dequantize reference within the format's NMSE limit at the sweep boundaries.",
    "The override table comes from a sweep, never exceeds the kernel ceiling, and the decision functions and fusion checks agree.",
    "Only the allowed files change, no device arithmetic or fallback file changes, and the diff applies to the pinned checkout."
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
   "backend.build_quantized_matmul_kernel",
   "factory.integration_skill",
   "factory.source_workbench"
  ],
  "capability": "backend.build_quantized_matmul_kernel.verify"
 },
 "verifiers": [
  {
   "output": "change",
   "verifier": "backend.build_quantized_matmul_kernel.verify",
   "stage": "native CC execution",
   "review": true
  }
 ],
 "hands_to": "combine"
}
```

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Kernel numeric parity at the sweep boundaries is established by the backend op test and the reference comparison, not by this verifier. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
