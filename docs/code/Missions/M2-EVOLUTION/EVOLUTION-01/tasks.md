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
