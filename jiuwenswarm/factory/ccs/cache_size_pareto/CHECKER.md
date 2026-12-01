# analysis.cache_size_pareto checker

**Job:** Compute a Pareto comparison of the observed native cache capacities separately for each prompt length.

**Rules:**

1. Match the report to the verified launch scopes and observed allocations. Recompute each arm's steady request counts, ranges and medians by prompt size; account for startup separately and preserve missing treatments and controls.
2. Check the per-size front using both median TTFT and decode rate, and require exact report equality in verify for the same retained evidence.

**Planted faults:**

- Include discarded warmups in one arm's median. Rule 1 changes the sample count.
- Promote a dominated capacity by pooling different prompt lengths. Rule 2 compares fronts separately.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
