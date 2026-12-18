# Verification

| Acceptance | Evidence |
| --- | --- |
| 1 | `integrations/m2/assess.test.mjs` and `adapter.test.mjs` exercise throughput, latency, sampled memory, existing TTFT mappings, and rejected comparisons. `test_reproduction_host.py` exercises two different primary metrics through the same CLI and HTTP Lab Manager. |
| 2 | `reproduction.test.mjs` exercises the lost acknowledgement, authoritative absence, ambiguous outcomes, reserved costs and late evidence. `test_reproduction_bridge.py` exercises concurrent same-key native sends and interrupted delivery. |
| 3 | `test_reproduction_host.py` submits a decode request, stops the controller, posts a report while it is offline, restarts the controller and observer, and recovers the same assessment after another restart. A TTFT reproduction with a failed decode guard keeps the opportunity closed. |
| 4 | The CLI fixture checks native Lab messages, budget, observer report count, durable evidence and status. The adapter tests cover exclusion of diagnostic runs. The deployment overlay and observer entry point use their existing read-only setup. |

From the package root run `node --test rsi/tests/*.test.js integrations/m2/*.test.mjs` and `node scripts/verify-policy.mjs`. On Linux with M2 Python dependencies installed and Node 24 on PATH, run `python -B -m unittest discover -s integrations/m2 -p "test_*.py" -v`.

The local review build passed 133 Node tests and all 15 Linux integration tests. The manifest verified 32 policy and skill files. The Linux tests used authenticated loopback HTTP, native Factory and Lab Manager writers, a Lab agent and separate controller and observer processes.

For installation acceptance, use the documented [producer command](../../integrations/m2/reproduction.md) with the real Spark, deployed benchmark, and approved package and human budget. Stop RSI after the Lab accepts the request. Allow the Spark to finish while RSI is offline. Restart using its frozen key, verify one native request and execution, and resolve the report digest, guard results, budget charge and final assessment. Fixture timings are synthetic; installation verification requires the returned Spark measurements.


## AC 5 • Bluezone engine handoff (#239)

### Isolated M2 verification, December 16, 2026

Tested the split implementation on M2 `ea39dde5` with Python 3.12 and Node 24 on Bluezone. The retained Granite Level 10 delivery came from the full campaign with the PC's Codex. The split checkout served the RSI and Factory Cockpits on loopback using the campaign's private launch utilities and copies of the Factory and controller stores. The observer source pointed only at the copy. No new engine, diagnosis, model charge or shared service change was needed for the readback.

`test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry` passed. Set `BLUEZONE_LIVE=1`, `BLUEZONE_COCKPIT_URL` to the isolated Factory Cockpit, `BLUEZONE_RSI_NOT_BEFORE` to the recorded campaign start `2026-12-16T22:05:44.134Z`, and all seven `BLUEZONE_RSI_*` selectors to the handoff values. The live test requires an eligible delivery within its 24-hour window. Future runs require a fresh delivery. The test resolved the following evidence from the snapshot and Lab detail.

The case, run, package, release, request, engine, report, receipt and proposal identifiers remain in the private evidence store.

| Verification artifact | SHA-256 |
| --- | --- |
| Split checkout UC6 JUnit | `14bd12f53bf3372a6914e9eb2a5372fe23e6bd6f30cac9b104781a3b320fd113` |

This Level 10 candidate failed output parity. RSI received the result and proposed a next step. UC6 verifies evidence handling independently of engine acceptance.

From the repository root in Bash, ran the following checks with web lookup disabled. The connected fixture used an isolated network namespace to keep its loopback listener private.

```sh
p=packages/software-factory-rsi
node --test $p/operations/{engine-improvement,report-decision,report-handoff,case-diagnosis-tools,deepagent-diagnosis,lab-diagnosis}.test.mjs
python -B -m pytest -q tests/factory/test_bluezone_user_case_e2e.py -k 'uc6 and not test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry'
python -B -m pytest -q tests/factory/test_cockpit_tailnet_server.py tests/factory/test_lab_manager_e2e_issues.py $p/integrations/m2/test_report_handoff.py
python -B -m pytest -q -o junit_family=xunit1 --junitxml "$HOME/uc6.xml" tests/factory/test_bluezone_user_case_e2e.py::test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry
```

