# UX-286 work and evidence

[TASK](TASK.md) · [Spec](spec.md) · [Plan](plan.md)

| Work | Block | ACs and checks | Result |
| --- | --- | --- | --- |
| Bind measured receipt fields and retain missing values | B01 | AC-002, V01, V03 | Receipt fixtures cover the legacy field aliases, per-GPU matching and paired measurements. The preview showed 146.9 ms TTFT and 5,158 MiB peak at Gate 3. |
| Render hardware filters, the two Rooflines and the kernel card | B02 | AC-001, AC-002, V02, V03 | The two viewports show bounded callouts, the pooled frontier, and the selected hardware strata. The preview showed `tier3a_nsys` at 460.9 GB/s against 736 GB/s peak. |
| Surface live campaign progress and distinguish the RSI composite | B03 | AC-003, V01–V03 | Preview showed `crun-d010ed02d399`, Iter 1/5, Intent · Model, with the legacy RSI composite labeled separately. |

## Verification evidence

- Candidate branch `fix/286-cockpit-visual-polish`, base `869019e1a`, built 2026-12-14 with Node 22.22.1, `./node_modules/.bin/vite build`, and `tsc --noEmit`. Preview assets were `index-DBlnhKaI.js` and `index-BVu7NEEd.css`.
- V01–V02 used Python 3.12.16, pytest 9.2.0 and Playwright 1.65.3. The requested three pytest files passed 25 tests with 3 live opt-in skips when run with `COCKPIT_TEST_BUILT_SPA=1` and `pytest -o addopts="" -v`. The focused regression cases first failed on the pre-fix build. The frontend model suite passed 12 tests using the Cockpit Day 5 entry with esbuild output in a temporary directory. The engineering-report suite passed six tests.
- V03 used `cockpit_tailnet_server.py --host 127.0.0.1 --port 19299 --dist <worktree>/jiuwenswarm/channels/web/frontend/dist --extra-stores /home/tcpuser01/studio-runs:/home/tcpuser01/lab-loop-m2/factory-home` in read-only mode. Playwright screenshots are in `/home/tcpuser01/studio-runs/fix-286-screenshots/` at 1440×900 and 1280×800. The original build captures are in its `before/` directory. The preview shut down and port 19299 closed.
- Run 5.39 has 3,115 MiB in its retained leaderboard. Runs 5.40–5.49 have null VRAM in their leaderboards and no peak VRAM measurements in their per-GPU and evaluation receipts. The memory plot breaks across these missing values and resumes with recorded climb measurements.
