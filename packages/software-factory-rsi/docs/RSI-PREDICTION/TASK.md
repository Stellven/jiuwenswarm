# RSI-PREDICTION — Statistical Scheduler CCs

## Identity

| Field | Value |
| --- | --- |
| TASK / revision / date | RSI-PREDICTION / r4 / 2026-12-16 |
| Parent TASKS | [Software Factory RSI tasks](../TASKS.md) |
| Executor | Factory Scheduler and RSI workbench owners |
| Requested outcome and source | Implement statistical configuration selection and independent evaluation on M2. The RSI Factory Build Plan in the companion M2 RSI V2 checkout allocates §4 Selection, §5 Evaluation and §6 Admission and Proof to this work. |
| Included scope / exclusions | Scheduler prediction, replay policy comparison and future-plan activation. Add campaign-scoped strategy selection at each frozen Granite runtime wave. Let RSI generate a bounded prediction CC from released observations and pass its sealed definition to the independent archived evaluator. Generated revisions are eligible only for evaluation in this scope. Live UC6 remains a connected verification dependency for approved policies. |
| PRD and architecture references | M2 build plan §§4–6, Run 6 fixture declaration scheduler.prediction 1.4.0 and the [Factory selection interface](../../../../docs/architecture/factory/selection-interface.md). |
| Checkout / branch / base | Inferece-Engine-SW-Factory / codex/rsi-predictive-scheduling / ea39dde5d690bb9f91e71f1dcb48fa485984d597 |
| Affected paths | jiuwenswarm/factory/scheduler.py, jiuwenswarm/factory/prediction*.py, jiuwenswarm/factory/engine_prediction.py engine generation and learning, operations/prediction-wave.mjs and its planning, history and verification modules, and focused tests in tests/factory. |

## Spec Kit registry

