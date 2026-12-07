# Software Factory High-Throughput Cleanup â€” Live Working Status

**Branch:** `feat/factory-dec7-source-delivery-cleanup` (Draft PR `#83`, merged cleanly with `origin/M2` + PR `#82` `be5b55ac1`)
**Bluezone Worktree:** `/home/tcpuser01/worktrees/factory-dec7-cleanup` (port `19215` untouched)
**Invariant:** `delivered` (Lab Manager custody receipt) stays strictly distinct from performance `accept` (`VE-01`/`VE-02`).
**Untouched components (owned by teammates):** Planner (`#81`, Xiaoyang), Studio frontend, RSI packages.

## Completed & Verified Slices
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

## Next Slices (In Order)
- [x] **Wave C / Slice 2 â€” Scheduler Core (`SC-01`, `SC-03`â€“`05`, `SC-07` hook, `CC-06` roster/cache, `#76`):**
  - `node_finalize.deterministic_final` + `scheduler.auto_finalize_ready` (0 Scheduler LLM finalize turns for known typed plans).
  - In-process `scheduler.catalog()` cache + `cc_roster` pruning in `scheduler.py` & `scheduler_brief.py`.
  - Native `delivered` closure & multi-delivery branch independence (`controller.py`, `parallel_run.py`, `scheduler_actions.py`, `cli.py`).
  - Cross-run reuse dispatch hook (`SC-07`) + `scheduler_agent.py` token telemetry (`ME-01`).
- [ ] **Wave E / Slice 3 â€” Handoff Proofs & Walkthrough:**
  - Matched before/after trace (`test_throughput_before_after_trace.py`).
  - A1/A2/B1 collector pause/restart demo (`test_collector_pause_restart_demo.py`).
  - Cut list tied to exact diff + final PR `#83` ready for review.

- **Host-direct 0-LLM execution (`scheduler_direct.py`) & `agent_context` enrichment:** wired into `parallel_run.py` (`127/127` Wave C Scheduler tests passed).
