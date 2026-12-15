# UX-281 work and evidence

[TASK](TASK.md) · [Spec](spec.md) and [plan](plan.md), revision 1 · `docs/code/Missions/M2-COCKPIT-UX/UX-281/`

| Work | Block | Completion |
| --- | --- | --- |
| Implement the browser gate, interaction facade and rubric | B01 | Implemented and verified |
| Exercise offline and live journeys and retain artifacts | B02 | Implemented and verified |
| Fix demonstrated Cockpit surface regressions | B03 | Implemented and verified on the local candidate |

| Acceptance | Blocks and checks | Evidence |
| --- | --- | --- |
| AC-001, AC-002 | B01, B03, V01–V03 | PASS for health, control names and document width in both modes. The candidate also passed the overlap and clipping gates. The deployed Roofline overlaps appear in its report. |
| AC-003 | B01–B03, V02–V03 | PASS for scoped journeys. Offline landing 0.629s desktop and 0.561s laptop. Deployed landing 1.164s desktop and 1.134s laptop. Live writes were blocked by policy and no attempts were observed. Server rejections were verified offline only. |
| AC-004 | B01–B02, V02–V03 | PASS. Twenty offline and ten live screenshots with JSON and Markdown. Offline pytest 8.40s, live pytest 8.81s. |

## Verification evidence

Run 2026-12-14, repository root `/home/tcpuser01/worktrees/feat-281-ux-test-suite`. Linux, Python 3.12.16, pytest 9.2.0, Playwright 1.65.3 and Chromium 159.0.8154.6. The local build used Node 22.22.1 and the frontend's `tsc` and `vite build` steps. The tested code base was `1d64520da9eea3a8b8455314287025c038a5c625` with staged code/test diff SHA-256 `ba8dcda71240343ba1a7047acc07548e39dcfed7e0514bca9a92a2abf4f6b57f`. Local assets were `index-2RYpeKUk.js` / `index-BTRKbODX.css`. Deployed assets were `index-CWHQ8OfY.js` / `index-CRCsdjjo.css`.

- V01 uses synthetic browser and layout failures with interrupted loading, a 503, a socket attempt, console and page exceptions, unnamed overlapping controls, overflow, competing alerts and raw JSON.
- V02 runs the exact pytest command in [the plan](plan.md) with `UX_AUDIT_DIR=/home/tcpuser01/studio-runs/tdd-sprint-2026-12-14/ux-audit-offline/`. Two passed, zero failed or skipped. The fixture has a measured wave and a previous completed campaign. The TDD failure log preserves the stale-snapshot reproduction before the stop-control fix.
- V03 runs the exact pytest command prefixed by `BLUEZONE_LIVE=1`. Two passed, zero failed or skipped. Evidence is at `/home/tcpuser01/studio-runs/tdd-sprint-2026-12-14/ux-audit-live/`. The deployed launcher still exposes raw JSON and implementation terms. The live landing lacks the dedicated launch action. No kernel-profile view was available.
- The existing Tailnet server test file passed all 12 tests with `COCKPIT_TEST_BUILT_SPA=1` and `pytest -o addopts="" -q tests/factory/test_cockpit_tailnet_server.py`. Both audit directories contain `pytest.log`, `ux-audit-report.json`, `ux-audit-report.md` and the screenshots. The offline directory also retains the server suite log.

## December 15 isolated Cockpit fixes

UX-281/B03, AC-001–003 and V02. The six assigned findings were fixed on `fix/cockpit-ux-p1-281`, based on `d3f545aa9`. The `test_issue_281_audit_fixes` browser cases passed for both audit viewport sizes. The target catalog was served by the isolated ASGI app and the remaining Studio reads and Lab data used fixtures. See the [completion summary](../../../../../UI_FIX_DONE.md) for the scoped changes and verification limits.