The full offline run of `node --test packages/software-factory-rsi/operations/*.test.mjs` passed 59 tests with one skip. The targeted suites passed 20 Node tests, 19 UC6 fixture and rejection tests, 38 Python integration tests and the live UC6 readback. The opt-in model comparison and Chromium build test skipped. The connected fixture uses a simulated worker and model. Live throughput comes from the campaign records below.

### What this handoff enabled in Granite Level 7

On the full isolated campaign based on `ffbeda61`, all 30 managed waves passed UC6 and output parity. Wave 14 (case wave 68) reached **849.22 tok/s** on the repeated standard client stream and **380.85 tok/s** on first-seen prompts. The Additive predictor selected a hybrid runtime configuration with flash attention, ngram-mod lookup 32, batch 8 and minimum draft length 4. The standard run accepted 1,326 of 1,326 drafted tokens. The two per-GPU rechecks of this recipe measured 831.60 and 777.53 tok/s (mean 804.57). These are historical measurements of the full Factory and Lab loop. The handoff alone does not establish a performance gain.

The private Level 7 archive contains `waves.csv`, `verified-replay.json` and `dual-winner.json`. The winning wave has Manager report SHA-256 `1dd9f42df6d320bfeb1b9f149cf6d7f106fc6016fe3c30f32b13282363d097ee` and UC6 JUnit SHA-256 `b3532c1dbf089f0a815ea8362d1e54ec584fd35ff42becdfd07424a79d133040`.

## AC 6 and 7 • Isolated integrated M2 qualification
The private evidence store retains the original request, approval and provider identifiers. This public record uses request numbers and artifact digests to identify the measurements.

Qualification began on M2 `ff5d4c88bcd208dfa940a474e8b015a7003afea8` with PR #468, #469 and #470 combined in tree `e119077ac1d1614128ec0eb7c5bacf41afa038ff`. M2 advanced to `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06` during qualification. Its eight frontend and UX-test paths were disjoint from all three PRs and the candidate changes. The isolated branch fast-forwarded to this latest M2 commit. Its combined base tree is `7bae14c593e0be8ee5082bdf8718b1eda5ba46d9`. The private Bluezone enrollment binds two distinct engine builds, two independently checked GGUF packs, six runtime recipes and four comparable historical observations. The private Matrix admission store recorded human approval for both job slots for revision `412547ea3084daac4e0c9eeea4cbe97e7cc8f9e4e0f53586b0af6bf3b8fb4659`. That approval was issued against the staging bundle. The final byte comparison found six superseded predictor files in that bundle. Restoring the original PR #470 bytes produced final revision `94de7f4e90fa5128178f982462d5c36f225ed41c6fee6e03558fbbd58a34dc45`. The historical grant stays on the staging revision. The operator authorized the corrected subject for the same two unspent jobs. Native enrollment recorded the replacement approval with zero opened boundaries in the original and final policy stores. The controller and its unresolved accounting record remain the same. All four prior observations, 24 hardware options, two-job ceiling and original controller case were retained. The final candidate reproduces the different native and learned Factory manifests in separate read-only verification.

The actual HTTP Factory Cockpit returned 200 and reported both Lab and `rsi_cockpit_http` live. The real observer verified a read-only Factory mount. The registered UC6 fixtures passed 19 selected checks. Twelve operations test files passed 34 checks with one opt-in model comparison skipped under Node 24 and the private Factory Python SDK.

