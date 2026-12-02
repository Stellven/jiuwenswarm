# Checkpoint range directory checker

## Job

Decide whether the actor built a correct checkpoint range directory for this candidate and stage. Report CC findings to the actor. The node verifier owns the node verdict.

## Rules

1. Freeze the source pin and actual placement, workload and flags. Trace gate-unset first use, error and teardown through helpers. Compare stock and unset output byte for byte and require a silent component prefix. A cached conditional and trivial owner initialization are permissible. Allocations, traversal, locks, hash work, counter access and logging on the unset path fail. Use a pinned stock build if the comparator executable is absent.

2. Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

3. Build the directory after shard metadata is complete. Pin each shard's identity and alignment, borrow names only within loader lifetime, check offsets and extents without overflowing, and publish the immutable index atomically. Read metadata only. Compare every tensor and expert extent with an independent directory reader, including the last down-projection block and a delayed lookup across retirement.

4. Distinguish the producer of each rejection. The stock GGUF parser enforces sequential padded offsets, known types and unique names. The loader rejects truncation before the index hook. Exercise aliases, unknown sizes, overlap and misalignment separately with in-memory metadata where appropriate. Stock failures need no component marker. Logical duplication in the loader differs from aliased GGUF offsets.

5. Obtain a real shared metadata reservation before constructing the index or growing any container. Include owner, shard alignment storage, actual vector capacities and transient growth below 1 MiB. Return the debit on all exits. With no ledger on stock, report inactive and retain stock loading. Inject a refused grant and a targeted allocation failure with fitting disabled in every arm.

6. For expert slices verify contiguous 3D layout, positive count, exact divisibility and agreement with nb[2]. Reject invalid IDs. done_getting_tensors precedes mapping and load_all_data. Its stats describe directory construction. Check successful model loading separately.

On the 128 GB unified-memory Spark, bound host admission by the smaller of Linux
`MemAvailable` and remaining cgroup bytes. Resolve the process's actual cgroup and every
finite ancestor limit, subtract current usage at that level, and floor at zero. Treat
`max` as unlimited only at that level. Preserve headroom (4 GiB on this pin) and account
for outstanding weights, KV and compute reservations once. Missing or invalid required
measurements disable the optional path with a reason. The backend free-memory query on
this pin returns total RAM. A snapshot can bound a request; only a shared debit held for
the allocation lifetime reserves capacity.

## Planted faults

- Remove an activation or stats marker or log on the unset branch. Use the activation_markers, stats_fields and gate_unset_silence rows, then resolve indirect guards with rule 1.
- Add an unhandled allocation at a stock entry point. Use the allocation_fallback row and failure injection under rule 2. Follow calls into helpers and verify rollback and real continuation. A return statement in a handler alone cannot prove recovery.
- Size a grant from backend free bytes or ignore a tighter ancestor cgroup. The host_budget_source row flags direct backend-budget arithmetic. The host_budget_limits row checks direct host probes for a cgroup bound. The admission_order row flags an immediate size comparison after allocation. Trace the effective mount, usage, headroom and account across helper calls. Apply rule 2 with constrained-host evidence for indirect calculations and shared ownership.
- Replace a shard with a same-size file, use a retired name or shorten the last projection. Replay lookups against the pinned shard identities under rule 3.
- Attribute a parser rejection to new index code. Rule 4 requires the failing layer and the same corrupt file on stock.
- Charge vector capacity after reserve. The index_reservation row catches that ordering and direct gate-only construction with a literal cap. Rule 5 requires an observable shared debit and credit across two loaders.
- Accept an out-of-range expert, fault tensor pages during indexing or count a failed load as successful. Rule 6 uses stride replay, I/O tracing and the load result.

## Evidence requiring checker judgment

The ordering row can identify a late capacity check. Confirm the reservation belongs to the host account and survives across concurrent loaders using a refused grant, allocation tracing and a balanced release. Attribute format errors to the layer that actually ran.

## Pass and halt

Run the declared verify tool on the exact candidate. Pass the current stage only when every applicable rule has evidence, required tool rows pass, and each planted fault is detected by its assigned check. Cite file and line or a replay, build or run receipt for each rule. A syntax check covers only its translation unit. Require the configured linked target for compile claims and actual matched runs for parity and engagement.

Halt on a failed tool row or failed invariant and return the findings to the actor. Report a missing tool or unavailable required evidence with the stage and reason. An inconclusive scan needs independent evidence before sign-off.
