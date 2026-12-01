# Prefix state cache

Build admission and reuse-aware eviction for the server's prefix state cache in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. Stock keeps up to `--cache-ram` MiB (default 8192) of saved sequence state so
a repeated prefix resumes instead of re-prefilling. On a DGX Spark that cap is host memory drawn from the same pool as the
streamed weights, and eviction drops the oldest insertion, even when it is the entry every request hits. For a model larger
than memory, re-prefilling a long prompt means potentially repeating routed-expert reads, so a kept prefix is worth far more than on
a resident model. The component clamps the cap to admitted bytes, evicts the least recently reused entry, guards reuse by
a state identity, and counts saves, hits and reused tokens. Preserve the serialization format and gate the change to snapshot retention.

## Gate-unset behavior

When `LLAMA_PREFIX_STATE_CACHE` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `prefix_state_cache:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_PREFIX_STATE_CACHE");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`,
`initial_run_config`, target, grants and budget. From the contract use the fixed model and workload, the greedy stdout
baseline, the server flags (`--cache-ram`, `--cache-reuse`, `-np`, `-c`) and the shared capacity ledger with remaining
host bytes. Use a workload with repeated prefixes (a shared system prompt or a multi-turn chat). Preserve explicit
contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Requested cap | The `--cache-ram` value; when it is unset, `LLAMA_PREFIX_STATE_CACHE_MIB`, default 2048 | Bounds an opt-in experiment below the stock 8 GiB. |
| Effective cap | Minimum of the requested cap and ledger-admitted host bytes; bound capacity using MemAvailable and remaining cgroup bytes, with headroom as described in METHOD. `--cache-ram -1` (no limit) is replaced by the admitted cap | The cap comes from admission, not from the request. Zero admitted bytes disables optional retention. Stock may still use its configured cache; the grant bounds component-owned snapshots. |
| Replacement | Least recently reused entry first (insertion counts as a use); the entry being saved is never its own victim | A hit entry survives; replay is deterministic. |
| Keep floor | Stock rule kept: do not reuse an entry when `f_keep < 0.25` | Avoids trashing a long entry for a short match. |
| Identity | A hash of model path, adapter list with scales, KV cache types and context size, stored with each entry; reuse requires equality | A state saved under different settings must never resume. |
| Allocation failure | On `std::bad_alloc` keep the stock reaction (shrink the limit) and report `inactive (allocation failed)` once | Do not fight the stock fallback. |
| Draft state | Counted with the main state in every size | `server_prompt_cache_state::size()` already includes it. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `prefix_state_cache: active cap_mib=<n> policy=<name>` | Once, when the cache is constructed. `cap_mib` is the admitted cap. |
| `prefix_state_cache: inactive (<reason>)` | Gate set but the component is off: no capacity, cache disabled by `--cache-ram 0` or a decision model, allocation failure. |
| `prefix_state_cache: stats saves=<n> hits=<n> misses=<n> evictions=<n> tokens_reused=<n> peak_bytes=<n>` | Once at server shutdown. `hits` counts loads that resumed a prefix, `misses` loads that did not, `tokens_reused` the prefix tokens skipped. `peak_bytes` never exceeds the admitted cap. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace the cache construction, `alloc`, `load` and the slot-side `prompt_save` and `prompt_load`. If admission or reuse-aware eviction already exists in the owned tree, revise it in place.
2. Put the admission arithmetic, the identity hash and the counters in `tools/server/server-prefix-ledger.{h,cpp}`. State is one per cache. Keep `server_prompt_cache` additive: new fields next to `limit_size`.
3. At construction compute the effective cap from the ledger with the documented fallback and set `limit_size` to it. Replace `-1` (no limit) with the admitted cap. With the gate unset construct the stock cache exactly.
4. In `alloc`, behind the cached gate, replace `states.pop_front()` with removal of the least recently reused entry, and store the identity with each state. In `load`, skip entries whose identity differs and defer hit and token accounting until final slot reconciliation.
5. Update the last-use stamp on every hit and on insertion. Scope containment and obsolete-entry removal to the same identity.
6. Emit the first-use decision and the stats line only when the gate is set. Count `peak_bytes` as the largest total of cached state bytes the cache held.

## Integration rules

- Stock restore clears byte vectors, moves the prompt and erases its entry. For reuse-aware eviction retain complete target/draft snapshots behind the gate; clone slot metadata, refresh recency and apply identity to lookup, containment and obsolete removal. Include adapters/scales, model and effective cache settings. Cover alloc and update byte/token evictions, pinned live slots and an oversize save.

- Publish a save only after complete serialization. On allocation, clone, save or partial restore failure, discard incomplete state, clear the affected slot, and purge retained entries before stock lookup can bypass identity filtering. Keep the stock shrink-limit reaction. Inject failure after saving two distinct identities, then issue the other identity again.

- Bound retained state, including draft, checkpoints and transient copies, before allocation. Never encode a refused grant as zero limit, which means unlimited to stock. Preserve explicit zero and decision-model defaults, make -1 finite, distinguish an absent setting via cache_ram_explicit. Enclose ledger construction and all new failure-prone work in the recovery boundary.

- Count saves at publication, hits and reused tokens at final n_past after checkpoint fallback and the final-token logits adjustment. Exercise competition with a live slot, cancellation and draft restore. Compare actual resumed logits with fresh prefill. The retained-entry replay accepts observed resumed lengths; it does not execute serialization or stock FIFO's consuming restore.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Runtime pitfalls

- The cache needs `--cache-ram` not equal to 0 and a model that supports state save. A decision model leaves it off by default; report the inactive reason, do not force it on.
- SRV macros wrap the format string, so a marker through `SRV_INF` would not start with the prefix. Use `LOG_INF` for the three markers.
- Cached bytes are heap copies. They count against unified memory exactly like weights; a cap taken from the request alone can push the host into swap.
- A hit that restores a state which is then discarded by the slot (checkpoint mismatch) is not a saved prefill. Count `tokens_reused` only where the slot reports the resumed `n_past`.
- Compare with `--cache-reuse` and the slot's own prompt reuse matched; they overlap with the cache for the same prefix.
- Library INFO lines appear at `-lv 4`. Capture the server log at that verbosity and require the `prefix_state_cache: active` line.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Resume correctness (logits after a restored prefix equal fresh prefill) is established by the lab comparison, not by this verifier. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
