# Mapped whole-expert advice policy checker

## Job

Decide whether the actor built a correct mapped whole-expert advice policy for this candidate and stage. Report CC findings to the actor. The node verifier owns the node verdict.

## Rules

1. Freeze the source pin and actual placement, workload and flags. Trace gate-unset first use, error and teardown through helpers. Compare stock and unset output byte for byte and require a silent component prefix. A cached conditional and trivial owner initialization are permissible. Allocations, traversal, locks, hash work, counter access and logging on the unset path fail. Use a pinned stock build if the comparator executable is absent.

2. Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

3. Check native-bank exclusion, effective mmap mode and ownership of every aligned range. On Linux, an inode alone admits CUDA_Host device mappings. Require a live readable shared regular-file mapping belonging to the shard, exclude locked or copied buffers, and protect shared boundary pages until their last pin or in-flight user retires. Use native madvise and check its result. Measure residency separately with mincore.

4. Count each selected whole expert. Touch frequency and recency on hits. Preflight variable-size oversize and pinned-full misses before any eviction, marking active, or disabling for pressure. A refused demand leaves the store usable for subsequent small hits. Replay mixed sizes and all policies with a supplied pin profile; record an empty set when the contract supplies none.

5. Use a shared reservation for the admitted page set. Account for the union of aligned ranges across owners, retain references for pins and live readers, roll back partial advice on failure. Issuing WILLNEED or DONTNEED records an advisory operation; prove residency or I/O effects separately.

6. Synchronize before teardown. Retire existing ranges in place without constructing a missing store, growing a temporary vector, or allocating a mincore bitmap in a destructor or its callees. Inject failure during construction, demand, advice and shutdown. Log one initial decision, at most one later inactive transition on failure, and one final stats line per context with the gate present.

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
- Treat a device mapping as a shard or use POSIX_MADV_DONTNEED on Linux. Rule 3 checks none-mode, a locked mapping and actual syscall results.
- An oversize expert disables the store under pressure. The oversize_miss row detects the terminal branch. Rule 4 replays a small hit immediately afterward.
- Release a boundary page still pinned by a neighbor, or claim a physical hit from membership. Rule 5 checks overlapping ranges and residency evidence.
- Construct an unused store at shutdown or concatenate all ranges in a destructor. The teardown_allocation row locates both. Rule 6 follows destructor callees and checks the log sequence.

## Evidence requiring checker judgment

Trace advice ownership through partial failures, pinning and synchronized retirement. Check indirect destructor allocations, shared boundary pages and concrete mapping identity. Trace a second valid demand after oversize and pinned-full misses.

## Pass and halt

Run the declared verify tool on the exact candidate. Pass the current stage only when every applicable rule has evidence, required tool rows pass, and each planted fault is detected by its assigned check. Cite file and line or a replay, build or run receipt for each rule. A syntax check covers only its translation unit. Require the configured linked target for compile claims and actual matched runs for parity and engagement.

Halt on a failed tool row or failed invariant and return the findings to the actor. Report a missing tool or unavailable required evidence with the stage and reason. An inconclusive scan needs independent evidence before sign-off.
