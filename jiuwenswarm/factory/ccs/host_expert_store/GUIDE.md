# Host expert store

Build a budgeted host-RAM tier for whole mapped experts in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Stock leaves host-resident experts to the OS page cache with no budget
and no policy. On a DGX Spark the checkpoint exceeds unified memory, so the page cache, the weights, the KV cache
and the GPU all draw on one pool. The store chooses a set to advise. It observes selected experts at the placement-dependent
existing copy callback, keeps a resident set inside an admitted byte budget, advises the kernel to keep that set
(`WILLNEED`) and to drop mappings for evicted experts (`DONTNEED`), and never evicts a pinned expert. It does not copy weight
bytes and does not change which experts are selected.

## Gate-unset behavior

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
| Effective budget | Minimum of the requested budget and ledger-admitted host bytes; bound capacity using MemAvailable and remaining cgroup bytes, with headroom as described in METHOD | The budget comes from admission, not from the request. Zero admitted bytes means `inactive (no capacity)` and the stock path. |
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
4. On a miss, admit: preflight whole-expert fit, then evict unpinned victims by policy until the new expert fits the admitted budget, then advise `WILLNEED` over its ranges through the stock `llama_prefetch` or an additive overload in `llama-mmap`. On eviction advise `DONTNEED` for the victim's ranges. Oversize or pinned-full demand is not admitted and is counted as a miss.
5. Compute the budget at construction from the ledger, with the documented fallback. Re-check free bytes when the store admits, and stop admitting (log one `inactive (<reason>)` transition) if free bytes fall under the headroom.
6. Emit the first-use decision and the teardown stats line only when the gate is set. Count `advised_bytes` as bytes passed to `WILLNEED`, not bytes read from storage.

## Integration rules

- Check native-bank exclusion, effective mmap mode and ownership of every aligned range. On Linux, an inode alone admits CUDA_Host device mappings. Require a live readable shared regular-file mapping belonging to the shard, exclude locked or copied buffers, and protect shared boundary pages until their last pin or in-flight user retires. Use native madvise and check its result. Measure residency separately with mincore.

- Count each selected whole expert. Touch frequency and recency on hits. Preflight variable-size oversize and pinned-full misses before any eviction, marking active, or disabling for pressure. A refused demand leaves the store usable for subsequent small hits. Replay mixed sizes and all policies with a supplied pin profile; record an empty set when the contract supplies none.

- Use a shared reservation for the admitted page set. Account for the union of aligned ranges across owners, retain references for pins and live readers, roll back partial advice on failure. Issuing WILLNEED or DONTNEED records an advisory operation; prove residency or I/O effects separately.

- Synchronize before teardown. Retire existing ranges in place without constructing a missing store, growing a temporary vector, or allocating a mincore bitmap in a destructor or its callees. Inject failure during construction, demand, advice and shutdown. Log one initial decision, at most one later inactive transition on failure, and one final stats line per context with the gate present.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Runtime pitfalls

- `WILLNEED` is a hint. The kernel may ignore it, and `DONTNEED` on a shared file mapping drops clean pages only. Residency claims need `mincore` or `/proc` evidence, not the counters alone.
- On unified memory the page cache and the GPU's allocations share one pool. A budget taken from the request alone can starve the GPU; take it from admission.
- Do not mlock the whole mapping or call `mlock` beyond the admitted budget and `RLIMIT_MEMLOCK`.
- A page-aligned range can cover bytes of a neighboring expert. Count `advised_bytes` on the aligned range and retain shared-page ownership until every pin and reader retires.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `host_expert_store: active` line from the same run.
- Compare outputs within one configuration. Stock changes tokens between `-ngl 0` and `-ngl 99 -cmoe`.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
The replay of the policy against a routing trace on the candidate's own implementation, with the budget and pinned-set invariants, is part of completion. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
