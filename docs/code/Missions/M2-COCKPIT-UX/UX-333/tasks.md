# Progress and evidence

| Work | Acceptance and check | Evidence |
| --- | --- | --- |
| UX-333/T01 Shared admission and operator blocker | AC-001, B01, V01 | Offline PASS. A missing reviewer returned HTTP 400 and the same blocker in status before any worker dispatch. |
| UX-333/T02 Compact brief and native receipt replay | AC-002, B02, V02 | Offline PASS. Chromium, a disposable Unix-socket Cockpit, a scratch Git checkout, CPU-only builds, local Lab mailbox, and replayed agent replies. The CI-equivalent dependency environment completed the four replay cases plus the live-gate skip in 18.80 seconds. |
| UX-333/T03 Terminal and exact-campaign readback | AC-003, B03, V03 | Offline PASS. The native exhaustion outcome appeared as a failed campaign. A report from Run 5.48 could not provide a completion or digest for a new campaign. |
| UX-333/T04 Fresh UI and live receipt gate | AC-004, B04, V04 | Live run pending deployment and explicit opt-in. |

Verification on `feat/m2-e2e-consolidated`, based on `a7338e3ce`. The requested six-module pytest command ran in the M2 venv with `COCKPIT_TEST_BUILT_SPA=1` and `TMPDIR=/var/tmp` and recorded 46 passes and four opt-in live skips. The source-repair and Scheduler iteration modules recorded 43 passes after marking their async tests. Vite rebuilt the SPA. The Intent Compiler verification skill proved its four runtime features using disposable inputs and the local Planner handoff schema. No live GPU campaign was submitted.