The first Jiuwen attempt exceeded the pre-provider wire-size bound and settled at zero calls. A subsequent PC request failed without a usage receipt. The controller blocked further calls with both Lab slots unused. A later availability check succeeded without issuing an inference request. The exact cause of the failed request remains unknown. The operator subsequently retired the full historical allowance and authorized a separate study on the same controller. The missing usage remains unknown. The regression in `operations/qualification-wave.test.mjs` covers recovery from an unresolved intent. See the AC7 retirement checks below.

## AC 8 • Isolated candidate trials, December 17, 2026

The local `codex/rsi-autonomy` checkout uses M2 `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06` with a copy of the unpublished integration candidate above. The changed files below identify the case handoff. See [prediction V09](../rsi-prediction/tasks.md) and [Planner AC6](../rsi-planner-admission/tasks.md) for the corresponding owner implementations. Earlier measured results belong to their original candidates.

Ran from the repository root on Ubuntu 24.04 under WSL with Node 24.21.0 and Python 3.12.3.

```bash
export PATH="$HOME/.nvm/versions/node/v24.21.0/bin:$HOME/.cache/bluezone-239-runtime/bin:/usr/local/bin:/usr/bin:/bin"
export PYTHONDONTWRITEBYTECODE=1 RSI_MANAGED_PYTHON="$HOME/.cache/bluezone-239-runtime/bin/python"
node --test --test-reporter=spec packages/software-factory-rsi/operations/{prediction-trial,planner-owner-trial,capability-strategy,qualification-wave,orchestrator,deepagent-diagnosis,engine-improvement,case-diagnosis-tools,component-diagnosis,planner-improvements,engine-planning,planner-activity,live-prediction,prediction-wave,allowance}.test.mjs
export OPENBLAS_NUM_THREADS=1
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_matrix_discovery.py tests/factory/test_matrix_prediction.py::MatrixPredictionTest::test_standard_cdr_selection_and_scheduler_planner tests/factory/test_prediction_discovery.py tests/factory/test_prediction_replay.py
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short --noconftest tests/factory/test_rsi_planner_trial.py
```

The operations run passed 42 tests and skipped the opt-in live model comparison. All nine Scheduler and replay checks and all four Planner comparisons passed. The connected synthetic 2 × 2 × 2 selection test supplied five observations. The author saw the first three and the evaluator reserved two. A simulated provider response passed the native Python screen. The next enrollment had a different approval subject. The supervisor resolved the stored review, rejected a substituted reference and exposed no candidate in public status. No Lab reservation or admissions database was created by the trial. A missing provider receipt blocked a retry and a repeated completed request spent once. Selected forecast feedback excluded other choices and omitted the error when parity failed.

The Planner fixture applied a real Git diff to a private compiler copy. Provider replies and graph evaluations were simulated. The local runtime lacked OpenJiuwen, bubblewrap and Java. Live authoring, independent source citation verification, sandboxed TLC, operator activation of this revision, fresh Granite waves and UC6 on Bluezone remain open. No change was made to the outstanding PC invocation or the two existing Lab slots.

| Package path | SHA-256 |
| --- | --- |
| `operations/engine-improvement-guide.mjs` | `826e4200093a016aac3aa1a683ab0c713133ba3a7317c3b04d5d38fdbdacb45c` |
| `operations/engine-improvement.mjs` | `d8eb2faceed32342caec38c12ba58393b3a99f821b28f118a6703070c899573c` |
| `operations/capability-strategy.mjs` | `8aefdb966eae50aa97c0880fc3648ae092b3e1f9aeba15e620e3f0d7ff3f288c` |
| `operations/provider-journal.mjs` | `1df88e6c79c92d3789a16def79f75640b0c918ca3649957aa1505a9822da90d4` |
| `operations/trial-model.mjs` | `d65bbd7aed194e37f6941c879af65ffd4f1da7ebee9907c98fea9a0c7bbec095` |
| `operations/qualification-wave.mjs` | `c409cc5d63bb8ff2b0d29d557c5db1a9d1449a0b7777abc2e681ff7defad733a` |
| `operations/qualify-engine.mjs` | `05f42cd28242924f04c4712cc1764e451be9237938912b317031aae66de024de` |
| `integrations/diagnosis/deepagent.mjs` | `41266c31dcfa9b45d8f3ce10d9411746e942a6c421e647cce2d4441aadc57d34` |
| `integrations/diagnosis/deepagent_worker.py` | `b471161c7eaca26ce24e6dbd91cacd3e43e21c57c2637dd688d5fb0a2f4f1a29` |
| `operations/prediction-trial.test.mjs` | `2c08e6d61fefaa18d11447623032ec58e44c64bb43393b56dc0d37bc1fc4a9cf` |

