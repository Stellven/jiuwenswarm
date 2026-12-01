# CC sign-offs and node acceptance

The actor builds with the bound CCs' actor materials and capabilities. Each CC has its own checker session, restricted to the checker kit at the pinned release. The scheduler receives each sign-off and one verdict for the entire node attempt.

| Decision | Evidence | Result |
|---|---|---|
| CC sign-off, keyed by `cc:<id>` | The actor's step claim, the CC's assigned outputs, release-pinned rules and any checker tool rows | Release digest, material digests, tool measurements, checker reply, session ID and actionable findings |
| Node verdict, keyed by `node` | Task objective, admitted node contract, candidate artifacts, host-attributed turns and job evidence, host checks and signed CC releases | A status and evidence per output and issues with severity, evidence and likely cause |
| Closure | Current final, frozen dispatch binding, candidate identities, all passing sign-offs and passing node verdict | Host admits the done transition when the node cites these records |

The host runs each declared CC tool for its assigned output before starting the checker session. A failed tool ends the check. An unavailable tool or reviewer is an execution error. After the mandatory tools pass, the checker judges its own part against its release's pass and halt rules. Checker helpers run in a disposable workspace with a time and memory bound. A checker that cannot tell is retried once. A second inconclusive reply becomes an execution error.

The node verifier receives the artifacts together and assesses each against its criteria. The host supplies mechanical results for source bundles, evidence links, image and delivery receipts and staged measurements. A failed host check, blocker issue or failed output fails the verdict. Host-only nodes can disable agent review explicitly. A changed candidate or final invalidates its decisions. The host repeats live tool verdicts at closure.

The agent-facing `factory.node_check.start` accepts `node_id`, `output` (the decision key), `candidates` (an object keyed by output name), and a `step_claim` for CC sign-off. `status` presents the current decisions. The scheduler calls `signoffs(host, task_id, node)`, `node_verdict(host, task_id, node)` and `part_failures(host, task_id, node)` in `node_check.py`. Part findings go to an actor fix turn. A failed node verdict goes to the scheduler for revision.

Reviewer transports carry the role. A command receives `FACTORY_REVIEW_ROLE=checker` or `node_verifier`. Codex runs an ephemeral session using workspace-write for checker helpers and read-only for node review. The OpenAI-compatible transport receives the role and review packet.
