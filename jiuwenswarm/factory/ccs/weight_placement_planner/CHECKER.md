# placement.build_weight_placement_planner capsule checker

**Job:** Build a gated weight-placement plan whose named assignments agree with effective model loading and respect the capacity budget.

**Rules:**

1. Require a verify receipt for the candidate's allowed delta and default-off gate. Validate the emitted plan's version, row count, per-name assignments and byte ledger using the saved plan and loader output.
2. Require the eligible runtime log to show active, effective load mode and exit stats. Compare gate-on output with stock explicitly configured for the same placement, and gate-unset output with ordinary stock. Check rollback evidence for a rejected plan.

**Planted faults:**

- Report one tensor on a different device than the loader assigned. Rule 1 checks per-name agreement.
- Claim activation using an INFO literal present only in the patch. Rule 2 requires observations from the run.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.

**Mechanical evidence.** Use `verify` for scope and the default-off gate, `validate_plan.py` for
the plan document and `check_markers.py LOG --name weight_placement_planner --expect-active --load-mode MODE`
for eligible loader evidence. `effective_load_mode_matches` rejects a conflicting earlier effective loader mode
even if the last line matches. An initial `none` report can precede an effective load.

**Checker-agent rules.** Check per-tensor assignments against the effective loader evidence and
reconcile peak backing bytes across phase transitions when the plan reports those peaks. Exercise
an insufficient grant, require rollback to the prior configuration, and compare enabled and
unset outputs with their matched stock controls.
