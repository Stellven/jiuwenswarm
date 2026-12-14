# T3-268 implementation

1. Shared bounded collector, time anchors, SQLite parsing and artifact validation. Reproduce on sm_89 in host and bwrap.
2. Extend sealed comparison plans, Lab request execution and return validation, plus the Roofline capsule. Keep profiler runs distinct from scored requests.
3. Carry winner evidence through the GUI wave handoff, RSI and Cockpit. Verify feedback and stale-parent rejection.
4. Add opt-in counter collection, fallback and regression coverage. Preserve missing measurements as unknown.

Use existing Factory ownership boundaries and independent child requests. Test on an isolated checkout and working directory.
