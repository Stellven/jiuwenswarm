# RSI-PREDICTION implementation plan

**TASK** [RSI-PREDICTION](../../docs/RSI-PREDICTION/TASK.md)
**Spec** [Acceptance](spec.md), r4
**Revision and date** r4, 2026-12-16
**Branch** codex/rsi-predictive-scheduling
**Source** Companion M2 RSI Factory Build Plan §§4–6

## Technical context

Use the M2 Python runtime and a Scheduler-owned SQLite journal. NumPy supports Additive. BoTorch requires Torch, BoTorch and GPyTorch. TabPFN requires Torch, TabPFN and an explicitly pinned local checkpoint. Resolve heavy dependencies in the isolated worker environment. Keep the normal Scheduler startup path independent of these packages.

## Constitution check

The task register, TASK and one feature directory own the allocation, boundary and acceptance respectively. The work matrix records local checks and outstanding live evidence.

## Blocks

| Block | Responsibility / AC | Inputs and outputs | Dependencies | Paths |
| --- | --- | --- | --- | --- |
| B01 | Registry, validation, selection and worker isolation / AC-001 | Immutable typed decision snapshot and bounded decision | RSI-IF-PREDICTION@r1 | jiuwenswarm/factory/prediction.py, prediction_models.py and scheduler.py |
| B02 | Independent evaluation and future admission / AC-002, AC-003 | Released observations, configuration schema, fixed budget, scopes and activation boundaries | B01 | jiuwenswarm/factory/prediction_replay.py, prediction_admission.py and adapter modules |
| B03 | Durable Scheduler reservation and receipt / AC-003, AC-004 | Frozen approved plan, reservation, joined Lab terminal observation | B01, B02 admission lookup, RSI-M2-REPRODUCTION | jiuwenswarm/factory/prediction_campaign.py, engine_prediction.py and scheduler.py |
| B04 | Released-prefix prediction CC discovery and isolated qualification / AC-006 | Declared warm-up receipts, scoped tree definition and pin, matched evaluation and keep decision | B01 and B02 with original Run 6 and Q2_K archives | jiuwenswarm/factory/prediction_discovery.py, prediction_tree.py and prediction_evaluate.py |

B01 binds the digest of the immutable snapshot to the returned choice. The adapter sees only features, fitted training speeds and deterministic inputs, including eligible ranks derived from the Stock queue. Historical fitting can include all completed speeds. New policies fit passing measurements by default. B03 computes outside the write transaction and rechecks the current state before reservation. Journaling protects dispatch retries and observation release. The Lab consumer owns external dispatch and uses the reservation key for idempotency.

Adaptive engine enrollment uses RSI-IF-PREDICTION@r2. It records the method allowlist, local runtime revisions and prior same-executable incumbent in a controller pin. The actual decision carries the selected native policy revision. Stock uses the declared exploration order when the passing prefix has fewer than two observations. Forecast methods compare up to three common chronological held-out passing outcomes, each trained on earlier passing measurements. A challenger can displace a scored incumbent if it improves mean symmetric relative absolute error by at least 0.02 and wins a majority of folds. Two folds are required to compare. Tied or insufficient evidence preserves the available incumbent. Stock supplies order without a throughput forecast.

Optional runtime dependencies and TabPFN's pinned local checkpoint are checked before comparison. Native fitting and scoring have per-method worker timeouts and show unavailable methods in the strategy receipt. Recommendation consumes no slot. Reservation rechecks the digest on the current prefix and journals the strategy inside the Scheduler decision. Independent replay rebuilds the controller from those inputs and checks the original recipe, strategy and decision. The recommendation measures predictive performance on the observed prefix. Campaigns need separate held-out verification for promotion.

Discovery receives only warm-up receipts and feature schema. It starts the chronological error check after four passing observations and requires at least two held-out warm-up forecasts. If the largest error is at least 5%, RSI evaluates a finite grid of tree definitions on the same chronological folds and seals the lowest mean relative error with deterministic tie order. The tree fits parity-passing observations with seeded bootstrap samples, bounded split search and capped input sizes. The registration binds the definition, adapter source, fit and runtime. The separate evaluator checks the proposal's supplied digest and adapter pin, verifies cold and repeated fitted decisions in workers, and runs the existing sequential comparison with both policies fitting passing rows. Post-warm-up outcomes and the archive target stay out of the author inputs and policy snapshots. The qualification CLI treats its comparisons as developmental. Independently reserved campaign evidence remains a separate admission input.

