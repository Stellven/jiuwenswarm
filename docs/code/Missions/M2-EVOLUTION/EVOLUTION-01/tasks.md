# Work and evidence

| Acceptance | Block and check | Status | Evidence |
| --- | --- | --- | --- |
| AC-001 | B01 / V01 | Seed and paired promotions in Runs 5.47 and 5.48 verified | `evolution10-phase1/seed-verification.json` and per-round `results.json` |
| AC-002 | B02 / V02, V03 | CUDA profiles and exact checkpoint verification measured. Fast batched verification changed greedy tokens. | `op_profile_sm89.json`, `evolution10-phase1/spec-v2/parity.json`, `evolution10-phase1/champion/preflight-parity.json`, and `run5-47-evolver/results.json` |
| AC-003 | B03 / V04 | All four bundles sealed and tested. Four broader MiMo failures also reproduced on the M2 base. | `evolution10-phase1/pytest.log` and `evolution10-phase1/pytest-m2-baseline.log` |
| AC-004 | B04 / V05 | Ten rounds finished with 140 distinct CUDA libraries and 1,120 deliveries | `evolution10_status.md` and `run5-40-evolver/` through `run5-49-evolver/` |
| AC-005 | B04 / V06 | All ten waves visible in the main Cockpit. Final frontier passed exact parity for all four workloads on both GPUs. | Per-round `cockpit-receipt.json`, `run5-49-evolver/results.json` and the certification table in `evolution10_status.md` |

## Stage A evidence

| Acceptance | Result |
| --- | --- |
| AC-003 | The Stage A branch candidate passed the requested pytest command in the project Python 3.12 virtual environment with 41 passed, zero failed, and zero skipped. The capsules were executed through sealed native CCv2 entrypoints, and both rosters and the no-static-patch rule were checked. |
| AC-005 | The writable Cockpit subprocess fixture published two waves, carried the previous winner forward, and served the resulting leaderboard through the snapshot and artifact routes. The Bluezone CLI target grounded successfully. These were integration fixtures and compiler checks. |
| AC-005 live qualification | Preflight found both RTX 4080 SUPER cards and the profile, model, stock binary and CUDA toolkit. This shell lacked a configured Factory model endpoint. The full live AI build and GPU certification campaign was not run. |

## Stage A adversarial review

| Acceptance | Check and observed result |
| --- | --- |
| AC-003, AC-005 | Against M2 `7e8100b5b` and the hardening of `44e7272eb`, the project Python 3.12 environment ran `python -m pytest -o addopts="" -q tests/factory/{test_cockpit_tailnet_server,test_factory_cockpit_http,test_cc_roster_bluezone,test_evolution_capsules,test_roofline_and_draft_spec_ccs}.py`. All 44 passed with zero skips. The additional `test_cockpit_delivery_origin.py` file passed all six checks. |
| AC-005 | A temporary Git source bundle built a C fixture through the Bubblewrap Lab worker. An isolated loopback fixture exercised completion and streaming timings. An NVIDIA query inside the sandbox saw the one mounted card. These checks used fixtures and device discovery. |
| AC-005 live qualification | The shell had neither `FACTORY_AGENT_OPENAI_BASE_URL` nor `FACTORY_GPU_LOCK_DIR`. A live model-driven CUDA campaign remains unverified. |

## GitHub #276

| Acceptance | Verification and observed result |
| --- | --- |
| AC-005 / V06 | On `fix/276-cockpit-studio-clean`, the M2 Python 3.12 virtual environment ran `pytest -o addopts="" -v tests/factory/{test_cockpit_tailnet_server,test_factory_cockpit_http,test_cockpit_delivery_origin,test_production_studio}.py` with `COCKPIT_TEST_BUILT_SPA=1` and the host Java 21 and TLC tools. All 37 passed. The initial Chromium run reproduced the Tasks landing and disconnect banner. A second regression reproduced HTTP 405 for Single Wave. On the fixed bundle, the browser rendered a fixture wave's throughput and the Roofline, made zero gateway requests or WebSocket connections, and submitted both prompt modes to the isolated Cockpit controller. Fixture submissions did not exercise live GPUs. |
| AC-005 / V06 | Node 22 ran `npm ci`, `npm run build` and the five Cockpit JavaScript suites. The build succeeded and all 21 checks passed. A read-only check against the active Unix socket confirmed Planner listing was available and legacy template launch was disabled. The live Cockpit snapshot exposed 32 waves and 16 benchmark measurements before deployment. Neither service was restarted. |

## Issue #275

| Acceptance | Check and observed result |
| --- | --- |
| AC-005 compiler admission | `/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v tests/factory/test_bluezone_user_case_e2e.py` on Python 3.12.16. Six passed and three live-only cases skipped. The stock and both winner cases use deterministic semantic replies and run actual grounding, assembly, all 16 checks and Planner admission. Each froze a digest-matched contract with zero findings. |
| AC-005 live qualification | With `BLUEZONE_LIVE=1`, seven cases passed and two failed. Cockpit displayed the connection banner and Studio reported `launch_enabled=false` on both the candidate and the base `60acf44b8`. The live checks did not submit a model-driven campaign. |
| AC-005 connected checks | The related Factory suites ran with `-o asyncio_mode=auto`, Java 17, TLC and pypdf in an isolated test environment. Across those suites, 683 passed and seven failed. Each failing test also failed on `60acf44b8`. All four runtime compiler verification drives passed. The formal pipeline model reproduced its existing `DeliveryObligationConsistent` counterexample on both revisions. |

## Issue #248

| Acceptance | Verification and observed result |
| --- | --- |
| AC-005 / managed wave planning | On M2 `36b189065`, the `compiles_batches` selection in `tests/factory/test_bluezone_user_case_e2e.py` failed three budget cases and passed the single-lane control. With the fix, all four passed under Python 3.12.16. The fixture drives `execute_wave` through compiler, Planner and Scheduler test doubles and uses the real built-in capsule catalog. The 128-delivery request reached those boundaries as 32 batches of four. |
| AC-005 / Scheduler proof evidence | The retained `crun-d010ed02d399` receipts show Planner `plan-20261214T175618Z-888bef` rejected the 16-delivery graph budget and `plan-20261214T181402Z-c9b99c` timed out after 300 seconds on its seven-lane safety proof. Replaying the frozen node contracts from `plan-20261214T182452Z-af3008` with Java 17 and TLC matched the four-lane receipt at 521,299 distinct safety states and 262,156 distinct delivery states. Both checks passed. The offline integration used fixture dispatch and did not exercise lab delivery or GPU promotion. |
| AC-005 / managed batch recovery | With Python 3.12.16, the new `managed_batch_recovery` cases in `tests/factory/test_bluezone_user_case_e2e.py` produced 12 failures and six passes on `eb46e7e1b`. The full file passed 28 checks on the follow-up and skipped three live checks. The fixture retained four trees after a late Planner failure, failed explicitly with zero candidates, and admitted eight trees within a nine-candidate budget after typed TLC timeouts at sizes four, two and one. The existing Lab measured fixture stock once per GPU per tier. The separate real TLC, delivery, profiling and Scheduler handoff selections passed 57 checks. The sandbox required an asyncio polling selector for local thread wakeups. These checks used no live model or GPU. |
