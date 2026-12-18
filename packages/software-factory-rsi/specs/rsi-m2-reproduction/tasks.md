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
