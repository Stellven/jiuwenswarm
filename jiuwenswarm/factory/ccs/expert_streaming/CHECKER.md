# engine.expert_streaming capsule checker

**Job:** Integrate the selected expert-streaming component with its dependencies and retain evidence of its actual use.

**Rules:**

1. Match the component descriptor, patch identities, base revision and ordered dependencies to the candidate change and build receipt.
2. For an engagement claim match the selected component's declared engagement checks to the actual candidate run stderr and the engagement observation. Compare the effective switches and matched control output. Development verify rows establish only their stated fixture scope.

**Planted faults:**

- Set the enable environment variable but leave the component's marker absent. Rule 2 catches the unobserved path.
- Build against a revision missing a required earlier patch. Rule 1 checks dependency lineage.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** The `verify` capability checks the declared CPU development suite.
`verify_effective_config` adds `effective_config` to the probe receipt and fails when it has no engine
lines. For a released historical component use its own `verify` on the candidate and stock logs.
A requested switch without the component's observed marker fails the corresponding `engagement_N`.

**Checker-agent rules.** Tie those logs and the build to the matching patch lineage and workload.
Require stock/gate-off output parity and reconcile the enabled component's observed work. If the
change revises the stream reader or join, use delayed writes and short reads to verify lease lifetime,
authentic bytes and error handling.
