# Validation of engine.size_prefill_batch

## CC checker sign-off

**Job:** Produce a feasible prefill batch plan and confirm its settings and output agreement on the retained capped runs.

**Rules:**

1. Recompute the plan's single-ubatch prompt coverage and logical batch constraint from its prompt lengths, batch and ubatch sizes.
2. For the applied plan require the candidate server's n_batch and n_ubatch, measured buffers and cache allocation to satisfy the rows below. Match baseline and candidate requests by state and repetition and check their output prefix.
3. For `verify_capped`, match the two distinct host serve observations to their successful baseline and candidate attempts, retained server logs and output hashes. The plan reference must match the baseline load and the candidate command must apply only the planned overrides.

**Planted faults:**

- Leave the server at the old batch size after changing the plan. The batch_applied row fails.
- Compare cold candidate output to a warm baseline row. The output_agreement row checks the pairing.
- Cite the same successful attempt for both arms. Rule 3 checks the observation and attempt identities.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

Stages, weakest first: `native CC execution` (the plan document and the arithmetic), `runtime acceptance`
(what a real capped server load printed and what it generated).

| check | stage | fails when |
|---|---|---|
| plan_format | native | the plan is not a factory.prefill-batch-plan/1 document |
| one_micro_batch | native | a planned prompt is longer than the ubatch |
| batch_covers_ubatch | native | `-b` is smaller than `-ub` |
| batch_applied | runtime | the server log's `n_batch`/`n_ubatch` differ from the plan |
| device_budget | runtime | measured CUDA0 + host compute buffers exceed the budget, or the log has no compute buffer line |
| moe_cache_applied | runtime | measured cache differs from the plan by more than the permitted slot-rounding margin |
| budget_filled | runtime | measured device buffers plus headroom and the 2 GiB tolerance fall below the budget |
| estimate_safe | runtime | measured buffers exceed the plan's estimate by more than 2% |
| output_agreement:<request> | runtime | baseline and candidate request/state/repetition keys differ, a prompt lacks cold or warm rows, or outputs differ within the first `min_agree_chars` characters |

`verify` is done only at runtime acceptance with no failure. `plan` is done when the baseline log is at (at
least) the target context (`baseline_context`) and its estimate fits the budget (`fits_budget`).

1.3.0 adds optional paired measurements to planning. An explicitly supplied reference with missing or
incompatible log evidence fails the input check. CPU tests cover transferring the three measured deltas,
using the linear estimate at an unmeasured batch, and rejecting incompatible context, layout, build,
and baseline allocations. Fresh planned-run evidence is still required for runtime acceptance.

1.1.0: 1.0.0 also scaled the KV buffer with the ubatch. At a 4096 context that overestimated by about 3 GiB; at a
32k context (KV about 8 GiB) it would have rejected every ubatch above 512. KV is now taken as measured.

Planted faults (tests/test_prefill_batch_capabilities.py, real Spark logs and rows): server ran the default
batch; budget below the measured buffers; a prompt longer than the micro-batch; outputs diverging before the
required prefix; a log without the compute buffer line; a missing baseline row; a malformed plan. All fail.

Outside the capsule checks: speed (the lab measures it), output quality beyond the common prefix, and host
memory (the lab samples the cgroup peak).

**Additional capsule check.** `context_applied` rejects a candidate with the intended
batch sizes but the wrong startup context. The checker agent binds the capped evidence to the
same model, build and prompt set, and retains baseline output agreement and buffer evidence.
