# factory.engine_inspector checker

**Job:** Return reproducible evidence of the source, image, command-line support or effective configuration inspected.

**Rules:**

1. Match the inspection observation to the authorized subject. For source verification require clean HEAD at the task's pinned editable source commit (`pre_integration_commit`, which may be a certified seed revision distinct from the paired stock benchmark reference). Supply `expected_commit` when the task lacks that pin. If you supply an actor citation as `observed_commit` or `commit`, it must also match fresh HEAD. For preflight bind the help digest and supported flags to the resolved immutable image ID.
2. For effective configuration reconcile the requested values with the actual engine lines, exit status, abortion indicator and mismatches in the probe receipt. For Strata inventory use the inspected asset records as the evidence.

3. For a retained image executable, use the current actor measurement observation and the node ID with verify_executable. Require its manifest, supplying layer, absolute member path, byte count and hash to match a fresh reading of the operator-admitted layout.

**Planted faults:**

- Reuse a help digest from another immutable image under the same tag. Rule 1 catches the identity mismatch.
- Copy the requested load mode into the effective field despite a different stderr value. Rule 2 catches it.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
