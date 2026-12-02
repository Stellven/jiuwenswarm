# factory.integration_skill capsule checker

**Job:** Produce a traceable integration of a selected component into the authorized engine checkout and build.

**Rules:**

1. Reconcile the selected component, dependencies and scoped source changes with the recorded base, integration commit and build result. A claimed image must resolve to the retained successful build.
2. For a configuration claim compare the effective-config probe's requested and observed values, engine lines and exit status for that image. For a lab comparison match the returned evidence references to the admitted arms and their executions. Keep development verify rows within their fixture scope.

**Planted faults:**

- Cite a build of the parent revision as the integrated image. Rule 1 catches the wrong source.
- Treat requested argv as proof of effective engine configuration. Rule 2 requires the probe lines.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** The `verify` capability checks the declared CPU development suite.
`verify_effective_config` returns the staged `effective_config` row. A successful process without
any observed engine line fails the row. An unsuccessful or contradictory effective-config probe
fails through its native error.

**Checker-agent rules.** Confirm the integrated revision is the one in the successful build
receipt and in the retained run. For a gated component match the declared activation, stock or
gate-off behavior, and output parity to that exact image. Treat preflight and config probes
according to their own scope.
