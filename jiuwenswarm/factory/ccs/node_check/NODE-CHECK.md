# Submit a node candidate

Call `status` with the graph node ID. For each bound CC, call `start` with that node ID, `output: "cc:<cc id>"`, a one-sentence `step_claim`, and `candidates` keyed by the outputs assigned to the CC.

Each diff takes a checkout and optionally a patch file. Evidence takes `refs.evidence_ids`, source bundles take `refs.artifact_ids`, an image takes `refs.build_attempt_id` and `refs.image_id`, and delivery takes `refs.request_id`. A declared tool can take subject ports in that output's `verifier_inputs`. The host supplies pinned policy and validates subject provenance.

For a missing sign-off on retained evidence, use the CC's call from `evidence_alignment.ccs`. Keep its refs and `expected_snapshot` intact. Supply any verifier inputs required by that CC's own declared tools. If the host reports a changed snapshot, read status again.

After all CCs pass, call `start` with `output: "node"` and the candidate map for all required outputs. Poll `status` for the verdict. Cite the sign-off IDs and the passing node verdict in the done patch. Return part findings to the actor. Node issues and infrastructure errors go to the scheduler.
