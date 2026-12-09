# Software Factory source-delivery review status

PR #83 retains the original review and implementation history. Independent M2 review paths are #129
(observability), #130 (MiMo CCs), #131 (contract compatibility), #151 (shared checkout locks), and #152
(ReAct tool receipts). The DeepAgent campaign has a separate pinned integration and acceptance issue
(#136 and #138). The ReAct review slices can advance independently.

A Factory custody receipt identifies the source package. A Lab report supplies build and runtime outcomes.
The six historical reports below passed envelope validation and recorded failed runs because the target
service could not resolve its MiMo model. They do not establish performance acceptance. #102 tracks native
target readiness, #135 tracks current source-to-report acceptance, and #145 tracks request identity recovery.
The compiled-engine route is specified separately in #128, #149, and #150.

## Historical implementation notes
- [x] **Wave 1 â€” Foundation (`SC-07`, `ME-01`, `CT-01`, `SC-03` loop/contract seams, `CC-06` roster):**
  - Cross-run reuse engine (`reuse.py`, SQLite `reuse_index`, task-agnostic `compat_digest` in `final_binding.py`, cross-task `Builder` in-flight linking & `build_cache` fallback).
  - Throughput, reviewer-call, model-turn, failed-Lab-attempt, and operator-rescue KPIs (`telemetry.py`, `run_record.py`).
  - Minimal source-only contracts (`contract-2`, `intent-contract-2`, `node-contract-2`), multi-`deliver` leaf validation, concurrent `FactoryLoop.select`, branch-scoped `parallel.integrate`.
  - Active MiMo CC roster (`cc_roster.py`) + packaged `mimo.moe_specialist` CC.
- [x] **Wave A â€” Delivery, Custody, Workbench & Lab Control (`LM-01`â€“`03`, `SW-01`, `LC-02`â€“`03`, `#75`, `#79`, `#80`):**
  - `(task_id, idem_key)` idempotent `request_id_for`, crash-retry reconciliation, and changed-payload refusal.
  - `'source-only'` recipe, source-only `factory_stage` bypass, actor-callable `source_workbench.verify_change` structured receipt, exact `(task, delivery)` report routing, decoupled Spark turnover while collection is paused + teardown quarantine (`174/174` pytest passed).
- [x] **Wave D â€” Across-the-Board MiMo CC Upgrades (`CC-04`, `CC-06`, `#77`):**
  - Shared `cc_mimo_tools.py` + all 10 previously `actor=[]` MiMo specialist CCs upgraded with callable `locate_hooks` and `local_patch_check` tools (`17/17` new upgrade tests passed).
- [x] **Wave B / Slice 1 â€” Checker, Verifier & Actor-Only Fast Path (`CE-01`, `CC-05`, `VE-01`â€“`02`, `SC-04`, `#78`):**
  - Deterministic host verdict path (`decided_by='host'`, 0 semantic reviewer LLM calls, 0 `cc:<id>` sign-offs when `verifier.review=False`).
  - Stopped same-evidence `cant_tell` retries in `_role_decision` + 3-way `error_kind` classification (`transient_transport`, `missing_input`, `stable_defect`) + `scheduler_actions.py` zero-retry routing for `missing_input`/`stable_defect`.
  - Reviewer telemetry (`telemetry.emit_reviewer_call`) and `acceptance.validate_promotion` separating `delivered`/smoke from performance `accept` (`127/127` pytest passed).

## Historical Scheduler work
- [x] **Wave C / Slice 2 â€” Scheduler Core (`SC-01`, `SC-03`â€“`05`, `SC-07` hook, `CC-06` roster/cache, `#76`):**
  - `node_finalize.deterministic_final` + `scheduler.auto_finalize_ready` (0 Scheduler LLM finalize turns for known typed plans).
  - In-process `scheduler.catalog()` cache + `cc_roster` pruning in `scheduler.py` & `scheduler_brief.py`.
  - Native `delivered` closure & multi-delivery branch independence (`controller.py`, `parallel_run.py`, `scheduler_actions.py`, `cli.py`).
  - Cross-run reuse dispatch hook (`SC-07`) + `scheduler_agent.py` token telemetry (`ME-01`).
- [x] **Wave E / Slice 3 â€” Handoff Proofs & Walkthrough:**
  - Matched before/after trace (`test_throughput_before_after_trace.py`).
  - A1/A2/B1 collector pause/restart demo (`test_collector_pause_restart_demo.py`).
  - Historical cut list for PR #83.

- **Host-direct 0-LLM execution (`scheduler_direct.py`) & `agent_context` enrichment:** wired into `parallel_run.py` (`127/127` Wave C Scheduler tests passed).

## Autonomous Dual-Run E2E Campaign (2026-12-07 â€” 12 Distinct CCs, 6 Source Deliveries)

### Factory Throughput & Reliability Changes in PR #83
- `5ec526d02`: Fixed `scheduler.auto_finalize_ready` call signature (`preliminary_for(task, node, contracts)`).
- `55c541f6f`: Fixed `scheduler_agent.turn` `NameError` (`tokens` dict initialization before telemetry emit).
- `ae138773c` + `4217e2ead`: Enforced single total serialized character budget (`MAX_TOOL_RESULT_CHARS = 32_000`) across multipart MCP tool responses in `agent_runtime.py` (+ `10 Ã— 24K` regression test).
- `308d589aa`: Raised default `ACTOR_ITERATIONS` from `20` to `40` (env-overridable via `FACTORY_ACTOR_ITERATIONS`).
- `eeada87ab` + `4217e2ead`: Admission-enforced `verifier.review == false` + no extra CCs on `exploratory_source_delivery` nodes (`node_contract.py`, `node_finalize.py`, `scheduler.py` + unit tests).
- `8e10c6828`: Preserved passing CC sign-offs when reserving deterministic host node checks (`node_check.py`, `19/19` passed).
- `4217e2ead`: Parallelized `_finalize_pending()` (`controller.py`) across ready nodes when `constraints.parallel.max_nodes > 1`.

### Live Timed Autonomous E2E Results (Default `gpt-6.2-sol` Scheduler + Live `gpt-6.2-sol` Actors + Lab Loop Manager `127.0.0.1:19220` -> `tpc-spark-001`)

| Run | Task ID | Wall Clock | Parallel `node.start` Offsets | CCs Used | Deliveries & Sealed Reports (`valid=True`) | Touched `llama.cpp` Files (`9048bad`) |
|---|---|---:|---|---|---|---|
| **Run 1** | `mimo-run1-moe-cuda-cache-20261207T234741Z` | **1,356.8s (22m 37s)** | `+247.9s, +280.7s, +289.0s` | **6 CCs:** `mimo.moe_specialist`, `backend.build_quantized_matmul_kernel`, `engine.build_expert_weight_cache`, `engine.build_expert_fill`, `factory.source_workbench`, `factory.lab_manager` | 3/3 (`labreq-ca9adbea...`, `labreq-d1e3c0c4...`, `labreq-98e7f3a2...`) | `src/llama-graph.cpp` (27L); `ggml/src/ggml-cuda/{ggml-cuda.cu,mmvq.cu,qmm-switch.cuh}` (301L); `src/llama-context.cpp` (48L) |
| **Run 2** | `mimo-run2-repack-pred-kv-20261208T001302Z` | **1,681.6s (28m 02s)** | `+258.5s, +308.9s, +338.1s` | **8 CCs (6 new):** `backend.build_cpu_weight_repack`, `placement.build_weight_placement_planner`, `routing.build_expert_demand_predictor`, `engine.build_expert_residency_preloader`, `memory.build_prefix_state_cache`, `engine.build_batch_layout_mapper`, `factory.source_workbench`, `factory.lab_manager` | 3/3 (`labreq-340fb163...`, `labreq-f90fb6a8...`, `labreq-a548e529...`) | `ggml/src/ggml-cpu/{arch/arm/repack.cpp,repack.cpp}` (64L); `src/{llama-context.cpp,llama-moe-cache.h}` (27L); `src/llama-batch.cpp`, `tools/server/server-context.cpp` (112L) |

- **Total Distinct CCs Exercised:** **12** across 2 runs (**6/6** source candidates delivered autonomously, **6/6** sealed Spark Lab reports validated with `valid=True, problems=[]`).
- **Cross-Run Diff Disjointness:** **9 of 10** unique `llama.cpp` files touched across all 6 engines are completely disjoint (`src/llama-context.cpp` is the only shared file between Run 1C and Run 2B).
- **Spark Host Prerequisite Noted:** `tpc-spark-001`'s `spark-agent.service` returned clean, valid sealed reports with `outcome=failed` because `FACTORY_LAB_MIMO_MODEL` is not yet configured in that systemd unit's environment.
