# Lossless cpu weight repack checker

## Job

Decide whether the actor built a correct lossless CPU weight repack for this candidate and stage. Report CC findings to the actor. The node verifier owns the node verdict.

## Rules

1. Freeze the source pin and actual placement, workload and flags. Trace gate-unset first use, error and teardown through helpers. Compare stock and unset output byte for byte and require a silent component prefix. A cached conditional and trivial owner initialization are permissible. Allocations, traversal, locks, hash work, counter access and logging on the unset path fail. Use a pinned stock build if the comparator executable is absent.

2. Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

3. Freeze tensor placement and register the new unit in the configured target. CUDA_Host can outrank ordinary host RAM. Use matched --no-host where needed and check the actual buffer type. Recognize the shared zero-size support probe without relaxing live host and stride checks. Keep supports_op pure. Build with repack on and off, and execute the packed CPU lane.

4. Acquire the shared grant before selecting and allocating the repack backing buffer. Include the whole allocation and padding and preserve plain mmap placement for rejected weights. Returning null from a late allocator can abort the load. If stock exposes no pre-placement grant, report the missing integration and use plain selection. Release lifetime charges after the final user.

5. For ordinary 3D MUL_MAT derive the weight matrix from the broadcast batch indices and byte strides. For MUL_MAT_ID use the selected expert and preserve skipped IDs. Compare distinct nonzero matrices and multiple batch ratios with the stock dot, including ragged groups and multiple workers. Toy round trips establish only byte layout.

6. On upload self-check failure restore the original bytes and plain traits as one transaction, release the debit and report the reason. Exercise an injected mismatch and failed tracking allocation. Check that fallback executes the plain operator before any packed interpretation.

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
- Omit the CPU source list entry, or mistake CUDA_Host placement for engagement. The source_registration row checks the list and rule 3 checks linkage and dispatch.
- A zero cap still allocates CPU_REPACK. The buffer_admission row detects late per-tensor charges. Rule 4 traces placement, debit and allocation under a refused grant.
- Reuse matrix zero for every ordinary batch. The batched_matrix row catches the expert-only assignment idiom. Rule 5 requires distinct matrices and a broadcast oracle.
- Abort on a sampled byte mismatch or fail a tracking-map insertion. The selfcheck_recovery and allocation_fallback rows locate these paths. Rule 6 requires usable plain output.

## Evidence requiring checker judgment

Trace the grant through buffer selection, allocation and final release. Logical converted-byte counters cannot establish that a rejected tensor kept its mmap backing. Check the probe-versus-live distinction, multiple broadcast ratios, and output after a deliberately failed packing self-check.

## Pass and halt

Run the declared verify tool on the exact candidate. Pass the current stage only when every applicable rule has evidence, required tool rows pass, and each planted fault is detected by its assigned check. Cite file and line or a replay, build or run receipt for each rule. A syntax check covers only its translation unit. Require the configured linked target for compile claims and actual matched runs for parity and engagement.

Halt on a failed tool row or failed invariant and return the findings to the actor. Report a missing tool or unavailable required evidence with the stage and reason. An inconclusive scan needs independent evidence before sign-off.
