# Host expert store

Build a budgeted host-RAM tier for whole mapped experts in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Stock leaves host-resident experts to the OS page cache with no budget
and no policy. On a DGX Spark the checkpoint exceeds unified memory, so the page cache, the weights, the KV cache
and the GPU all draw on one pool. The store decides which experts stay warm: it records each selected expert at the
existing copy callback, keeps a resident set inside an admitted byte budget, advises the kernel to keep that set
(`WILLNEED`) and to release evicted experts (`DONTNEED`), and never evicts a pinned expert. It does not copy weight
bytes and does not change which experts are selected.

## Zero footprint when off

When `LLAMA_HOST_EXPERT_STORE` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `host_expert_store:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_HOST_EXPERT_STORE");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`,
`initial_run_config`, target, grants and budget. From the contract use the fixed model and workload, greedy stdout
baseline, load mode and the shared capacity ledger with the remaining bytes in the host pool after weights, KV,
compute buffers and headroom. Use the routing profile, if the contract supplies one, to choose the pinned set.
Preserve explicit contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Requested budget when `LLAMA_HOST_EXPERT_STORE_MIB` is unset | 1024 MiB | Bounds an opt-in experiment without claiming a large part of the shared pool. |
| Effective budget | Minimum of the requested budget and ledger-admitted host bytes; if the ledger is absent, `ggml_backend_dev_memory` free bytes minus a 4 GiB headroom, floored at zero | The budget comes from admission, not from the request. Zero admitted bytes means `inactive (no capacity)` and the stock path. |
| Cap parsing | Whole decimal MiB; zero disables; invalid or overflowing values take the stock path | Makes the accounting unambiguous. |
| Resident unit | One whole expert: all tensors of one `(layer, expert)` that the stock copy reads, as page-aligned ranges of the mapping | Whole-expert residency matches how the copy path consumes bytes. |
| Policy | `lfulru`: evict the lowest-frequency unpinned expert, oldest first among ties. `lru` and `lfu` selectable by `LLAMA_HOST_EXPERT_STORE_POLICY` | Frequency protects hot experts from scan pollution; recency breaks ties deterministically. |
| Pinned set | Empty by default. A contract profile may name experts to pin; pinned experts are never victims and count against the budget | A pinned set larger than the budget is rejected with `inactive (pinned set exceeds budget)`. |
| Native bank precedence | If `cparams.moe_cache_size > 0` the store logs `inactive (native moe cache configured)` and does nothing | Two cache layers over one selection would double count and break attribution. |
| Eligibility | Only ranges inside a live file mapping with effective `load_mode = mmap`; otherwise `inactive (not mapped)` | A copied or `-lm none` tensor has nothing to advise. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `host_expert_store: active budget_mib=<n> policy=<name>` | Once, at first eligible `sched_copy_experts`. `budget_mib` is the admitted, not the requested, budget. |
| `host_expert_store: inactive (<reason>)` | Gate set but the store is off: native bank configured, not mapped, no capacity, pinned set too large, advise failure. |
| `host_expert_store: stats hits=<n> misses=<n> evictions=<n> advised_bytes=<n> peak_bytes=<n>` | Once at context teardown. `hits` and `misses` classify each selected expert against the resident set. `peak_bytes` never exceeds the admitted budget. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace `sched_copy_experts` to the selected expert IDs and to the mapped tensor ranges, and `llama_prefetch` to the advise path. If a host tier, pin list or advise wrapper already exists in the owned tree, revise it in place.
2. Put the resident set, policy and counters in `src/llama-host-expert-store.{h,cpp}`. State is one per context. Keys are `(layer, expert)`; values are access counts and the list of page-aligned ranges.
3. Hook `sched_copy_experts` with a single call that records the selected experts. Do this only after a static gate and eligibility check. The stock copy and its fallbacks run unchanged either way.
4. On a miss, admit: evict unpinned victims by policy until the new expert fits the admitted budget, then advise `WILLNEED` over its ranges through the stock `llama_prefetch` or an additive overload in `llama-mmap`. On eviction advise `DONTNEED` for the victim's ranges. Oversize or pinned-full demand is not admitted and is counted as a miss.
5. Compute the budget at construction from the ledger, with the documented fallback. Re-check free bytes when the store admits, and stop admitting (log one `inactive (<reason>)` transition) if free bytes fall under the headroom.
6. Emit the first-use decision and the teardown stats line only when the gate is set. Count `advised_bytes` as bytes passed to `WILLNEED`, not bytes read from storage.

## Runtime pitfalls

- `WILLNEED` is a hint. The kernel may ignore it, and `DONTNEED` on a shared file mapping drops clean pages only. Residency claims need `mincore` or `/proc` evidence, not the counters alone.
- On unified memory the page cache and the GPU's allocations share one pool. A budget taken from the request alone can starve the GPU; take it from admission.
- Do not mlock the whole mapping or call `mlock` beyond the admitted budget and `RLIMIT_MEMLOCK`.
- A page-aligned range can cover bytes of a neighboring expert. Count `advised_bytes` on the aligned range and keep neighbors' residency independent.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `host_expert_store: active` line from the same run.
- Compare outputs within one configuration. Stock changes tokens between `-ngl 0` and `-ngl 99 -cmoe`.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Node contract

Use this snippet in a task's node contract. The verifier checks the `diff` output up to the named stage and an
independent reviewer judges it against the criteria, reading this capsule's method, validation and guide.

```json
{
 "node_id": "integrate_host_expert_store",
 "kind": "integrate",
 "objective": "Add the host expert store to the owned checkout by following its builder capsule, off by default.",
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
    "With its switch unset, the engine behaves exactly like stock: no resident-set bookkeeping, no advise call, no host_expert_store line and identical output.",
    "With its switch set, it prints host_expert_store active (or an explained inactive) and a stats line with positive hits and advised bytes on a repeat-demand workload.",
    "peak_bytes never exceeds the admitted budget, the budget comes from ledger admission with a fallback, and a pinned expert is never evicted.",
    "Only the allowed files change, the router and the native moe cache are untouched, and the diff applies to the pinned checkout."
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
   "engine.build_host_expert_store",
   "factory.integration_skill",
   "factory.source_workbench"
  ],
  "capability": "engine.build_host_expert_store.verify"
 },
 "verifiers": [
  {
   "output": "change",
   "verifier": "engine.build_host_expert_store.verify",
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
The replay of the policy against a routing trace on the candidate's own implementation, with the budget and pinned-set invariants, is part of completion. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
