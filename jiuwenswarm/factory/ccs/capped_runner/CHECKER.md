# factory.capped_runner checker

**Job:** Run the selected recipe under its declared resource cap and return evidence tied to that execution.

**Rules:**

1. Identify the task-owned capped_run observation, recipe and terminal outcome. For a run claim, reconcile the cap and measured memory and check retained requests for a smoke or the production receipt and manifest for a replay.
2. For a build claim use verify_build to match source revision, target, architecture and binary identity. For a fixture claim use verify_fixture to bind the capped receipt to the actual candidate patch and sealed verifier release.

**Planted faults:**

- Reuse a successful fixture receipt after editing the patch. Rule 2 checks the patch identity.
- Replace measured memory with the configured cap. Rule 1 requires the execution measurement.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