| Artifact | Exact path | Authority |
| --- | --- | --- |
| Feature directory | packages/software-factory-rsi/specs/rsi-prediction | One directory for this task |
| [spec.md](../../specs/rsi-prediction/spec.md) | specs/rsi-prediction/spec.md | Acceptance |
| [plan.md](../../specs/rsi-prediction/plan.md) | specs/rsi-prediction/plan.md | Blocks and verification procedures |
| [tasks.md](../../specs/rsi-prediction/tasks.md) | specs/rsi-prediction/tasks.md | Work and acceptance-to-evidence matrix |
| Evidence | specs/rsi-prediction/tasks.md | Local command and outcomes |
| Supporting artifacts | Tests, external archived fixtures and [retained receipts](../../specs/rsi-prediction/tasks.md#v06-autonomous-prediction-cc-discovery) | Reproduction inputs and generated evidence |

## Dependencies

| Dependency | Required behavior or artifact | Condition | Work affected |
| --- | --- | --- | --- |
| [RSI-M2-REPRODUCTION](../RSI-M2-REPRODUCTION/TASK.md) | Authenticated Lab receipt and returning the result to the same case | A pinned eligible campaign, isolated Lab and independent parity receipt | B03/V04 |
| Run 6 and Q2_K archives | Recorded configurations and measurements | Exact archive, platform and optional model versions and checkpoint | B02/V03 |

## RSI-IF-PREDICTION@r1

| Property | Definition |
| --- | --- |
| Provider / consumers | Factory Scheduler owns selection and reservations. RSI-PREDICTION evaluation and planned Factory campaigns consume them. |
| Purpose | Select one eligible configuration inside the admitted campaign budget. |
| Input | A case ID, campaign ID, plan SHA-256, feature schema SHA-256, parity-passing decode objective, per-reservation decision ID, positive total budget, seed, immutable policy and optional Stock fallback pin, ordered candidate feature rows and launch digests, declared Stock order, prior terminal observations and SHA-256 receipt identities. The enrollment caller supplies validated launch criteria and authentic comparable receipts. An observation records measured speed in tokens/s and parity or an explicit invalid build or missing measurement. |
| Output | One eligible candidate, exact policy pin, snapshot digest, optional finite forecast and acquisition score, selection reason and optional fallback cause. A reservation also records the Lab idempotency key and decision digest. |
| States and invariants | Only previously untested candidates can be reserved. Reservations spend one slot. Only one reservation can await its terminal receipt. Admission is read when opening the campaign and remains frozen on retries. |
| Errors, timeout, retry, cancellation | Invalid or unavailable policy results fail closed or use the preapproved pinned Stock fallback. Workers are bounded by the campaign timeout. A simultaneous request cannot replace an outstanding reservation. The caller retains the original request key across retries and records failure as a terminal observation when issued by the Lab. |
| Side effects and idempotency | Pure selection produces a receipt without I/O to Lab. Enrollment and reservations write to the Scheduler journal. Returning the same terminal receipt is idempotent. |
| Compatibility and migration | Opt-in campaign interface. Existing matrix callers retain their entry points. |
| Source contract | jiuwenswarm/factory/prediction.py, prediction_campaign.py and engine_prediction.py |
| Verification responsibilities | Scheduler and evaluator checks V01–V03. Isolated Lab/RSI journey V04. |
| Connected verification | [RSI-M2-IF-ENGINE-EXPERIMENT@r5](../RSI-M2-REPRODUCTION/TASK.md) consumes the approved Scheduler policy for the runtime portion of a private campaign. The source job uses a fixed recipe and a separate executable. Its observation is excluded from this fit. |

## RSI-IF-PREDICTION@r2

The adaptive engine boundary extends r1 and retains its control and receipt checks. The trusted enrollment caller supplies the allowed methods in preference order in both the request and the exact campaign grant. The controller pin seals the approved runtime revisions, optional previous same-executable incumbent and comparison rule. Existing grants for one Additive revision continue to use r1.

| Operation | Adaptive contract |
| --- | --- |
| Enroll | Bind methods, human operator, case, campaign, plan and new-job budget. Return the controller pin and native approved pins. An enrolled scope rejects changed methods, runtime revisions, incumbent, input menu or history. |
| Recommend | Use only frozen or previously released observations. Return the chosen native pin, untested recipe and strategy digest for the keyed request. This action consumes no slot. |
| Reserve | Require the recommendation digest for the same keyed request and observation prefix. Store the selected native method and evidence in the decision and bind them to its digest. |
| Record and verify | Keep the same terminal-observation interface. Replay from the stored snapshot and exact controller and native pins. Verify the strategy digest, selected recipe and original decision. |

## Changes and unresolved decisions

| ID / date | Change or question | Affected records | Dependent verification | Resolution condition |
| --- | --- | --- | --- | --- |
| 1 / 2026-12-15 | Register the M2 prediction scope as a consumer of #230. | RSI-IF-PREDICTION@r1, native spec/plan/tasks | V01–V04 | Verify integrated candidate and preserve historical replay evidence. |
| 2 / 2026-12-15 | Let RSI select an approved method for each isolated runtime wave using prior observations. | RSI-IF-PREDICTION@r2, native spec/plan/tasks | V05 and connected Granite campaign | Rebuild every selected strategy and join the UC6 receipt on the pinned decision. |
| 3 / 2026-12-15 | Generate an additional prediction CC from observed forecast errors and independently replay the sealed definition at fixed budget. | Native spec/plan/tasks. Evaluation-only registry entry uses the existing adapter contract. | V06 | Qualify the interface and reproduce archived decisions. A promotion requires separately held-out campaign evidence and the existing human admission and activation steps. |

| 4 / 2026-12-16 | Connect statistical scheduling to the next eligible runtime wave using comparable retained measurements. | RSI-IF-PREDICTION@r2. The host owns dispatch, approval and evidence custody. | V07 | Check real decisions from frozen inputs, restart, UC6, and the regenerated Granite recipe. |