### AC7 exact retirement and successor grant

On the private granite-stock-to-prediction checkout, the controller and operations suites ran with Node 24. The focused journal fixture exercised the operator retirement, an exact 24-hour successor on the same store, mismatched scopes, restart, rejected receipt substitution, late actual usage on the historical grant and a subsequent blocked unknown. Twenty selected model-accounting, orchestrator, case-thread, case-diagnosis-tools and qualification-wave tests passed. This fixture did not change the live controller, execute a model call or reserve a Lab job.


### Performance study phase and reservation checks

The isolated `granite-stock-to-prediction` checkout passed eight focused Node checks with one Python-backed author fixture skipped in the Windows run:

```sh
node --test packages/software-factory-rsi/operations/qualification-wave.test.mjs packages/software-factory-rsi/operations/fixed-control.test.mjs packages/software-factory-rsi/operations/prediction-trial.test.mjs
```

The test journal kept prediction authoring and enrolled source and capability actions gated through two fixed references and two Stock selections. A release linked to a different enrollment did not advance the phase. The next observation after the fourth reservation advertises the later actions, while the live guard remains restricted until the fourth release. Two search enrollments share a 12-job cap. Repeated job IDs consume one slot, and four confirmation slots remain under the combined 16-job limit. Fixed-control readback and provider-recovery fixtures also passed. An unresolved model invocation blocked the physical path before it reached the Factory CLI. This check made no external model request and issued no Lab job.

### Isolated Granite stock-to-prediction study

The private Bluezone checkout uses M2 `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06`. The standard `operations/qualify-engine.mjs` supervisor enrolled the stock-only policy. Both the Factory and Lab Manager returned same-case QA receipts. The journal records a daemon restart with Factory QA still pending and the matched durable reply after restart.

On the same RTX 4080 SUPER, the historical Q4_K_M reference reached 832.23 and 810.77 client-stream tokens/s after warmup. The corresponding unprimed runs reached 383.07 and 381.30. The standard Factory then ranked the admitted combinations of two engine builds, two weight packs and six runtime recipes. The first two autonomous stock waves physically ran Level 10 with Q2_K and runtime recipes 2 and 3. They measured 958.44 and 954.41 repeated tokens/s. All four jobs passed parity, stability and `test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry`. The Q2 measurements belong to a separate data comparison from the Q4 throughput target.

The private evidence store retains the immutable Factory decisions, native Lab reports, samples, UC6 JUnit digests and itemized provider receipts for requests 1 through 4.

Jiuwen selected prediction-CC creation after reading the full frozen Factory menu. The native author produced correction `37d346dd8784b35c3eb56f5b77a2ba297c2a33f00830f89e24d224ca4b324dd5`, which adds 23.88614776816265 tokens/s to Additive. The developmental selection replay tied at a gain of zero. The operator approved its isolated future trial and deterministic Q4 confirmations. The Factory admitted the approved adaptive controller at `f8482a84bf5fe0d81eb777e914fde2ef24255e33c0f99ada468696c54062897b` and the RSI controller transferred the existing allowance to the approved enrollment.

