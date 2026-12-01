# engine.gpu_kernel_lab capsule checker

**Job:** Produce a routed expert-matvec reference, native kernel comparison or pinned dispatch decision for the stated shape and routes.

**Rules:**

1. For numerical output reconcile input, weights, route IDs and gates with the FP64 reference, including repeated expert selections and column tails. A native result requires actual shape and kernel run evidence.
2. For dispatch claims require trace_dispatch to bind the source and library, pack headers and applicable capture receipts. For a candidate require verify_candidate rows for the covered routes, exact quantized parity, fallback and disabled path.

**Planted faults:**

- Drop a repeated route contribution from one token. Rule 1 catches the weighted-output difference.
- Cite an eligible source branch as evidence the kernel ran. Rule 2 checks the capture and its pins.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** Use `check_reference` for the complete CPU result returned by
`evaluate`. `fp64_route_replay` rejects dropping a repeated route contribution. For the conditional
native kernel, `verify_candidate` checks all route slots, exact comparisons and disabled and
unsupported-shape stock dispatch from the pinned receipts.

**Checker-agent rules.** A CUDA claim needs measured launch evidence for the exact source/library,
type and shape. Compare unequal expert slices and scales across remapped slots, and verify the
launch specialization against the weight type. Bind the reported receipt and scope to the candidate
patch. A source branch alone proves eligibility.
