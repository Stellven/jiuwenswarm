# Quantized matmul dispatch switch checker

## Job

Decide whether the actor built a correct quantized matmul dispatch switch for this candidate and stage. Report CC findings to the actor. The node verifier owns the node verdict.

## Rules

Apply the pinned activation policy reported by the native verifier. Rule 1 and the planted unset-logging fault describe `default_off`. For `default_on`, require the cached gate and trace the explicit `LLAMA_QMM_SWITCH=0` path for silence and stock dispatch. With the gate unset, verify the selected integration's eligibility and unchanged fallbacks against the node contract. Apply each rule at the admitted stage. Source-only custody requires source evidence and leaves binary execution, parity and timing to Lab.

1. Freeze the source pin and actual placement, workload and flags. Trace gate-unset first use, error and teardown through helpers. Compare stock and unset output byte for byte and require a silent component prefix. A cached conditional and trivial owner initialization are permissible. Allocations, traversal, locks, hash work, counter access and logging on the unset path fail. Use a pinned stock build if the comparator executable is absent.

2. Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

3. Generate distinct expert IDs within each token; use one selected ID for single-expert cases. Keep repeated IDs across tokens, uneven groups and unused experts. Execute the generated shapes with real backend operators when authorized. Compare uniquely tagged expert matrices and independently dequantized FP64 references, including fused launches, fallback, graph sync and the compiled ceiling.

4. Treat the sweep helper as a case generator and numerical comparator. Use paired device timing to choose each threshold. Preserve stock eligibility and few-row priority; normalize external 121 to the pinned internal 1210. Reject an invalid table atomically with a reason. An illustrative threshold, a Q8_0 completion smoke or a CPU syntax receipt cannot establish IQ2_XXS MoE server acceptance or tuning.

5. Count one final host submission per eligible operation. Keep speculative dispatch predicates pure. Require vector_path + tile_path + fallback_path == calls and switch_changed <= calls. Use an engaged control and a separate unchanged control with positive calls and zero changed decisions. Compare greedy text exactly and numeric tensors using the declared NMSE.

6. Give counters and reporting the same lifetime. For the process aggregate, emit one final stats row after all participating backends retire. An unused probe teardown cannot report early or consume activation. Exercise two backends plus a probe and distinguish host submissions from graph replays.

## Kernel and offload experiments

Use the pinned source map and require paired IQ2_XS and MXFP4 coverage for the
formats admitted by the task. For CUDA, check alignment, staging capacity,
tail fallback, unchanged dot semantics and dispatch/capture agreement. For
`target: arm64_cpu`, verify the gate is decided once at backend initialization
and that feature detection reaches stock or NEON when SVE is unavailable.
Trace IQ2_XS with Q8_K and MXFP4 with Q8_0 at the actual CPU offload placement.
Time the same placement on stock and candidate. The sweep comparator requires
nonempty exact case coverage and finite, same-length tensors. For kernel-only
changes, require positive candidate-path engagement and use a stock-output
fallback case. Switch-change counters apply to switch experiments.

## Planted faults

- Remove an activation or stats marker or log on the unset branch. Use the activation_markers, stats_fields and gate_unset_silence rows, then resolve indirect guards with rule 1.
- Add an unhandled allocation at a stock entry point. Use the allocation_fallback row and failure injection under rule 2. Follow calls into helpers and verify rollback and real continuation. A return statement in a handler alone cannot prove recovery.
- Plant duplicate IDs within a token or dispatch IQ2_XXS to the wrong specialization. Rule 3 checks assignment cardinality and numerical results at boundaries.
- Publish the illustrative threshold as measured, or partially accept a bad table. Rule 4 checks timing receipts and malformed/oversized tables.
- Double-count a tile, omit a fallback or use zero calls as a no-change control. Rule 5 uses check_stats.py in engaged and unchanged modes.
- Print a process singleton total from every backend destructor. The counter_lifetime row flags that pattern. Rule 6 checks multi-backend ordering and graph replay semantics.

## Evidence requiring checker judgment

The November candidate passed independent node review. Its teardown pattern and the capsule sweep and stats issues are separate findings. Check numerical parity, valid IDs, actual submissions, graph replay and the timed crossover in the target harness. Inspect ordering with multiple backend owners.

## Pass and halt

Run the declared verify tool on the exact candidate. Pass the current stage only when every applicable rule has evidence, required tool rows pass, and each planted fault is detected by its assigned check. Cite file and line or a replay, build or run receipt for each rule. A syntax check covers only its translation unit. Require the configured linked target for compile claims and actual matched runs for parity and engagement.

Halt on a failed tool row or failed invariant and return the findings to the actor. Report a missing tool or unavailable required evidence with the stage and reason. An inconclusive scan needs independent evidence before sign-off.
