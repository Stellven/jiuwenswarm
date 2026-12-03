# factory.builder checker

**Job:** Produce an identifiable build from the owned source revision and retain evidence of the executable or image delivered.

**Rules:**

1. For an image output, use the host's image check to trace that exact image ID to the successful Builder attempt, its retained request and build record, and its executable digest. The attached provenance names the frozen source archive and the sealed CCv2 submission receipt when those records are available. The host compares the submission release to `dispatch_binding.builder_pin.release` from the original build dispatch. The packet's `reviewing_release` identifies the checker kit and may differ when a later dispatch reviews or reuses the image. Backend telemetry may use a separately computed implementation digest for the submission call.
2. For a tool-backed evidence output, match the source revision, build subject and executable digest against the contracted `verify_build` result.
3. When an output claims image startup, require the isolated version probe for that immutable image and match its executable digest to the compiled binary. An image build with `verify_image=false` retains packaging evidence without an isolated startup observation.

**Planted faults:**

- Use the submit acknowledgement to claim a completed build. Rule 1 requires the retained build result.
- Probe an image containing an older executable. Rule 3 compares the executable identities.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
