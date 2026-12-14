# M2-299 · Work and verification

[Task](TASK.md) · [Spec](spec.md) · [Plan](plan.md) · r1, 2026-12-14

- [x] M2-299/T001 Implement canonical observation and durable coalescing in `deploy/factory/m2_release_poller.py` (B01, AC-001/002).
- [x] M2-299/T002 Implement fenced adapter dispatch, recovery and local status in the same module (B02, AC-003/004).
- [x] M2-299/T003 Add the inactive service and provisioning instructions in `deploy/factory/` (B03, AC-004).
- [x] M2-299/T004 Run the offline unit and adapter boundary tests (V01–V02).
- [x] M2-299/T005 Attempt the systemd verification (V03). See the unavailable verifier below.

| Acceptance | Blocks / interface | Implementation / check | Result and evidence |
| --- | --- | --- | --- |
| AC-001/002 | B01 | T001 · V01/T004 | PASS. Stubbed Git and local disk exercised canonical identity, durable coalescing, superseded provenance and deduplication. |
| AC-003 | B02 · M2-RELEASE-IF-001 r1 | T002 · V02/T004 | PASS. The adapter subprocess exchanged exact identity and a terminal receipt. Tests covered launch interruption, restart, mismatched receipts and observed exit codes. |
| AC-004 | B02–B03 · M2-RELEASE-IF-001 r1 | T002–T003 · V02–V03/T004–T005 | V02 PASS, V03 BLOCKED. Offline adapter and static unit assertions passed. Systemd verifier socket setup was denied by the sandbox before unit verification. Escalation was unavailable. |

Run `PYTHONDONTWRITEBYTECODE=1 python3.12 -m unittest -v tests.factory.test_m2_release_poller`
from the isolated candidate root. Linux x86_64, Python 3.12.16, SQLite 3.54.1.
Observed 11 passed, zero failed or skipped. The fixture invokes the local
`/usr/bin/python3` (3.14.4) for the adapter. Test observation and browser traffic
are offline. The implementation, unit and tests have Git blob IDs
`ed583a88f042788d7ec1422820ae8090278e1d24`,
`0f06b7a619451699fa2ca520bace859351a31bbd` and
`dc18e046a42b3e6e4a7811b0c15527a96102652e` respectively.

`systemd-analyze verify deploy/factory/ai4r-m2-release-check.service` returned
1 with `Operation not permitted` opening local verification sockets (systemd
259). No host service was installed or started. Live browser, GPU and RSI
results remain unrun in this task. Interface, code, unit or fixture changes
require replaying the affected checks.

## Outbound browser handoff

- [x] M2-299/T006 Join the installed adapter and poller, remove the hosted workflow and replay the focused offline tests (B04, V04).

| Acceptance | Blocks / interface | Implementation / check | Result and evidence |
| --- | --- | --- | --- |
| AC-001/003/004 | B04 · M2-RELEASE-IF-001 r1 | T006 · V04 | Offline handoff passed. The poller accepted exact terminal receipts and retained custody for an uncertain POST or observed busy Cockpit. Same-attempt recovery repeated no submission. The tests also covered deployment pins, GPU readiness, cross-origin routing and the settled flat RSI deadline. |
| AC-003 | B04 · UX-299-IF-001 r1 | T006 · V04 | Chromium boundary BLOCKED. All three supplied UI fixtures failed at Chromium startup with socket shutdown denied (EPERM). Automatic approval for an offline escalated retry failed. Live validation remains unrun. |

The tested source tree was `b3ec10de33edb36ee05fb76e30b2824224dbd531` before
this evidence entry. It combines poller
`fdaf71772eae9197a396ffeaf2523c4d66d6b365` with browser payload
`416f515467a3e23442c895b6034ddd7e56db1c80` and the local adapter. From the
isolated checkout root, run the following with the existing Python 3.12.16
venv, Node 24.13.0, Playwright Chromium 1255, the browser worker's built SPA,
and disposable `TMPDIR`, `JIUWENSWARM_DATA_DIR` and pytest base temp on the
shared filesystem.

```sh
python -m pytest -o addopts="" -o log_cli=false -q --tb=short tests/factory/test_m2_release_poller.py tests/factory/test_m2_release_browser_adapter.py tests/factory/test_bluezone_release_gate.py
```

Observed 33 passed, 8 subtests passed and 3 Chromium setup errors (exit 1).
The poller, adapter and non-Chromium browser-worker fixtures made no live
calls. The installed launcher passed `sh -n`. The active deployment identity
and a usable GPU window remain unverified. No service was installed or started.

## Final #299 integration

The local outbound service remains the sole proposed persistent trigger. The
adapter and poller suites ran with the typed release and fresh-build fixtures.
See the [current UX-299 verification by acceptance criterion](../../M2-COCKPIT-UX/UX-299/tasks.md#final-299-integration)
for the command, results and Chromium setup limit. The earlier run above
records the prior candidate.
