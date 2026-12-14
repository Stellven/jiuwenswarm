# Build and verification

| Block | Implementation | Verification |
| --- | --- | --- |
| EVOLUTION-01/B01 | Run 5.25 rebuild and paired promotion | V01 runs both GPUs with stock and the Run 5.14 anchor, retaining three exact checks per workload and candidate on each GPU. |
| EVOLUTION-01/B02 | CUDA event instrumentation and Granite verification modes | V02 records a graph-disabled probe and ranks single-token dispatches. V03 measures draft acceptance, rollback and exact continuation on both GPUs. |
| EVOLUTION-01/B03 | Four CCv2 bundles and dual roster | V04 runs `pytest -o addopts='' -q tests/factory/test_evolution_capsules.py tests/factory/test_cc_roster_bluezone.py`. |
| EVOLUTION-01/B04 | Sequential evolver, paired benchmark and Cockpit handoff | V05 records CUDA compiler output, actual C×D×R delivery counts and complete measurements. V06 reads both manifests through the existing Factory reader and checks main Cockpit visibility. |

## Stage A operation

Writable Cockpit authenticates the `operator` account with
`COCKPIT_OPERATOR_TOKEN`. Expose remote writable access through HTTPS.
The integrated worker checks its Bluezone lab inputs before invoking models. The process inherits the installed Factory model endpoint and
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

The built-in lab requires Bubblewrap with user, PID and network namespaces.
Provision one stable regular `<NVIDIA GPU UUID>.lock` file per card in
`FACTORY_GPU_LOCK_DIR`, shared by cooperating local GPU jobs. The profiler CLI
uses the same leases. Native capsule calls parse supplied profile data or
locate anchors inside the host-bound checkout. Candidate bundles ship their
pinned Git base. Each build gets a separate writable directory. The lab mounts
only the assigned GPU device for a measurement, samples allocated VRAM on the
host and records client TTFT and inter-token timings in the isolated runner.

For GitHub #276, the standalone server marks the shared SPA HTML at
request time. The frontend mounts the Factory view directly and uses the
serving origin for API requests. Both prompt modes use the Cockpit worker,
with one iteration for a single wave. V06 includes the built-bundle Chromium
check in `tests/factory/test_cockpit_tailnet_server.py`. The managed Studio
deployment guide records which configuration controls the native run catalog
and how to submit via Planner.
