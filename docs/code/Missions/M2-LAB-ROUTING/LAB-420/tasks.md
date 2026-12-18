# LAB-420 · Work and evidence

[Task](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-16

| Work | Acceptance | Verification |
| --- | --- | --- |
| Shared dispatch | AC2 | V1 passed. Two physical UUID file locks were held during a simulated build while the loopback Manager assigned two Spark workers. A third Spark job waited. A separate worker could neither claim the paired wave nor poll it with a Spark backend. |
| Native request | AC1, AC3 | V2 passed. Local and authenticated HTTP mailboxes returned the sealed package and native attachment. Changes to source, executable, native report, leaderboard or Tier 2 evidence failed verification. A lost response and interrupted dispatch commit each recovered one published report without repeating the measurements. |
| Cockpit integration | AC1, AC3 | V3 passed offline. The release window failure retained its reason. A parity mismatch on one GPU at either tier prevented promotion. Only qualified finalists reached the profiler. |

## Verification

The candidate uses M2 `582af0a1039ff1a17519ff3e1c4ebfbe7a7933f1` on Linux
aarch64 with Python 3.12.3, pytest 9.2.0 and Node 22.24.0. The two test steps
in [Factory CI](../../../../../.github/workflows/factory-ci.yml) ran locally in
separate environments with the workflow dependencies. Factory passed 310
tests. Deterministic replay passed four tests and skipped the opt-in live
frontend gate. The Cockpit build used `npm ci --prefer-offline --no-fund --no-audit`
and `./node_modules/.bin/vite build`.

The three dispatcher files also passed 58 tests in the isolated Factory CI
environment using the workflow dependencies and `PYTHONPATH=.`. They are part
of the focused run below. The two-worker Spark example in the deployment
README ran against a loopback Manager. Both reports completed, and repeating
the submission returned the existing jobs.

The focused run used the built Cockpit, Playwright Chromium, Java 17 and
TLC. From the repository root in Bash with the Factory test environment
active, `FACTORY_JAVA` and `FACTORY_TLA2TOOLS` set to the local tools, run

```bash
export PYTHONPATH=.:jiuwenbox/src PYTHONDONTWRITEBYTECODE=1
export COCKPIT_TEST_BUILT_SPA=1 BLUEZONE_LIVE=0 BLUEZONE_LIVE_E2E=0
python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/factory/test_{lab_dispatcher,bluezone_wave_dispatch,lab_dispatcher_manager,lab_device_dispatch,lab_device_queue,lab_device_heartbeat,lab_device_v2,lab_device_experiments,cockpit_device_queue}.py \
  tests/factory/test_{lab_http,lab_manager,source_only_delivery,kernel_profile,fresh_bluezone,fresh_bluezone_build_failed,fresh_bluezone_kernel_profile,bluezone_screening_regressions,demo_release_accounting}.py \
  tests/factory/test_{cc_290_roi_scorecard_lifecycle,gui_wave_attempts,gui_wave_archives,cockpit_wave_history_ui,cockpit_tailnet_server,bluezone_user_case_e2e}.py
```

The focused run passed 363 tests and skipped the three live Bluezone checks
for Cockpit, GPU locks and RSI. Fixtures used temporary stores, loopback HTTP
workers, real file locks, simulated builds, GPU samples and Nsight output.
No live GPU execution or production mailbox access took place.

The first source-delivery regression run reproduced a legacy request-ID
assertion on clean M2. The corrected test verifies the run-scoped ID used by
the Manager and independently checks legacy package IDs. The first run after
updating to #398 also exposed a stale test of a discarded Spark configuration.
The final dispatcher suite uses the registered Spark workers and checks
duplicate Bluezone UUIDs. Both corrected cases passed in the focused run.

The additional release check reproduced the same legacy ID lookup on clean
M2 after an interrupted publication. The test now uses the composed run ID
and checks that the retry returns the original request. The Manager's ID
generation is unchanged. The following check passed all 30 tests in the same
Factory environment, including the source delivery tests above.

```bash
python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/factory/test_{lab_release,source_only_delivery}.py
```

## Failure cases

Follow-up checks reproduced three problems after the initial offline run.
All three reproductions passed after the fixes.

| Case | Observed behavior after correction |
| --- | --- |
| AC1 · SSH source identity | An admitted SSH source passed and replayed once. Different original remotes with the same redacted form failed custody validation. Retained device errors were redacted consistently. |
| AC2 · Worker timeout | A timeout waiting for a busy GPU and an abrupt exit during seed qualification both retired the affected job. Other attempts, active locks and committed receipts were preserved. A fresh attempt completed with no outstanding leases. |
| AC3 · Failed measurements | All failed builds and incomplete device pairs produced failed jobs with verified diagnostics. A stock-only fresh result also failed. A measured sibling could qualify on a partial report. |

Cockpit performs cleanup after the worker exits. Simultaneous loss of the
supervisor and worker or an unavailable queue database can prevent cleanup.
The deployment example and GPU tests used fixtures. The local host has one
GB10 and lacks the provisioned Bluezone pair.

## Candidate file hashes

```text
97cbd20bf5bbc2492a284f71075a8528a88f845aa9f93db19b464b787d2c7ebb  jiuwenswarm/factory/bluezone_wave_dispatch.py
2ced649a6b5a8ce123f494c3b0b934a49c44abde2cd1f6a69434a81d10358960  jiuwenswarm/factory/bluezone_wave_worker.py
92b4712a2aa0b75787f0e43a388421d979c8f95194bff7f947963c80927c506e  jiuwenswarm/factory/fresh_bluezone.py
3737064adb1d38e7650cccb7f5de622a3210d72005c3240d6a3bc4ee77b9ce1b  jiuwenswarm/factory/gui_wave_executor.py
9bedf3139eb2f63e348372f5dfb96ed8ed602092cfdbe3d98ad9e1b104f1cec1  jiuwenswarm/factory/lab_dispatcher.py
712d3871625d465bb3a8c5b971026a75903ed5aad9855074e4419176768d6148  tests/factory/test_bluezone_wave_dispatch.py
65fc26d2dc725cb1fa0d68468290a5be14978711315d0999484918924c593f18  tests/factory/test_lab_dispatcher.py
4a69b6c5630175f6aaf5bdcad78bdb753e0cf9f13b98828c67749e7e6e20988b  tests/factory/test_lab_release.py
155b25a9b798c24585ff735e1a4d6fa2f649794eefb0270561903e8b34b49515  tests/factory/test_source_only_delivery.py
```

## Local integration on 2026-12-16

Applied #435 at `46330c17902dfa348924a0e2f4859f5e5516ead4` and the local
review changes to M2 `3c1630444a8d71c8f566081fd4ecf79690a96c3e`. The
Python diff has SHA-256
`d8074f2f2b6165536965291f0ff4ca8a738c0aa22e443140d0cdbcb639f6fd2a`
using `git diff --binary --abbrev=9 3c1630444 -- '*.py' | sha256sum`.
The earlier checksums above describe the prior candidate.

* AC1–3. The local Factory run passed 491 tests. It extended the workflow
  command with `tests/factory/test_{bluezone_wave_dispatch,bluezone_wave_notifications,bluezone_wave_verification,lab_dispatcher,lab_dispatcher_manager}.py`.
  The workflow at that revision omitted these five files. Replay passed
  four tests. The paid frontend gate skipped. The Vite
  production build passed. The release and source delivery command passed
  30 tests. These suites overlap.
* AC2–4. The focused command above with
  `tests/factory/test_{bluezone_wave_verification,bluezone_wave_notifications,bluezone_fast_screen}.py`
  added passed 488 tests. The three live checks skipped. With synthetic GPU
  samples a single source built once for three arms. Two distinct launches
  ran under the paired lease. A rejected shortlist retained only screen
  evidence and failed the job without claiming formal measurements.
* AC5. A mismatched Cockpit request ID failed readback. Loopback webhook
  checks verified lease release, destination binding, retry and saved
  receipt deduplication. No external Discord message was sent.

The first focused run found three fixtures using the old model selection
signature. Updated the affected doubles to accept the current wave spec.
The following checks passed 37 tests with the three live checks skipped.
The actor budget and terminal polling suite passed three tests separately
with the agent runtime dependencies installed in a temporary environment.

```bash
python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/factory/test_{bluezone_user_case_e2e,cc_factory_review_edges,cc_factory_publication,cc_factory_review_resume,cockpit_model_catalog}.py
python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/factory/test_actor_budget_and_stall_guard.py
```

The host was a GB10 Spark. The [live procedure](../../../../../deploy/lab_agent/README.md#verify-a-real-cockpit-wave)
still requires a real Factory campaign on the Bluezone PC, both RTX cards,
a verified shared queue receipt and operator confirmation of live notification delivery.

## Review of #435 at `232363014` on 2026-12-16

* AC1, AC3. Removing both the stock Tier 2 entry and its file previously
  allowed a candidate to win. The Agent now rejects the wave before publishing
  it. Readback also rejects the previously accepted report. The tests cover
  wrong GPUs, a candidate standing in for stock, missing rates and failed
  parity. Valid Tier 1 exits and partial waves with failed builds still pass.
* AC2, AC3. The loopback mailbox returned HTTP 503 three times after the
  Agent posted a report. Recovery retained the same job, package, request,
  start time and two report hashes. The fixture recorded one build and eight
  device visits across the initial attempt and recovery. A restart during
  an outage also recovered the staged report. Cancellation, changed evidence
  and a mailbox rolled back to the requested state prevented recovery.
* AC1–5. The local Factory workflow included the five modules listed above.
  The updated Factory command passed 508 tests locally. The five modules
  passed 101 tests in isolation. The broader command from the integration
  check passed 505 tests and skipped three live checks. Deterministic replay
  passed four tests and skipped the paid gate. The suites overlap.

These offline tests used simulated build and measurement data. Live Bluezone
and Discord evidence remains outstanding.

## Local verification on 2026-12-17

Applied the local CI commit `e6da0d20b` and the staged-report recovery change
to GitHub's merge candidate `11a20f983` for #435 and M2 `ea39dde5d`.

* AC2, AC3. Two cases failed before the recovery change and passed after it.
  A transient failure before the mailbox commits the report and a failure
  that exhausts the retry budget both recover the original request and report
  digests. Each records one fixture build, eight device visits, and released
  GPU leases. The terminal-request cases still pass.
* The expanded Factory workflow passed 510 tests. The Cockpit production
  build succeeded. Deterministic replay passed four tests with Chromium.
  The paid Bluezone gate was skipped.
* Bluezone Cockpit responded to the read-only health check. Its Lab Manager
  endpoint refused the connection from the test host. The live dual-GPU wave
  and verification of the deployed Spark submitter remain open.
