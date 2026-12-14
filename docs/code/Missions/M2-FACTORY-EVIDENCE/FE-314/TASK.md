# FE-314 · Retain shared Factory evidence custody

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Tasks](tasks.md)

| Field | Value |
| --- | --- |
| Revision and executor | r1, 2026-12-14, Codex |
| Scope | Issue #314, including actor feedback, exact candidate reuse, Scheduler realignment exhaustion and the existing closure gate. |
| Checkout | `inspect-evidence-314`, branch `codex/20261214-inspect-evidence-alignment`, base `3f4c70d38` |
| Provider | Factory node-check host and Scheduler |
| Consumers | Bound Factory execution actor and Scheduler repair turn |
| Paths | `jiuwenswarm/factory/`, `tests/factory/test_evidence_alignment.py` |
| Native feature | `docs/code/Missions/M2-FACTORY-EVIDENCE/FE-314/` |
| Evidence retention | Synthetic test source in the repository. Raw test output and red evidence in the isolated private test directory. |

## FE-IF-314 r1

| Property | Definition |
| --- | --- |
| Current snapshot | For each reserved evidence output, `evidence_alignment.outputs` carries the exact subject digest, refs and the host reservation establishing the active scope. The node's current binding and generation scope the view. |
| CC status | `evidence_alignment.ccs` reports each required CC's current, missing, failed, superseded, running or error state. A changed subject identifies the previous digest and the reservation establishing the active digest. |
| Reuse | A missing or superseded CC can receive `factory.node_check.start` inputs from the view. The optional `expected_snapshot` object contains the binding and output digest map and is checked against the submitted subject and active reservations at admission. The actor supplies any CC-specific verifier inputs. |
| Stops and retries | A stale reuse request fails before reserving work. A superseded request is ineligible for automatic retry. Exhaustion uses Scheduler repair routing and names the output, count, threshold and recorded result. |
| Authority and compatibility | Reading the view has no side effects. Explicit candidate changes use the existing inputs. Exact reusable checks retain their existing keys. Overall verdict and done continue to require current signed measurements and exact citations. |
| Machine-readable input | `jiuwenswarm/factory/ccs/node_check/cc.yaml` |
| Verification | V01 and V02 in [plan.md](plan.md) |

Live providers, GPU execution, campaign recovery and source-port defaulting are outside the task scope.
