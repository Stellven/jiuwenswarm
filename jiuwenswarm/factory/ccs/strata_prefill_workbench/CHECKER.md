# engine.strata_prefill_workbench capsule checker

**Job:** Produce the scoped prefill profile, campaign design or retained campaign result for a single native chunk-size treatment.

**Rules:**

1. For a design or profile claim compare the arm configurations: the prefill chunk is the only treatment, with full-six routing and drafting disabled. Match the profile-check output to the candidate.
2. For an executed screen or confirm campaign identify the admitted attempt and check the raw cells for the declared order, startup chunk, warmup exclusion, zero draft activity and paired single-token IDs and finish reasons. Preserve the scope of development verify rows.

**Planted faults:**

- Change an environment override in the candidate as well as its chunk. Rule 1 catches the second treatment.
- Replace the effective chunk with the requested value despite different startup evidence. Rule 2 checks the observed value.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** `verify_profile` emits `prefill_chunk_request` for the requested static
profile and rejects a profile still at a different chunk. The profile pair's `profile-single-change`
qualification unit checks the independent baseline for collateral settings.

**Checker-agent rules.** Tie the admitted attempt to the raw observations. A reported chunk copied from
requested argv while startup reports a different value fails rule 2. Use the matched unchanged arm
for output parity and check disabled drafting and zero draft activity before claiming engagement.
