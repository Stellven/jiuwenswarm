# engine.strata_throughput_workbench capsule checker

**Job:** Prepare a single bounded throughput-profile change or return experiment evidence tied to that treatment.

**Rules:**

1. For design, match the installed template hash; for apply, compare the original and candidate profile field by field and require verify_profile to support the declared single setting.
2. For a collected run match the selected template and cycle to the owned benchmark child, retained raw evidence and resource summary. Treat a static profile or development verify receipt as evidence only for its stated operation.

**Planted faults:**

- Change two throughput settings in one profile. Rule 1 and verify_profile catch the extra change.
- Cite another benchmark child's raw rows for this cycle. Rule 2 checks their origin.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** `verify_profile` returns `single_throughput_setting` on the exact
bounded profile transform. Editing another environment override causes the tool to reject the
candidate.

**Checker-agent rules.** Bind the cycle, child attempt and raw rows to the template, workload,
build, and baseline profile. Compare effective settings and outputs on the matched control and
candidate before claiming engagement, safety or parity.
