# Factory demo support (Muse R9 to R11)

Demo and test support, **not factory core**. The core never imports this package.
These modules connect to the core only through the extension seam in
`jiuwenswarm/factory/extensions.py` (see `docs/architecture/factory/EXTENSIONS.md`).
They are activated in one of two ways:

- A task lists them in `constraints.extension_modules`. The R9 and R11 tasks here do this.
- The operator sets `FACTORY_EXTENSIONS=jiuwenswarm.factory.demo.<module>,...`.

Importing `jiuwenswarm.factory.demo` registers `demo/contracts` as an extra contract
directory. `contract.load('muse-2bit-demo-r11')` then resolves after the core contracts.

`demo_board.*` (the step-through board) belongs to the gateway/board lane. It is not
described here.

## Modules: what each produces and who consumes it

| Module | Produces | Consumed by |
|---|---|---|
| `muse_r11_gate.py` | The R11 expert-seeding host gate. It registers hooks under the task constraint `seeding_checkpoint`: `decision`, `build_request`, `controller_wait`, `node_guard`, `lab_draft`, `lab_compose`, `check_inputs`, `verifier_call`, `host_check`, `host_artifacts` and `source_guard`. It also registers `lab_host_path` under the contract extension `muse.r11-seeding`. Its helpers cover premise inputs, calibration binding, fixture and image checks. | Core, through the seam: `api.py` (terminal decisions), `builder.py`, `controller.py`, `scheduler.py` and `taskgraph.py` (node guard), `lab_manager.py` and `node_check.py`. `source_workbench.py` does not yet call `source_guard` (see below). It is imported directly by `muse_r11_cache`, `muse_r11_scoring`, `muse_r11_target` and `lab/report_muse_r11_lab`. |
| `muse_r11_cache.py` | The capped-run recipe `muse_r11_cache`: admission, plus the profile and cache-lab execution under the capped runner. | `capped_run.validate` and `capped_run.execute`, through `extensions.register_capped_recipe`. |
| `muse_r11_target.py` | R11 independent-target lab execution: arm reservations, native counters, memory watchdog and exact profile staging. | `muse_r11_cache.admit` and `muse_r11_cache.execute`. |
| `muse_r11_scoring.py` | The R11 lab verdict (`evaluate`) over load, warm-up, startup-fill and request receipts. | `lab/report_muse_r11_lab.py` and its tests. |
| `muse_r9_measure.py` | The capped-run recipe `muse_r9_measure`: one capped load measuring AQBC against the AQB control. It also provides shared measurement helpers (`digest`, `read`, `quiet_request`, `read_log` and others). | `capped_run`, through `extensions.register_capped_recipe`. The helpers are used by `muse_r11_*`, `lab/lab_warmup.py` and `lab/warmup_w1.py`. |
| `muse_r9_runtime.py` | The R9 runtime-stage verdict (`verify_runtime_stage`) and owner re-judging (`rejudge_file`). | `muse_r9_measure.execute`. The `engine.kv_reuse_lab.verify_runtime_stage` checker delegates to this same adjudicator for host-bound measurements. |
| `lab/` | The Muse lab and benchmark drivers that the modules above run on. They were formerly `scripts/factory/{lab_v4_fast, lab_v4_quiet, lab_v4_inputs, lab_warmup, warmup_w1, warmup_w1_probe, r8_bench_cells, r8_bench_score, r8_final_benchmark, r8_derive_p_ttft, r9_prefix_check, report_muse_r11_lab}.py` and `scripts/spark/r8_empty_watch.py`. | The modules above and `tests/factory/demo`. |
| `contracts/` | The R9 contract with amendments 004–006, the R10 contract, and the R11 contract with amendment 032. Each is byte-identical to the archived run, except that amendment 032 points its as-run calibration at `fixtures/prompts`. | `contract.load` through the extension contract directory, the tasks below, and the tests. |
| `tasks/` | The R9, R10 and R11 tasks and their plans. R9 and R11 list their `extension_modules`. | `Controller.init_task` in `tests/factory/demo`. |
| `fixtures/muse_r11_seed_profile.cpp` | The R11 seed-profile fixture source. | `muse_r11_gate.check_fixture`. |
| `fixtures/prompts/` | The recorded Muse chat template, its manifest, and the R11 as-run calibration requests. | `muse_r11_gate.calibration_requests` and contract amendment 032. |

## Host inputs

Run directories come from `FACTORY_MUSE_DEMO` (`config.py`). Tools come from
`FACTORY_LLAMA_TOKENIZE` (`lab/warmup_w1.py`) and `FACTORY_MUSE_HISTORICAL_SERVER`, which
is the recorded server path compared by `lab/r8_bench_score.py`. The tasks name operator
inputs as `${FACTORY_MUSE_DEMO}/...`.

To see these workloads as helpers on a shared host, the host probe reads
`FACTORY_HOST_PROBE_EXTRA`, for example
`helper:jiuwenswarm.factory.demo.lab.lab_v4_fast,helper:run_muse_v4_graph.sh`.

## Known gap

`source_workbench.py` keeps its base version, so R11 candidate source edits are not yet
guarded. The hook `source_guard` is registered. Calling it needs this change in
`source_workbench.dispatch`, inside the lock and before the operation:

```python
task = workbench.store.get_task(task_id)
from .extensions import task_hooks
for hook, config in task_hooks('source_guard', task):
    hook(workbench.store, task, config, operation, inputs)
```

`tests/factory/demo/test_muse_r11_gate.py::test_run4_blocks_candidate_source_edits_before_the_premise`
is skipped until that call is present.
