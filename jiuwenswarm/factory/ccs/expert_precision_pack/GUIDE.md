# Expert precision pack tool

Cut a per-expert precision pack from a stock GGUF: from a routing profile, an extra-byte budget and a hot type, split
each MoE layer's expert tensors into a hot bank (the selected experts at a higher-precision type) and a cold bank
(the rest, the stock bytes), and add a per-layer expert to (bank, slot) map. Stock GGUF stores all experts of a layer
in one stacked `ffn_{up,gate,down}_exps` tensor with one type, so the layer is the finest unit the format allows;
the hotness-aware weight pack compiler works at that grain. This tool goes below it. It runs no model and writes no
engine code: it reads GGUF headers and streams bytes, and it returns a receipt and the pack. The builder
`weights.build_expert_precision_bank` writes the engine code that runs the pack.

## Inputs

- `source`: the stock GGUF (any shard of a split pack). The cold bank and every non-expert tensor are byte copies of it.
- `profile`: routing counts per layer and expert. Use a profile from the workload the pack will serve and say which.
- `budget_extra_bytes`: bytes the expert tensors may grow by. For a target the free memory minus the other
  consumers (KV cache, compute buffers, the stock bytes) gives the figure. The map and the zero slots count against it.
- `hot_type`: `iq4_xs` by default. See METHOD for the Blackwell-specific alternatives (`nvfp4`, `mxfp4`) and what is
  and is not measured about them.
- `hot_donor` or `hot_source` with `llama_quantize`: where the hot bytes come from. Never the stock IQ2_XXS tensors.
- Optional: `zero_slots` (default `expert_used_count + 1`), `min_hot_per_layer`, `max_hot_per_layer`,
  `layer_weights` (a measured sensitivity per layer), `max_shard_bytes`, `enabled`.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Granularity | One expert (all three projections together, so one expert has one precision) | Three projections of an expert are used together; one bank per projection tensor with the same map keeps one remap per layer. |
| Score | Routing count times the layer weight, ties by layer and expert id | Deterministic and explainable; a policy, not a sensitivity measure. |
| Hot type | `iq4_xs` | 4.25 bits, no importance matrix, in the Spark-tuned few-row MMQ list; see METHOD. |
| Cold bank | Stock type and bytes | A byte copy cannot lose quality and keeps the stock encoders out of the picture. |
| Slot order | Ascending expert id inside each bank | The map is a function of the hot set; neighbouring experts stay neighbours on disk. |
| Zero slots | `expert_used_count + 1` per bank | The rule the MoE cache uses at the pin. |
| Unbanked layers | Stock names and bytes | A layer with too few hot experts does not pay for a map and zero slots. |
| Fallback | Stock files, byte for byte | Disabled, zero budget or no funded expert. |

## Build or revise

1. Read the headers (`helpers/gguf_header.py`) and write down the architecture, layer and expert counts, expert tensor
   shapes and types. Do not assume them, and do not load the model.
2. Run `plan` with the profile and the budget. Read the hot count per layer, `extra_bytes` and the layers skipped.
3. Obtain the hot source (donor or high-precision GGUF with the stock `llama-quantize`). Check that the donor's expert
   tensors have the hot type and the stock shapes.
4. Run `pack` into a scratch `out_dir`. Require `done: true`.
5. Run `verify` separately with the donor and the budget, and keep the receipt with the pack.
6. Hand the pack to the engine only through the builder capsule's gate; a stock engine cannot load it.

## Runtime pitfalls

- Re-encoding the stock IQ2_XXS weights at a higher type gives bytes and no information. The tool refuses to do it.
- A profile is hot for the profiled workload only, and frequency need not predict sensitivity; a plan supports a size
  claim, not a quality claim.
- The cold bank is the part that is streamed from storage. Banking changes which bytes are read per token; measure
  page faults and storage reads, not only tokens per second.
- Zero slots cost real bytes: at Muse slab sizes they dominate unless `min_hot_per_layer` keeps thin layers stock.
- The split output follows gguf-py's splitter. Keep the source and the pack shard counts independent.
- Numpy and gguf-py are needed for `pack`; `plan` and `verify` need only the standard library.

[Helpers](helpers/README.md) cover the header reader, planner, writer and verifier.

## Node contract

Use this snippet in a task's node contract. The tool's `pack` capability returns the checked receipt and the pack;
an independent reviewer judges the receipt against the criteria, reading this capsule's method and guide.

```json
{
 "node_id": "cut_expert_precision_pack",
 "kind": "build",
 "objective": "Cut a per-expert precision pack from the stock GGUF with the expert precision pack tool, inside the byte budget.",
 "requirement_ids": [
  "pack_verified",
  "stock_fallback"
 ],
 "predecessors": [
  "profile_routing"
 ],
 "inputs": [
  {
   "name": "routing_profile",
   "from": "profile_routing.profile"
  }
 ],
 "outputs": [
  {
   "name": "pack",
   "kind": "artifact",
   "criteria": [
    "The receipt has done true with every check passing: the map covers every expert exactly once, bank sizes match the map, cold slabs equal the stock slabs and hot slabs come from a donor or a stock llama-quantize run, never from the stock low-bit weights.",
    "The written extra bytes are at most the budget, measured from the pack, and every non-expert tensor is byte-identical to the stock pack.",
    "Disabled, or with a budget that funds no hot expert, the output equals the stock files byte for byte and carries no expert_precision key.",
    "No quality or speed claim is made from the receipt or the file size."
   ]
  }
 ],
 "evidence_obligations": [
  "captured_input_and_output",
  "mandatory_checks",
  "semantic_assessment"
 ],
 "node_limits": {
  "turns": 20,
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
   "tool.expert_precision_pack",
   "analysis.expert_routing_profile"
  ],
  "capability": "tool.expert_precision_pack.pack"
 },
 "verifiers": [
  {
   "output": "pack",
   "verifier": "tool.expert_precision_pack.verify",
   "stage": "native CC execution",
   "review": true
  }
 ],
 "hands_to": "combine"
}
```

## Done

Keep the receipt, the plan, the profile identity and the hot source identity with the pack. Completion of the pair
also requires the builder capsule's runtime acceptance with this pack, and quality and speed claims need the paired
measurement in METHOD stage 4. If an obligation cannot be checked, report the evidence available and leave completion
open.
