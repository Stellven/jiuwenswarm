# factory.cc_qualification checker

**Job:** Produce a scoped qualification record for the selected release, verification unit or policy assessment.

**Rules:**

1. Match the inspected package identity and declared unit to the release cited in the output. A verify_unit result must identify the saved task evidence, checker and implementation identities used for that unit.
2. For eligibility, reconcile the assessment observation with the operator policy, selected capabilities and required unit results. A failed or stale unit blocks eligibility; recording a refusal can be the correct assessment.

**Planted faults:**

- Use a successful profile-unit result to qualify an unrelated submit capability. Rule 2 checks coverage.
- Reuse a verification observation after the implementation hash changes. Rules 1 and 2 catch the stale identity.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
