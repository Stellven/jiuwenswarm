# Checkpoint reader

Build a validated, read-only index of the checkpoint's tensor byte ranges in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. The stock parser validates directory layout and the loader checks file bounds. The index provides a reusable range and expert-slice API for downstream consumers. The index reads headers and the tensor directory only. It never reads or faults tensor bytes.

## Gate-unset behavior

When `LLAMA_CHECKPOINT_INDEX` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `checkpoint_reader:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_CHECKPOINT_INDEX");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target and
grants. From the contract use the checkpoint identity (shard list and sizes), the supported storage formats and the
load mode. Preserve explicit contract settings. A checkpoint larger than unified memory is the design case: nothing
in this component may read tensor data.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Index scope | Every tensor of every shard, built once after the directory is complete | A partial index would let a consumer read an unvalidated range. |
| Hard problems | Offset not aligned to the GGUF alignment, range outside its file, partial overlap of two different tensors, duplicate tensor name | Each makes a later read return wrong bytes. Throw `std::runtime_error` in the stock style and log `inactive (invalid range: <tensor>)` first. |
| Soft problems | Zero-length or identical ranges in an already validated logical directory; unsupported sizes in synthetic metadata | The stock parser rejects on-disk aliases and unknown types earlier. Count only logical soft findings reached by the index in `rejected`. |
| Expert slices | For a 3D tensor whose name contains `_exps.`, slice stride is `ggml_nbytes / ne[2]`; slice `e` starts at `offset + e * stride` | Matches the stock selected-expert copy arithmetic, so consumers share one source of truth. |
| Reads | Metadata only; no tensor byte is read, hashed or touched | Touching bytes would fault an out-of-core checkpoint into memory and defeat lazy and mapped loading. |
| Memory | One fixed-size entry per tensor in a vector reserved once; reserve the total metadata footprint below 1 MiB before allocating | If the reservation fails, log `inactive (index allocation failed)` and keep the stock loader. |
| Fallback | Any exception from the index code before the first consumer read keeps the stock loader and logs `inactive (<reason>)` | A diagnostic component must never turn a loadable model into a failure except for a hard range problem. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `checkpoint_reader: active tensors=<n> shards=<n>` | Once, after the index is built. Counts are the indexed tensors and the shards they came from. |
| `checkpoint_reader: inactive (<reason>)` | Gate set but the index was skipped, or a hard range problem was found. The reason names the tensor or the failure. |
| `checkpoint_reader: stats tensors=<n> shards=<n> bytes_indexed=<n> expert_tensors=<n> rejected=<n>` | Once when the directory is complete. `rejected` counts soft problems. `bytes_indexed` is the sum of indexed range sizes. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to find where the loader finishes reading every shard directory (`n_tensors = weights_map.size();`) and where it creates tensors. If an index or range directory already exists in the owned tree, revise it in place.
2. Put the entry type, builder and validation in `src/llama-checkpoint-index.{h,cpp}`. An entry holds the tensor name, shard index, absolute file offset, byte length and, for 3D `_exps` tensors, expert count and stride. Build it from `weights_map` and the shards' `llama_file` sizes. Do not call into `llama_mmap`.
3. Hook the build after the directory is complete and the stats line after `done_getting_tensors`. Use the hooks available on this lineage behind the cached gate. With the gate unset, the call returns before doing anything.
4. Validate every entry: alignment against the GGUF alignment, range inside its file, no partial overlap among different tensors, no duplicate names, the stock split registration rules, including external PLE replacements and extra shards. Classify each finding hard or soft as in Defaults. Alias ranges produced by duplicated tensors are soft.
5. Expose the index read-only (a const accessor on the loader or a free function taking the loader) and add `range_of(name)` and `expert_range(name, expert)`. Consumers must receive the same byte range the stock arithmetic yields; assert that in a replay.
6. Emit the three markers from the loader only when the gate is set. Never log per tensor.

## Integration rules

- Build the directory after shard metadata is complete. Pin each shard's identity and alignment, borrow names only within loader lifetime, check offsets and extents without overflowing, and publish the immutable index atomically. Read metadata only. Compare every tensor and expert extent with an independent directory reader, including the last down-projection block and a delayed lookup across retirement.

- Distinguish the producer of each rejection. The stock GGUF parser enforces sequential padded offsets, known types and unique names. The loader rejects truncation before the index hook. Exercise aliases, unknown sizes, overlap and misalignment separately with in-memory metadata where appropriate. Stock failures need no component marker. Logical duplication in the loader differs from aliased GGUF offsets.

- Obtain a real shared metadata reservation before constructing the index or growing any container. Include owner, shard alignment storage, actual vector capacities and transient growth below 1 MiB. Return the debit on all exits. With no ledger on stock, report inactive and retain stock loading. Inject a refused grant and a targeted allocation failure with fitting disabled in every arm.

- For expert slices verify contiguous 3D layout, positive count, exact divisibility and agreement with nb[2]. Reject invalid IDs. done_getting_tensors precedes mapping and load_all_data. Its stats describe directory construction. Check successful model loading separately.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Runtime pitfalls

- Do not read tensor bytes to validate. Use `--check-tensors` (stock) for content checks; the index validates structure only.
- Tied embeddings and duplicated output tensors legitimately share one range. Only a partial overlap is a defect.
- A split checkpoint declares its shard count in metadata. Preserve stock backbone numbering and external shard registration, including PLE replacements.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity from the same run that produced stdout.
- Keep the loader signature unchanged. A new constructor parameter breaks every architecture and every tool that builds a loader.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Index equality with the stock arithmetic is established by the replay on a real directory, not by this verifier. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
