# Build and verification

| Block | Implementation | Verification |
| --- | --- | --- |
| EVOLUTION-01/B01 | Run 5.25 rebuild and paired promotion | V01 runs both GPUs with stock and the Run 5.14 anchor, retaining three exact checks per workload and candidate on each GPU. |
| EVOLUTION-01/B02 | CUDA event instrumentation and Granite verification modes | V02 records a graph-disabled probe and ranks single-token dispatches. V03 measures draft acceptance, rollback and exact continuation on both GPUs. |
| EVOLUTION-01/B03 | Four CCv2 bundles and dual roster | V04 runs `pytest -o addopts='' -q tests/factory/test_evolution_capsules.py tests/factory/test_cc_roster_bluezone.py`. |
| EVOLUTION-01/B04 | Sequential evolver, paired benchmark and Cockpit handoff | V05 records CUDA compiler output, actual C×D×R delivery counts and complete measurements. V06 reads both manifests through the existing Factory reader and checks main Cockpit visibility. |

## Stage A operation

Writable Cockpit uses the integrated worker when Bluezone lab inputs are
available. The process inherits the installed Factory model endpoint and
operator credentials. The actor model is gpt-6.2-sol. The worker uses the
bundled Bluezone target unless `FACTORY_TARGET_SPEC_ROOT` supplies
`bluezone-sm89.target.yaml`. It pins the Planner and Scheduler handoff and
passes the profiled operation evidence through the task store.

`FACTORY_CONTINUOUS_RUN_ROOT` defaults to `~/studio-runs/run5-hillclimb`.
The operator can override local lab inputs using `FACTORY_BLUEZONE_OP_PROFILE`,
`FACTORY_BLUEZONE_STOCK_BINARY`, `FACTORY_BLUEZONE_MODEL`, and
`FACTORY_BLUEZONE_CUDA_ROOT`. `FACTORY_BLUEZONE_ENGINE_REVISION` can pin the
first wave's local engine checkout. Subsequent managed waves can reuse the
retained winning source. The lab launches both benchmark listeners on
dedicated loopback addresses using port 5175.

`FACTORY_CONTINUOUS_RUN_EXECUTOR=builtin` selects the integrated worker. An
operator-supplied executable receives the request JSON path and the result
JSON path as its two trailing arguments. It writes the usual handoff and
leaderboard in the request's wave directory. The controller checks the wave,
target, candidate and two-tier paired measurements before accepting completion.
`FACTORY_CONTINUOUS_RUN_MOCK=1` retains the declarative path for test environments.