## Verification design

| Check | Level / AC | Fixture and dependency mode | Expected assertion | Procedure |
| --- | --- | --- | --- | --- |
| V01 | Block / AC-001 | Synthetic monotonic candidate rows and bounded worker | Actual Stock and Additive choices, invalid replies, pin mismatch, budget exhaustion, finite model values, worker timeout and approved fallback | In M2 run python -m pytest -o addopts="" -q tests/factory/test_scheduler_prediction.py tests/factory/test_post_cartesian_predictor.py |
| V02 | Boundary / AC-003 | Isolated SQLite file and controlled admission boundary | Concurrent retries return one reservation, selection replays from stored bytes and identical terminal receipts can resume after restart | Same command as V01 plus tests/factory/test_engine_prediction.py |
| V03 | Boundary / AC-001–003 | Versioned Run 6 and Q2_K archives and required model environments | Default 8/22 review, exact reference choices, matched prefix and budget, hidden results confined to evaluation, policy activation at eligible future boundary | Run archived evaluator through Scheduler selection. Retain archive hashes, exact policy revisions, model versions, seeds and outcomes. |
| V04 | System / AC-004 | Isolated Bluezone UC6 with approved campaign and Lab | Reconstruct selection and join independent parity and throughput. Restarting after reservation retains one accepted dispatch and one receipt. | Follow RSI-M2-REPRODUCTION and preserve the Scheduler, Lab and RSI receipt chain. |
| V05 | Boundary and connected system / AC-005 | Deterministic curvature fixture and isolated runtime waves | Paired evidence can change the method. Wrong approval, stale strategy, future outcomes and incorrect throughput cannot alter a frozen selection. Independent replay matches approved pins and the joined receipt. | Run the focused engine prediction tests and reconstruct all managed wave decisions from their persisted snapshots. |
| V06 | Block and archived boundary / AC-006 | Released-prefix fixtures, pinned Run 6 source and separate Q2_K archive | Forged or changed definitions are rejected. Changing unreleased outcomes leaves the proposal and first decision unchanged. The same challenger pin replays in both campaigns. Cold start uses Stock order, fitted replay is deterministic, and an independent process reproduces each saved pick. | Run the focused discovery tests, generate the proposal from Run 6, replay both archives and verify the challenger decisions using the commands and receipts in [tasks.md](tasks.md#v06-autonomous-prediction-cc-discovery). |

## System contribution and unresolved inputs

For V04, start the approved policy on a fresh campaign boundary. Use comparable measurements from the same executable and a fixed menu. Inspect the reservation, actual Scheduler recipe, live UC6 evidence and recorded observation in order. Repeat four times, then independently replay all four decisions from their saved observations. Reopen the [managed campaign](../../operations/README.md#predictive-runtime-waves) and check that no job or model call repeats.

V04 follows reservation through actual Lab dispatch and RSI ingress, with rollout and deployment outside this scope. The isolated Lab job, TabPFN checkpoint and BoTorch/TabPFN runtimes must be available before their respective checks can pass.


## B04 / V07 • Cross-run feedback

The host provides an authorized, single-wave enrollment, a private journal and an existing case. The history reader verifies the model, workload, reference, GPU, executable, Scheduler binding and receipt. Previously predicted waves require the matching released observation. Resolve the eligible parent using quality and the evidence available before the decision. The generator proposes only bounded settings and excludes previously tried recipes. The Scheduler owns the selection and the durable reservation.

Exercise the real Python selection worker from Node, restart between measurement and verification, and reject an early or mismatched receipt. Reopen a completed wave and check that another grant can use the verified result. On Bluezone, replay each archived snapshot independently, repeat Scheduler admission, and match the decision to the Lab outcome and pinned UC6 XML. Regenerate the approved candidate from its measured parent chain and check both devices against the original reference. An archived decision authorizes no new activation.
