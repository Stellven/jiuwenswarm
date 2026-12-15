# UX-329 verification

[TASK](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

On M2 `a7338e3ce` the worker cases reproduced a clone error disclosing command
arguments and a campaign disappearing after restart. The pre-rebase checks used M2
`d3f545aa9f47f5506aec5c635430b7b3e617a99e` with the patch applied. The SHA-256 of
`git diff --binary --full-index d3f545aa9 bbb985100 -- jiuwenswarm tests`
is `41e77e6ac1f90b898dfb34152413663bf34dc826e9074ec7f73eae0afb693711`.

The first rebase used M2 `106c60049d73776c9923a04ddca42950445506f4`.
The SHA-256 of `git diff --binary --full-index 106c60049 8c208ef75 -- jiuwenswarm tests`
is `dde76370783b249f166904ed5bae357d49692a5878344bccd02010ec884e3889`.

| Task | Acceptance | Block and check | Observed result |
| --- | --- | --- | --- |
| T001 | AC-001, AC-003 | B01/V01 | Local workers retained distinct IDs, clone exit 128, invalid path input and stable unknown error IDs. Interrupted, replaced and timed-out workers kept their last proven state. After the controller exited, the worker retained both leases and a new reader recovered its scoped failure. Stop and two-iteration parent handoff passed. |
| T002 | AC-002 | B02/V02 | Seven reconstructed archives produced two terminal failures and five incomplete histories. A separate replay recovered a scoped Fresh Bluezone worker failure before controller publication. Rejected and failed Planner states stayed distinct. Mismatched identities, links, unrelated locks and replaced ledgers could not transfer ownership. |
| T003 | AC-002, AC-003 | B03/V03 | Chromium showed the original campaign after 16 newer failed launches. Both API responses omitted private arguments even when an archive was missing. The existing controls stayed unchanged. All 35 dedicated offline tests passed in the workflow environment. |
| T004 | AC-001–003 | B03/V03 | The full frontend built and 24 frontend tests passed. The Factory command passed 196 tests. Deterministic replay passed four and skipped the paid gate. A broader Cockpit run including T001–T003 passed 166 and skipped three live checks. |
| T005 | AC-002, AC-003 | B03/V03 | The four readback checks passed against the built SPA. Recording their offline receipt cleared the Cockpit drift. Component verification and all four component tests passed. |
| T006 | AC-001, AC-002 | B01/V01 | A parked Planner request kept a single nonterminal attempt, survived a fresh read, and completed after resume with identical request bytes, start time and ID. Chromium showed the waiting state. The 40 lifecycle and seed profile cases passed with Java 17. |

## Reproduction

Linux aarch64, Python 3.12.3 and Node 22.24.0. The local workflow run used
the replay dependencies from [Factory CI](../../../../../.github/workflows/factory-ci.yml),
including FastAPI 0.141.1, Starlette 0.52.1, Playwright 1.65.3 and Chromium 159.
Build the SPA before running the browser checks.

```bash
(
  cd jiuwenswarm/channels/web/frontend
  npm ci --no-audit --no-fund
  npm run build
  for suite in day2 day3 day4 day5 trackb; do npm run "test:cockpit-$suite"; done
)
```

Run the test steps from both jobs with `PYTHONPATH=.`, `BLUEZONE_LIVE_E2E=0`
and the built SPA. The existing replay checks wave history in Chromium, verified
completion, scheduler exhaustion and a rejected stale report. Run the dedicated
history cases separately with the replay dependencies and the built SPA.

```bash
PYTHONPATH=. COCKPIT_TEST_BUILT_SPA=1 BLUEZONE_LIVE_E2E=0 python -m pytest -o addopts='' -q \
  tests/factory/test_gui_wave_attempts.py tests/factory/test_gui_wave_archives.py \
  tests/factory/test_cockpit_wave_history_ui.py
```

The broader suite used FastAPI 0.163.2, Starlette 0.52.1, OpenJiuwen 0.1.19,
Playwright 1.66.0 and Chromium 160. The browser fixture restores the temporary
scheduler home between tests. The suite includes the Scheduler evidence view from #377.

```bash
PYTHONPATH=.:jiuwenbox/src COCKPIT_TEST_BUILT_SPA=1 BLUEZONE_LIVE=0 BLUEZONE_LIVE_E2E=0 \
  python -m pytest -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/factory/test_{gui_wave_attempts,gui_wave_archives,cockpit_wave_history_ui,cockpit_tailnet_server,cockpit_delivery_origin,cockpit_benchmark_provenance,factory_cockpit_http,cockpit_ux_e2e,bluezone_user_case_e2e,kernel_profile,granite_bluezone_intent,fresh_bluezone,cockpit_evidence_rejection}.py
```

## Replay timing

The [first hosted run](https://github.com/Stellven/Inferece-Engine-SW-Factory/actions/runs/49604866325)
reached the 28-second fixture timeout during the successful-wave scenario.
[An earlier M2 run](https://github.com/Stellven/Inferece-Engine-SW-Factory/actions/runs/49598308251)
had the same timeout. The pre-rebase fix gave the offline worker 60 seconds. The client waited
five additional seconds for the result. The CI step retains its 90-second limit
and the production worker retains its configured timeout. Running the replay
command with `taskset --cpu-list 0,1` on Linux gave 30.66 seconds for the full
campaign case. All four offline tests passed in 40.44 seconds with the paid gate skipped.

The rebase retains [#387](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/387)
from M2. The test worker and client have 75 and 80 seconds respectively. All
four offline cases passed in 23.03 seconds under the existing 90-second limit.

## Verification on M2 `106c60049`

The first lifecycle run used the system Java 8 and failed five preflight cases.
Rerunning with OpenJDK 17 and TLC passed all 40. Use the broader suite environment
above, with `FACTORY_JAVA` pointing at Java 17 and `FACTORY_TLA2TOOLS` at the JAR.

```bash
python -m pytest -o addopts='' -q tests/factory/test_{cc_290_roi_scorecard_lifecycle,cc_factory_review_resume,cc_factory_review_edges,fresh_bluezone_kernel_profile}.py
```

The five components below had changed since their last seals on M2 itself.
The registry preserves earlier receipts, including the original Cockpit run
on `d3f545aa9`. Each changed component has one offline pass toward the three
required for its current files. No live launch was used to generate these receipts.

| Component | Verification on the rebased branch |
| --- | --- |
| Browser intake | The four offline cases from the CI replay above include prompt submission and campaign readback. |
| Reviewer preflight | 25 passed covering missing reviewer, launch and worker checks, Fresh Bluezone inputs and seed profile. |
| Planner and TLC | Five passed covering valid and invalid graphs in TLC, parked batch sizes and lifecycle selection. |
| Lab execution | 93 passed covering kernel profiles, Spark command adapter, GPU lock, paired ranking and managed receipts with local fixtures. |
| Cockpit readback | Four passed in the browser and evidence rejection checks below. |

The commands below check the updated registry without appending receipts.

```bash
PYTHONPATH=. COCKPIT_TEST_BUILT_SPA=1 python -m pytest -o addopts='' -o log_cli=false -q -v --tb=short \
  tests/factory/test_cockpit_wave_history_ui.py tests/factory/test_cockpit_evidence_rejection.py
python -m jiuwenswarm.factory.component_seals verify
PYTHONPATH=. python -m pytest -o addopts='' -o log_cli=false -q --tb=short tests/factory/test_component_seals.py
```

## December 16 rebase onto M2 `0ae568df4`

The executor retains both the Lab quality check and wave attempt tracking.
The SHA-256 of `git diff --binary --full-index 0ae568df4 HEAD -- jiuwenswarm tests`
is `03cb4ea526f1490455656a3930d872e2106454995d01b3680b931ae632ffbec3`.

Using the commands above, all 35 history cases and 40 lifecycle and profile
checks passed with the same request and attempt ID preserved across a parked
wave's resume. The broader Cockpit suite passed 169 tests, including the
quality winner carryover guard, and skipped three live Bluezone checks.
The frontend built and all 24 frontend tests passed. Local Factory CI passed
310 tests and all four offline replay cases. The live frontend gate was skipped.

The four browser readback checks passed against the rebuilt SPA. The registry
records one offline pass for the current Cockpit files. It preserves previous
receipts for earlier revisions. Registry verification and all four component
tests passed.

## Limits

The original Bluezone files were unavailable. The reconstruction uses scoped
`wave-request.json` files in local attempt directories and synthetic stage or
result receipts. The deployed archive layout, live Cockpit, GPU leases, RSI and
paid Bluezone launch remain unverified. Hosted CI results are reported on the PR.