The first statistical boundary retained Additive after its challenger won three folds with a mean error improvement of 0.01889145 against the recorded 0.02 minimum. The default proposed Level 10/Q2/runtime-5. The statistical policy physically dispatched Level 10/Q2/stock. One Lab request terminated before build or measurement because its case wave number was already in use. The separately counted retry used the same frozen Factory decision and candidate and a fresh physical wave. It measured 950.496 repeated and 505.319 first-seen tokens/s, passed parity and stability, and passed live UC6 for report `b1acb8c38644abe9ac9ed8900ba0ba29f7181686e3fc275c243cb4e3b8b124a6`. The Q2 native alternative did not receive a matched physical job at this boundary. The isolated qualification, fixed-control and controller regression slice reported 23 passing tests for the admission recovery and budget guards.

The adaptive ranker selected Jiuwen's generated method at search requests 11 and 12. The first selection ran Level 7/Q2/stock at 983.281610 repeated and 507.279483 first-seen tokens/s. The second ran Level 7/Q2/runtime-3 at 956.215540 repeated and 507.318068 first-seen tokens/s. The native default proposed Level 10/Q4/runtime-2 at both frozen boundaries. Each chosen Q2 job passed its native correctness checks and live UC6. The generated method changes Additive's calibration by a constant. These dispatches establish a different choice from the default, while the comparison with Additive retains the same ordering.

After the twelve search requests the operator amended the four remaining jobs to a same-pack Q2 comparison. The native controller sealed the updated enrollment. Default, generated, generated and default repeats measured 965.584429, 969.775201, 963.301013 and 956.336087 tokens/s. Their respective arm means were 960.960258 and 966.538107, a difference of 5.577849 tokens/s (0.580445%). The native Lab envelope, token samples and UC6 JUnit files verify all four repeats. The frozen 16-request study recorded 15 measured UC6 releases and one authenticated premeasurement failure. Its 62 provider calls across 52 logical attempts reconciled to 1,392,383 tokens. `study-final-results.json` SHA-256 is `451ba2051c46e253518d1978af6306512563ebae0cf4b73fe65974a2a6baaf8c`.

Two logical Factory QA attempts failed while loading the same Windows-encoded policy instruction. Their intact controller journal and dedicated PC trace show zero provider wires. A disconnected reproduction with the exact retained input identified byte 0x92 at offset 730. The corrected UTF-8 bytes preserved the text. After the standard worker loaded the corrected resource, Factory QA answered the existing wait and the supervisor released its report. The original historical failed provider wire still has unknown usage under its retired allowance.

The operator approved a further Q2-only RSI round and an additional 500,000 tokens if needed. The native controller retained the existing grant, spent balance and expiry, with a total ceiling of 2,000,000. The separately bounded continuation carries the original results, both confirmed Q2 arms and their CPU/CUDA measurements into the next enrollment. It admits up to four additional physical requests, including independent verification if a new passing Q2 result reaches 1,000 tokens/s.

The standard Factory retained Additive on the three remaining untried Q2 configurations. Requests 17 through 19 dispatched Level 7 with runtime recipes 6, 4 and 5. They measured 950.995344, 970.962792 and 953.823109 repeated tokens/s on the same GPU and four workloads. All three passed parity, stability and Cockpit UC6. The earlier Q2 high of 983.281610 remains the largest single measurement. The continuation exhausted its admissible menu with three of four slots used. No configuration met the threshold for a confirmation run.

Jiuwen requested Factory and Lab QA and inspected the measured engine source. The standard source owner matched the report to the parent tree and returned four candidate locations for the standalone CUDA MUL_MAT operation at shape `[1536,1,1,1]`. The timer recorded aggregate operation and shape. The resolved kernel and launch parameters remain unknown. Source inspection produced no qualified engine child for activation. Jiuwen retained Additive after a selector replay with mean error improvement 0.0074733 against the 0.02 minimum. The controller returned `optimization_menu_exhausted`.

