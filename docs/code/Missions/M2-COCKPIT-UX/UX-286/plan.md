# UX-286 implementation plan

[TASK](TASK.md) · [Specification](spec.md) · Revision 1

| Block | Responsibility | Verification |
| --- | --- | --- |
| B01 | Normalize candidate and per-card receipt metrics, discover validated profiler artifacts and observe retained campaigns | V01. Tailnet adapter and engineering-report pytest |
| B02 | Render profile-dependent strata, pooled frontier markers, callout placement, Gate 3 and the kernel card | V02. Frontend unit tests and Playwright at 1440×900 and 1280×800 |
| B03 | Show active campaign status in the launcher, trajectory and Overview | V01–V03. Snapshot and browser assertions, followed by read-only preview evidence |

## Verification procedures

- V01–V02 use the Vite worktree build and the requested three pytest files. The built-SPA test runs with `COCKPIT_TEST_BUILT_SPA=1`. The existing Bluezone live opt-ins exercise separate services and stay disabled.
- V03 runs the worktree Tailnet server on `127.0.0.1:19299` with read-only extra stores. Playwright captures the Overview, both Rooflines, kernel profile and trajectory. Stop the preview after capture and confirm the listener closed.
