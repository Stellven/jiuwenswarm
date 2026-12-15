# UX-329 verification

[TASK](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

On M2 `a7338e3ce` the worker cases reproduced a clone error disclosing command
arguments and a campaign disappearing after restart. The final local checks used M2
`d3f545aa9f47f5506aec5c635430b7b3e617a99e` with the patch applied. The SHA-256 of
`git diff --binary --full-index d3f545aa9 HEAD -- jiuwenswarm tests`
is `11db90da5bbfb62bf831968b10646e55eeaf6b48b585a52b00994eed6749cdb1`.

| Task | Acceptance | Block and check | Observed result |
| --- | --- | --- | --- |
| T001 | AC-001, AC-003 | B01/V01 | Local workers retained distinct IDs, clone exit 128, invalid path input and stable unknown error IDs. Interrupted, replaced and timed-out workers kept their last proven state. After the controller exited, the worker retained both leases and a new reader recovered its scoped failure. Stop and two-iteration parent handoff passed. |
| T002 | AC-002 | B02/V02 | Seven reconstructed archives produced two terminal failures and five incomplete histories. A separate replay recovered a scoped Fresh Bluezone worker failure before controller publication. Rejected and failed Planner states stayed distinct. Mismatched identities, links, unrelated locks and replaced ledgers could not transfer ownership. |
| T003 | AC-002, AC-003 | B03/V03 | Chromium showed the original campaign after 16 newer failed launches. Both API responses omitted private arguments even when an archive was missing. The existing controls stayed unchanged. All 34 new offline tests passed in the workflow environment. |
| T004 | AC-001–003 | B03/V03 | The full frontend built and 24 frontend tests passed. The Factory command passed 196 tests. Deterministic replay passed four and skipped the paid gate. A broader Cockpit run including T001–T003 passed 163 and skipped three live checks. |
| T005 | AC-002, AC-003 | B03/V03 | The four readback checks passed against the built SPA. Recording their offline receipt cleared the Cockpit drift. Component verification and all four component tests passed. |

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

## Cockpit component verification

The adapter changed after the previous seal. The following offline run passed
all four checks. The registry retained all earlier receipts and added
`local-329-cockpit-11a9e0b3ed4593fb` for this digest using the component tool.
This starts a new sequence at one of three passes. Verification reported zero
drifted and zero broken components. The commands below repeat the checks
without adding another receipt.

```bash
PYTHONPATH=. COCKPIT_TEST_BUILT_SPA=1 python -m pytest -o addopts='' -o log_cli=false -q -v --tb=short \
  tests/factory/test_cockpit_wave_history_ui.py tests/factory/test_cockpit_evidence_rejection.py
python -m jiuwenswarm.factory.component_seals verify
PYTHONPATH=. python -m pytest -o addopts='' -o log_cli=false -q --tb=short tests/factory/test_component_seals.py
```

## Limits

The original Bluezone files were unavailable. The reconstruction uses scoped
`wave-request.json` files in local attempt directories and synthetic stage or
result receipts. The deployed archive layout, live Cockpit, GPU leases, RSI and
paid Bluezone launch remain unverified. Hosted CI results are reported on the PR.