Across both stages, 19 physical requests yielded 18 measured UC6 releases and one recorded premeasurement failure. The operator's PC receipts independently matched all 81 provider calls across 68 settled logical invocations. Total charged usage was 1,930,549 of 2,000,000 tokens, with 1,880,769 input, 49,780 output and 379,008 cached tokens included in input. The sealed `optimization-final-results.json` SHA-256 is `eed6dd3e1c4c9d80e88cec189348971fe532a62c51fdfe2d47981cd5f6cfb7d6`. The native proof bundle SHA-256 is `8081089fb4678f803ef10191fece0770b46ad5ed81236bb1b78340e55ab8a746` and the executed source bundle SHA-256 is `6dbd41c6a4c32dae61c6d19e381834a24c913609b9adb186bcc3569eee46a7b2`.

### Single-result Q2 continuation, December 18

The operator authorized three new search requests and a 300,000-token increase through 21:16:40 UTC. The same controller raised the original ceiling to 2,300,000 with 1,930,549 already charged. The study carried forward 19 physical reservations and 16 distinct released observations. The existing predictor ranked two builds and the same Q2 pack with eight new runtime recipes added to the original six. The operator's condition for one isolated paired Lab run is a correct, stable result strictly above 1,000 tokens/s. The original four workloads, warmup and two timed repetitions per workload still define the result.

The isolated supervisor ran `operations/qualify-engine.mjs` on Bluezone with the transferred scope. Jiuwen requested prediction at all three boundaries. The adaptive portfolio retained Additive, with 16, 17 and 18 prior observations respectively. The native Factory selected Level 10 for all three jobs. The lookup length of 24 measured 963.166310 tokens/s, the minimum draft length of 3 measured 951.386492, and the CUDA graph optimization setting measured 943.273715. The physical selections at the first and third boundaries differed from the default scheduler's recorded choices. The single-job results passed exact Q2 output parity, repeat stability and UC6. Independent replay of the native client inter-token intervals reproduced each four-workload score. The registered threshold was missed on all three jobs, so the paired Lab run was ineligible.

The 29 connected Node tests and 15 focused Python checks passed. All four new provider calls reconciled to 95,206 input and 2,719 output tokens, with zero cached input. Study totals reached 22 physical requests, 21 native releases and 2,028,474 charged tokens with 271,526 left. The four new PC receipts and 81 earlier receipts matched the journal. The dedicated supervisor, Lab services, QA receiver and PC relay exited. At the existing private evidence path, `threshold-final-results.json` has SHA-256 `14cc1fecf4fef8658ddf43043f8909dfc1e705da13a63f436f6eb31333829b56`, `native-threshold-job-proofs.zip` has SHA-256 `0df799864de0e4c5ddd8110e60fc400a4ed7dae3ed5db00183b8435de819e0d5` and `threshold-final-source.zip` has SHA-256 `ab83585589aaa2ffab4ef4d71bb2fd799e3c2c3b91c3b6fb79541ed0e9f36c53`.

### AC6 and AC7 · Continuing the approved Q2 search, December 18

The operator approved up to six more searches and 300,000 additional tokens on the existing grant. The original expiry remained 21:16:40 UTC. The isolated controller transferred the unchanged predictor, original confirmation, six prior optimization reservations and all 19 prior model observations to the new enrollment. The retained 2 × 1 × 14 menu had 13 untried entries. An empty axes list preserved both builds, the Q2 pack, all runtime choices and the same reference.

On the isolated Bluezone checkout, used `operations/study-allowance.mjs`, `operations/prepare-study-optimization.mjs`, native matrix prepare and enroll, `operations/orchestrator.mjs transfer-study-scope` and the standard `operations/qualify-engine.mjs` supervisor. Jiuwen selected prediction. The adaptive controller retained Additive for all six dispatches, with 19 through 24 prior observations. Each physical choice differed from the native default. The four Tier 2 workloads ran on the original leased RTX 4080 SUPER. Replaying the client intervals reproduced every score. All six passed parity, stability and UC6.

