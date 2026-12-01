# analysis.expert_prefetch_readiness checker

**Job:** Determine how many issued expert prefetches were consumed ready on demand in the matched native runs.

**Rules:**

1. Identify the retained stock, off and on scopes and check workload, launch flags, allocations and execution identities against their controls. Look for gate-off silence and the enabled arm's actual prefetch counters.
2. Reconcile requested, already-resident, issued and useful-ready counts with the retained counters. Only observed consumption of an issued ready slot contributes to useful-ready. Require verify to reproduce the report exactly.

**Planted faults:**

- Count a previously resident copy as a useful issued prefetch. Rule 2 catches the extra hit.
- Replace a missing matched control with another allocation. Rule 1 checks the launch records.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
