# Capsule checks and node acceptance

The actor builds with the bound CCs' actor materials and capabilities. Each bound CC needs a capsule check. The capsule checker uses a separate session with the checker kit at the pinned release. The scheduler receives each capsule check and one node verifier verdict for the entire node attempt.

| Decision | Evidence | Result |
|---|---|---|
| Capsule check (CC sign-off), keyed by `cc:<id>` | The actor's step claim, the CC's assigned outputs, release-pinned rules and any checker tool rows | Release digest, material digests, tool measurements, checker reply, session ID and actionable findings |
| Node verifier verdict, keyed by `node` | Task objective, admitted node contract, candidate artifacts, host-attributed turns and job evidence, host checks and signed CC releases | A status and evidence per output and issues with severity, evidence and likely cause |
| Closure | Current final, frozen dispatch binding, candidate identities, all passing sign-offs and passing node verdict | Host admits the done transition when the node cites these records |

The host runs each declared CC tool for its assigned output before starting the checker session. A failed tool ends the check. An unavailable tool or reviewer is an execution error. After the mandatory tools pass, the capsule checker judges its assigned outputs against its release's pass and halt rules. Checker helpers run in a disposable workspace with a time and memory bound. A checker that cannot tell is retried once. A second inconclusive reply becomes an execution error.

The node verifier receives the artifacts together and assesses each against its criteria. The host supplies mechanical results for source bundles, evidence links, image and delivery receipts and staged measurements. A failed host check, blocker issue or failed output fails the verdict. Every passing format-2 capsule check and node verdict requires a recorded agent reply and session, including nodes with `verifier.review: false`. A changed candidate or final invalidates its decisions. At closure the host revalidates the candidate, binding and measurements, and repeats tool checks that require a fresh verdict.

The agent-facing `factory.node_check.start` accepts `node_id`, `output` (the decision key), `candidates` (an object keyed by output name), and a `step_claim` for CC sign-off. `status` presents the current decisions. The scheduler calls `signoffs(host, task_id, node)`, `node_verdict(host, task_id, node)` and `part_failures(host, task_id, node)` in `node_check.py`. Failed capsule checks feed their findings back to the actor in bounded fix turns under the same final. The final's `node_limits.fix_turns` sets the budget, which defaults to eight. A failed node verdict or exhausted actor fix budget goes to the scheduler. Execution errors use the check retry path. See the [controller record commands](CONTROLLER.md#read-the-run-record).

Set `FACTORY_REVIEW_OPENAI_BASE_URL` and `FACTORY_REVIEW_MODEL` for the model API and `FACTORY_REVIEW_API_KEY` when it requires authentication. The Factory starts an openJiuwen ReAct agent in a fresh session for each capsule checker and node verifier invocation. The model API receives the role and its review packet. The host runs capsule checker tools and validates the returned verdict before recording it.

For a fixture or explicit command override, set `FACTORY_REVIEW_CMD`. A command receives `FACTORY_REVIEW_ROLE=checker` or `FACTORY_REVIEW_ROLE=node_verifier`. Required reviews fail with a configuration error when neither backend is configured.