| Request | Build | Runtime change | Repeated tok/s | First-seen tok/s |
| --- | --- | --- | ---: | ---: |
| 23 | Level 10 | Default polling | 648.926 | 338.729 |
| 24 | Level 7 | Route normalization | 665.337 | 327.257 |
| 25 | Level 7 | Minimum draft 3 | 640.317 | 320.604 |
| 26 | Level 10 | Route normalization | 940.956 | 509.478 |
| 27 | Level 10 | Residual | 946.752 | 503.208 |
| 28 | Level 10 | Batch threads 1 | 965.621 | 504.859 |

After request 23, a repeated attachment lookup after Factory QA pointed to an already consumed investigation. A supervised pause and a fix in the private controller restored one decision using the retained evidence and QA thread. The supervisor resumed without repeating the physical request. For requests 23 and 28 Factory QA supplied no verified citation for the requested separate execution receipt. The frozen selections, native Lab envelopes, client samples and UC6 evidence independently matched.

The first three measurements coincided with high CPU contention. After delivery 25, the operator session paused the supervisor until sampled host use eased from about 90% to 4.7%. It resumed on the same delivery. The last three choices used different recipes, so there is no controlled estimate of host impact. No result triggered the conditional paired validation.

All 15 provider calls from 13 new logical invocations matched PC receipts. The round consumed 349,691 input tokens including 48,384 cached, and 9,189 output tokens. The study finished at 2,387,354 of 2,600,000 tokens, 100 provider receipts and 28 charged Lab requests. The private supervisor, Lab and QA services and PC relay exited. The PC stop command initially parsed its timestamp as a date and skipped the stop signal. A second identity check preserved the timestamp string, signaled the correct relay and verified its exit. The evidence directory contains the following matching PC and Bluezone digests.

- `continuation-final-results.json` SHA-256 `1173116dc83fdf9f4ca00ff8fcc05aa12ba33314168eac19c559008cb6cb0754`
- `native-continuation-job-proofs.zip` SHA-256 `83e2d54612b1cac90037d9fa2731445ed8710a4329163c21245a84ce71ab1043`
- `continuation-final-source.zip` SHA-256 `69e790558014f4db6c03094904be117c873d5c8d3187bdf9d8b80e16a1bd930c`

On Windows with Node 24.22.3, the following final focused command passed 60 checks with no skips from the private checkout root.

```powershell
$p='packages/software-factory-rsi'
node --test --test-reporter=spec "$p/operations/prepare-study-optimization.test.mjs" "$p/operations/qualification-wave.test.mjs" "$p/operations/performance-study-brief.test.mjs" "$p/operations/allowance.test.mjs" "$p/rsi/tests/controller.test.js" "$p/rsi/tests/model-accounting.test.js" "$p/operations/native-evidence-retrieval.test.mjs" "$p/operations/case-diagnosis-tools.test.mjs" "$p/operations/orchestrator.test.mjs"
```

### AC6. Cockpit receipt correlation, December 18, 2026

Using WSL Ubuntu 24.04, Python 3.12.3 and Node 24.21.0, run each command separately on `104d3ff3e008c23aceb9bd80c342330e6da84026` to isolate the Lab endpoint settings.

```sh
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_lab_report_receipts.py tests/factory/test_lab_report_context.py
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_cockpit_delivery_origin.py tests/factory/test_cockpit_tailnet_server.py tests/factory/test_cockpit_benchmark_provenance.py -k 'not built_spa and not built_cockpit'
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_factory_cockpit_http.py -k 'not test_web_channel_app_mounts_cockpit_routes'
python -B -m pytest -p no:cacheprovider -o addopts= -q --tb=short tests/factory/test_bluezone_user_case_e2e.py -k 'uc6 and not test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry'
```

The 57 Lab, 62 Cockpit, 10 HTTP and 19 offline UC6 checks passed. The four new regressions failed on the original merged M2 code at `ab0e863f309f59bc12393eced720690cd496e14e`. Cockpit now rejects mismatched Manager pins in both views and restores legacy SQLite receipt digests from valid keys. The separate web application mount test lacks OpenJiuwen in this environment on both M2 and the candidate. No live Lab or browser runs were part of these commands.
