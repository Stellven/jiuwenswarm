# RSI-PREDICTION implementation plan

**TASK** [RSI-PREDICTION](../../docs/RSI-PREDICTION/TASK.md)
**Spec** [Acceptance](spec.md), r7
**Revision and date** r7, 2026-12-17
**Candidate** isolated M2 9062394c and #468 through #470 overlay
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


## B05 / V08 Full-matrix planning and preserved replay

The trusted Factory operations entry calls `python -B -m jiuwenswarm.factory.matrix_prediction` with a JSON request. Prepare computes an approval subject over the exact matrix policy, source/target/workload comparison, allowed option seals, campaign, ordered future boundaries and total new-job cap. Enroll records the operator grant and resolves the policy through Factory admission. Dispatch admits the real ready `combine_cdr` node, pins the matrix choices to the task and calls the ordinary host-direct path. The CC and Python scheduler use the same native ranking seam. Source-backed choices use ordinary detached worktree composition; already-built approved Compute options supply sealed executable and source identity for downstream Lab binding.

The native funnel evaluates traits, tactic and memory checks before learned ranking. Profile priority, diversity and budget still apply. Each feature row uses dimension-specific categorical seals and numeric launch-time fields. The matrix-specific batch adapters and feature schema have a separate versioned pin. Existing #470 single-choice source files and policy pins are unchanged. The paired chronological comparison uses prior passing receipts, only approved methods and the retained incumbent comparison rule. Matrix throughput forecasts and acquisition values are separate. Every boundary receipt retains the selected IDs and the corresponding choice IDs under the native ordering.

V08 uses one 2 × 2 × 2 fixture with an eligible anchor and a tactic-blocked tuple. Run the CC and Factory host path with the same candidate menu and compare selections, native and learned receipt IDs and detached Compose output. Retain a passing anchor and release only the one new challenger before opening the next approved boundary. Mutate the approved pack or comparison workload to check rejection. Replay the original L7 and L9 campaigns read-only with the preserved pinned legacy model bytes. Reproduce Run 6 and Q2_K pick 9 against the original archive digests.

## B06 / V09 RSI-authored prediction CCs

Interpret bounded numeric CC Factory expressions over approved model outputs and passing training statistics. Fit each named forecast once for the eligible menu. A bounded worker checks cold and repeated fitted choices and matched Additive and challenger trajectories over a reserved chronological suffix. Label replay developmental. Recheck provenance, adapter runtime and deterministic results at enrollment. A frozen policy runs without access to RSI.

V09 uses tests/factory/test_matrix_discovery.py with a synthetic sealed matrix, changed suffix, forged candidate, invalid programs, private SQLite store and fixture grants. Check the stdin discovery boundary, admission refusal, full-menu scores, retained anchor and exact retry. Recheck native matrix planning.

### Native author and trial inputs

The trusted operations caller runs `python -B -m jiuwenswarm.factory.matrix_discovery` with a JSON object on stdin. Both actions require `prediction_context` with native case, campaign, seed (default zero) and chronological matrix history. The caller authenticates Lab receipts. Prepare needs 5 to 128 rows. Reserve the final third rounded down, clamped to two through eight rows. Require three passing rows before that split. Send only the returned brief to the author. The brief shows at most four chronological forecast errors and the numeric grammar.

Qualify repeats the original context with `action=qualify`, `brief_sha256`, `author_sha256` and `definition`. The author supplies a hypothesis, HTTPS source citation with revision and license, and a forecast expression. The CC Factory interpreter accepts only addition, subtraction, multiplication, division, minimum and maximum over numeric constants, Additive and quadratic ridge forecasts, passing training count, minimum, mean and maximum speed. The expression requires a model forecast, at most 31 nodes and depth six. The source is attribution metadata. The evaluator neither retrieves it nor confirms license or authorship. The enclosing RSI invocation record authenticates the author digest.

Both replay arms start on identical prefix observations. Each can choose half of the reserved suffix, rounded down. Compare best parity-passing throughput at that budget. Both methods see only their own successive releases. The comparison retains the incumbent because there is no separately reserved campaign. A technical success returns `qualified_for_isolated_trial` and a sealed candidate. Insufficient observations return `insufficient_evidence`. Invalid input or a failed technical check returns `rejected`. Environment and worker errors return `error`. Both error statuses exit nonzero.

The native qualification CLI accepts `prediction_cc` in `--actions` by explicit opt-in. To prepare a future isolated test, give `operations/qualify_matrix.py` the candidate field alone via `--generated-candidate` with the same case, seed and starting receipt prefix in a new campaign. The CLI prepares only. The trusted enrollment caller must authenticate the operator and supply their approval ID, operator ID and exact subject digest. Factory replays the screen before recording inactive admission and activation at the approved start. Selecting without that record fails. A separate matrix approval is necessary because controller bytes changed. Existing engine-only policy files retain their historical pins.


For a native baseline, run the same preparation with `--stock-only`. The enrolled `methods` is `["stock"]`. Stock supplies native ranking with no statistical scores. An ordinary Factory `combine_cdr` dispatch retains native eligibility, forecasts, profile priorities, anchor and diversity. The same subject catalog and authenticated history can prepare the regular Additive policy with the original CLI defaults.

To test whether an authored policy earns replacement on a future boundary, use `--generated-candidate <file> --compare-generated`. This keeps Additive as the declared incumbent and includes the generated program and Stock in the exact isolated approval. The generated program must clear the existing two-to-three-fold rule: at least 0.02 mean symmetric relative absolute error gain and a win on a majority of folds. If the incumbent cannot supply the comparison, the generated program cannot become the fallback. Existing generated-only trial callers retain their previously requested preparation when `--compare-generated` is omitted. The prepare and selection checks are separate from live parity and throughput verification.

### Stock-first study continuation after prediction screening

The standard qualification dispatch records the author reservation before model invocation against the active study grant and released-history digest. The host accepts the typed completed screen result from the bounded evaluator. The continued case cites the immutable result and original measured report. It temporarily withdraws prediction authoring from that decision and keeps the remaining approved acquisitions available. A separate fresh history may support another bounded attempt. The same evaluator and human activation controls govern every candidate. Check that the standard dispatch returns the exact rejection once, preserves the incumbent and uses zero physical slots. Check retries with changed enrollment and unchanged history. Also verify that a changed brief fails outside the completed negative-screen path.
