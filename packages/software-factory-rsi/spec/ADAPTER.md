# The adapter

The adapter is the only part of RSI that knows a particular factory. It translates the factory's own objects and operations into the ones this policy names. `07-onboarding.md` gives the short version; this file is the specification for the build. No adapter is implemented yet.

Adapted from the RSI policy package v0.1.0 (16 Nov), rewritten to this policy's rules.

RSI's core must not import a factory's classes, assume the shape of its workflow, or contain its file paths. All of that lives here.

## How much of the adapter each autonomy level needs

| Level | Adapter must offer | Not implied |
|---|---|---|
| A0 Inspect | Read source, manifests and documents; read the budget | That the factory can be run |
| A1 Observe and diagnose | Read finished runs and traces; send a lab experiment and read its bundle | Any power to change an object |
| A2 Change in the sandbox | Create an isolated child; request qualification; check the referee's signature; write sandbox admission | Any effect on live plans |
| A3, A4 Live | Run fresh factory attempts; promote and roll back through the factory's own standing records | Promotion of an `irreversible` object, ever |

An adapter states its version, the versions of the factory's schemas it supports, which operations it offers, and the evidence that each was checked. "Unsupported" is a different answer from a failure and from "not allowed".

## Operations

Names are logical. A binding may be a local API, a command, a service or an MCP. RSI never builds a shell command out of model text.

| Operation | In | Out, and what must be checked |
|---|---|---|
| `describe_factory` | Source and configuration scope | Factory identity, its schemas, the operations offered |
| `snapshot_sources` | Repositories to include and exclude | Commit plus hashes of uncommitted content in scope; one snapshot reference |
| `list_targets`, `read_target` | Snapshot, ids | Targets with kind, version, interface, `may_change`, effect class, and a reference to the factory's own record |
| `read_runs`, `read_trace` | Scope, cursor, visibility | Finished-run records; trace summaries keep source locations |
| `read_budget` | — | What the human set and what is spent. There is no write |
| `check_mapping` | A proposed mapping | Whether versions and scopes agree, and the gaps |
| `create_child` | Fixed parent, allowed paths | A child identity in an isolated workspace; the parent is untouched |
| `submit_factory_attempt` | A named version of an object, a task, a budget, an environment | A job id, and a receipt of exactly what was configured and loaded |
| `submit_lab_experiment` | A frozen experiment request | A job id. May go to a separate lab adapter |
| `read_operation`, `cancel_operation` | A job id RSI owns | State, costs, artifacts, cleanup |
| `collect_artifacts` | A finished operation | Source, build and image identities, not just a success message |
| `request_qualification` | Child, parent, profile, stage | The referee's signed result |
| `verify_attestation` | A result and the referee's identity | Signature, freshness, that it is for this child and this session, and that it is not a replay |
| `admit_child` | Matching component qualification and critic pass | The factory's sandbox admission record |
| `promote`, `roll_back` | Matching factory confirmation, current autonomy level | The factory's standing change, with the previous state kept |
| `read_events` | Cursor | Versioned events; polling is acceptable where there is no event stream |

The child's own output is never the authority on whether it works. A protected referee or a separate lab produces the signed result, and the controller checks it before anything is admitted. A factory with no such boundary stays at A1.

## Every call that changes something

Carries the factory id, the operation, the session, the exact input references, the budget it draws on, an idempotency key and a deadline. The receipt records the adapter version, the arguments actually used and the job id. No credential is ever written into a receipt.

The controller checks the budget, the autonomy level and that the mapping is still current, records the intent, and only then calls. A timeout means the outcome is unknown. RSI finds out by the idempotency key or the job id before it retries. A factory that cannot tell a duplicate call from a new one says so, and RSI then never retries it unattended.

## Errors

`UNSUPPORTED`, `NOT_ALLOWED`, `STALE_MAPPING`, `INVALID_INPUT`, `CANDIDATE_FAILURE`, `INFRASTRUCTURE_FAILURE`, `OUTCOME_UNKNOWN`, `DEADLINE_EXCEEDED`, `BUDGET_EXHAUSTED`. The factory's own error code and raw evidence are kept beside each. An adapter does not guess that a timeout was the child's fault.

## What must be shown before an operation is `verified`

| Boundary | Shown by |
|---|---|
| Identity | Uncommitted changes, submodules and dependency changes each change the identity they should |
| Mapping | A schema upgrade, a renamed field and an unknown value cannot quietly change a meaning |
| Scope | A child cannot write to its parent, the policy, hidden inputs or a sibling object |
| Budget | A call the budget does not cover is refused; spending survives a restart |
| Execution | A job id survives a controller restart; a repeated call does not repeat the work |
| Exposure | The receipt records what the coding agents actually loaded and invoked, with versions |
| Evidence | A missing, invalid or contradictory receipt cannot become a success |
| Evaluation | A wrong signer, a wrong child and a replayed result all fail to admit |
| Standing | Sandbox admission does not affect live plans; promotion and rollback keep lineage |

Verification is for the exact operation and environment tested. It says nothing about the rest of the factory.

## The inference engine factory

The first adapter is for this factory. Its objects are capability capsules (`capsule-declaration`), check bundles and verifiers, and plan policies, static templates and composites. Its records are those in the unified dictionary. Known gaps, all in `OPEN-QUESTIONS.md`: the RSI records target one body file of one CC; check bundles name the verifier owner as who may change them; session start, target selection and activation name an authenticated human; `attribution` has no value for a verifier defect.

The `rrsi/` repo holds an earlier pilot, `domains/inference_factory`, that wires an outside loop to this factory through one prompt string. It shows where the factory can be driven from; it is not this adapter.
