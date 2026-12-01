# Retained prefix-state cache checker

## Job

Decide whether the actor built a correct retained prefix-state cache for this candidate and stage. Report CC findings to the actor. The node verifier owns the node verdict.

## Rules

1. Freeze the source pin and actual placement, workload and flags. Trace gate-unset first use, error and teardown through helpers. Compare stock and unset output byte for byte and require a silent component prefix. A cached conditional and trivial owner initialization are permissible. Allocations, traversal, locks, hash work, counter access and logging on the unset path fail. Use a pinned stock build if the comparator executable is absent.

2. Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

3. Stock restore clears byte vectors, moves the prompt and erases its entry. For reuse-aware eviction retain complete target/draft snapshots behind the gate; clone slot metadata, refresh recency and apply identity to lookup, containment and obsolete removal. Include adapters/scales, model and effective cache settings. Cover alloc and update byte/token evictions, pinned live slots and an oversize save.

4. Publish a save only after complete serialization. On allocation, clone, save or partial restore failure, discard incomplete state, clear the affected slot, and purge retained entries before stock lookup can bypass identity filtering. Keep the stock shrink-limit reaction. Inject failure after saving two distinct identities, then issue the other identity again.

5. Bound retained state, including draft, checkpoints and transient copies, before allocation. Never encode a refused grant as zero limit, which means unlimited to stock. Preserve explicit zero and decision-model defaults, make -1 finite, distinguish an absent setting via cache_ram_explicit. Enclose ledger construction and all new failure-prone work in the recovery boundary.

6. Count saves at publication, hits and reused tokens at final n_past after checkpoint fallback and the final-token logits adjustment. Exercise competition with a live slot, cancellation and draft restore. Compare actual resumed logits with fresh prefill. The retained-entry replay accepts observed resumed lengths; it does not execute serialization or stock FIFO's consuming restore.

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
- Stamp an entry after destructive restore, or share snapshots across adapters. Rule 3 checks two restores separated by eviction and a mismatched identity.
- Disable identity filtering while retained states remain. The failure_invalidation row checks both direct ledger failure and retained entries on a short restore. Rule 4 checks delegated invalidation and both slot and cache state.
- Allocate the ledger or clone metadata outside recovery, or admit -1 from total host RAM. The allocation_fallback and host_budget_source rows catch direct cases. Rule 5 tests cgroup pressure and denied allocation.
- Count tokens from a tentative match or count a failed serialization as a save. The save_publication row locates saves counted in allocation. Rule 6 reconciles counters with the final slot and completed state writes.

## Evidence requiring checker judgment

Follow delegated invalidation, serializer failures, draft state and checkpoint selection into the live slot. Exercise a failure between two identities and compare the next request with a fresh prefill. Include the lifetime of previously retained payloads when checking peak bytes.

## Pass and halt

Run the declared verify tool on the exact candidate. Pass the current stage only when every applicable rule has evidence, required tool rows pass, and each planted fault is detected by its assigned check. Cite file and line or a replay, build or run receipt for each rule. A syntax check covers only its translation unit. Require the configured linked target for compile claims and actual matched runs for parity and engagement.

Halt on a failed tool row or failed invariant and return the findings to the actor. Report a missing tool or unavailable required evidence with the stage and reason. An inconclusive scan needs independent evidence before sign-off.
