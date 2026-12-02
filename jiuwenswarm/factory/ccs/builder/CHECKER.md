# factory.builder checker

**Job:** Produce an identifiable build from the owned source revision and retain evidence of the executable or image delivered.

**Rules:**

1. Trace the build from the returned attempt ID to its successful terminal record and retained result references. Match source revision, build subject and executable digest against verify_build.
2. For an image-start claim require the isolated version probe for that immutable image and check its executable digest against the compiled binary.

**Planted faults:**

- Use the submit acknowledgement to claim a completed build. Rule 1 requires the retained build result.
- Probe an image containing an older executable. Rule 2 compares the executable identities.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
