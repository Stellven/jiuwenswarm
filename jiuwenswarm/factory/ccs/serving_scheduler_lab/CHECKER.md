# engine.serving_scheduler_lab checker

**Job:** Produce a bounded request schedule, its trace analysis or a matched policy comparison with correct token accounting.

**Rules:**

1. For each scheduled step check active requests, token budget and arrival/admission/finish order. Reconcile completed prefill and decode counts with every request, retaining incomplete work at the step bound.
2. For analysis or comparison recompute trace totals and compare the policies on the same request set. Check verify's CPU invariant rows within their fixture scope; a simulated schedule supports a modeled timeline.

**Planted faults:**

- Emit tokens for a request before arrival. Rule 1 catches the ordering error.
- Report a request as complete after dropping its last decode token. Rule 1 checks demand totals.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
