# UX-281 implementation plan

[TASK](TASK.md) · [Specification](spec.md) · Revision 1, 2026-12-14 · `feat/281-ux-first-ui-testing`

## Technical context and structure

The Python pytest entry is `tests/factory/test_cockpit_ux_e2e.py`. Playwright Chromium drives the built React SPA through the Tailnet server's in-process ASGI transport or observes the deployed origin. `tests/factory/ux_harness.py` collects events, inspection data and evidence. Mock routes are browser-intercepted and have no network or GPU dependency. Live intercepts non-read methods and sockets before they can reach upstream services.

## Blocks and dependencies

| Block | Responsibility | ACs and dependencies |
| --- | --- | --- |
| UX-281/B01 | Browser event collection, accessible queries and geometry/rubric evaluation | AC-001, AC-002, AC-004. Playwright Chromium. |
| UX-281/B02 | Cold-start, launcher, recovery, and benchmark journeys with transport controls | AC-002 through AC-004. B01, built SPA or live origin. |
| UX-281/B03 | Local fixes for premature catalog fetch, launcher feedback and navigation layout | AC-001 through AC-003. Existing Cockpit components and API. |

## Interfaces and technical decisions

The tests retain the existing snapshot and continuous-run contracts. The report records named screenshots, runtime/viewport measurements, and finding details. It records deliberate offline HTTP rejections and reports unexpected failures independently of the visual rubric. The deployment may be older than the tested local candidate.

## Verification design

Run commands from the repository root. Both invocations require Playwright Chromium and carry the corresponding 30-second budget.

| Check | Level | Blocks and ACs | Dependency mode and procedure | Evidence |
| --- | --- | --- | --- | --- |
| UX-281/V01 | Block | B01, AC-001/002/004 | Inject local browser failure sentinels via the audit test entry | pytest results |
| UX-281/V02 | Boundary | B01–B03, AC-001–004 | Built SPA and mocked backend. `/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v tests/factory/test_cockpit_ux_e2e.py` | Screenshot set and report via `UX_AUDIT_DIR` or pytest's temporary directory |
| UX-281/V03 | Deployed observation | B01–B02, AC-001–004 | Same command prefixed by `BLUEZONE_LIVE=1`. Observe and validate without real submission. | Screenshot set and report in the sprint live audit directory |

The [task matrix](tasks.md) identifies the tested local and live candidates. Full AI4Research acceptance remains outside this bounded task. Dedicated kernel-profile presentation is an unresolved inspection limitation.
