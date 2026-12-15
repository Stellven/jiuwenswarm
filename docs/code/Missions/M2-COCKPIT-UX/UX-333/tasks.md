# Progress and evidence

| Work | Acceptance and check | Evidence |
| --- | --- | --- |
| UX-333/T01 Shared admission and operator blocker | AC-001, B01, V01 | Offline PASS. A missing reviewer returned HTTP 400 and the same blocker in status before any worker dispatch. |
| UX-333/T02 Compact brief and native receipt replay | AC-002, B02, V02 | Offline PASS. Chromium, a disposable Unix-socket Cockpit, a scratch Git checkout, CPU-only builds, local Lab mailbox, and replayed agent replies. The CI-equivalent dependency environment completed the four replay cases plus the live-gate skip in 18.80 seconds. |
| UX-333/T03 Terminal and exact-campaign readback | AC-003, B03, V03 | Offline PASS. The native exhaustion outcome appeared as a failed campaign. A report from Run 5.48 could not provide a completion or digest for a new campaign. |
| UX-333/T04 Fresh UI and live receipt gate | AC-004, B04, V04 | Live run pending deployment and explicit opt-in. |

Verification on `feat/m2-e2e-consolidated`, based on `a7338e3ce`. The requested six-module pytest command ran in the M2 venv with `COCKPIT_TEST_BUILT_SPA=1` and `TMPDIR=/var/tmp` and recorded 46 passes and four opt-in live skips. The source-repair and Scheduler iteration modules recorded 43 passes after marking their async tests. Vite rebuilt the SPA. The Intent Compiler verification skill proved its four runtime features using disposable inputs and the local Planner handoff schema. No live GPU campaign was submitted.

## December 15 PR #386 replay fix

UX-333/V01–V03 and UX-281/V02 ran on `fix/cockpit-ux-p1-281` at `77245ff1844da5b354db8d6275dcb85402e69daf` plus code/test diff SHA-256 `016650802b2d6c5a27e1586df9fdd21322649bb4078b10e43b64038a9debb6b7`. The previous bundle reproduced the four-second timeout waiting for `wave-intake-profile`. Running `./node_modules/.bin/vite build` from the web frontend with Node 22.22.1 produced `index-CWaj0lCI.js` and `index-Cdi81W-h.css`. Chromium 159.0.8154.6 loaded those assets from the disposable Cockpit. Python 3.12.16, pytest 9.2.0 and Playwright 1.65.3 ran on Linux x86-64.

- `BLUEZONE_LIVE_E2E=0 PYTHONPATH=. /home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -q --durations=5 tests/factory/test_deterministic_agent_replay_e2e.py tests/factory/test_unattended_frontend_e2e_gate.py` passed all four replay cases in 20.71s using the Unix socket, simulated Java/TLC toolchain and deterministic agent replies. The browser submitted the exact replay prompt and reloaded the completed campaign and its report digest. The paid Bluezone gate skipped as configured.
- `BLUEZONE_LIVE=0 /home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -q tests/factory/test_cockpit_ux_e2e.py -k test_issue_281_audit_fixes` passed both viewport cases in 2.94s. A separate local Chromium check exercised the release form and validated its intercepted POST payload.
- `/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" tests/factory/test_deterministic_agent_replay_e2e.py` passed all four cases in 20.33s with zero skips.
