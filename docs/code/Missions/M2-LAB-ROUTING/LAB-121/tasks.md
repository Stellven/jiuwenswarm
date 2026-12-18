# LAB-121 · Work and evidence

[Task](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-16

| Work | Acceptance | Verification |
| --- | --- | --- |
| Probe discovery and execution | AC1–3 | V1 passed 59 tests. A 1000 ms first request preceded the measured 10, 20 and 30 ms fixture. Median 20 ms, range 20 ms and sample CV 50% survived indexing. A tokenless stream produced no client TTFT. |
| Source, queue and evidence | AC4–6 | V2 passed 812 tests. Both Agent and Manager rejected a mismatched source. Rebuilding SQLite preserved only the valid report. A queued request retained its admitted settings after a catalog change. |
| Baseline consumers | AC5 | V3 passed 66 Cockpit tests including Chromium and the #425 regressions from #438. A diagnostic row at 3 ms sorted first. The overview and detail views both retained the 136 ms baseline. |
| End to end | AC1–5 | V4 passed twice. The real engine returned 12 tokens and all three timings. Each variance series had five measured samples after warm-up. The source link and measurements survived restart and rebuild. Three local webhook deliveries stayed deduplicated. |

## Candidate and environment

Base M2 `4d54047e319ba40023113ed438a1601ea2922d95` includes #438.
The code, test and schema diff has SHA-256
`2df508be4cdaf0f7e6d19a02fa75ca171edc010011c571905d45ba4004e6578a`.
Reproduce with `git diff --binary --abbrev=9 4d54047e3...HEAD -- '*.py' '*.schema.json' | sha256sum`.
Linux aarch64, Python 3.12.3, pytest 9.2.0, Node 22.24.0.

## Reproduction

Use Bash at the repository root. Run the [Factory workflow](../../../../../.github/workflows/factory-ci.yml)
test steps with their respective dependencies. The local Cockpit build used
`npm ci --prefer-offline --no-fund --no-audit` and `./node_modules/.bin/vite build`
in `jiuwenswarm/channels/web/frontend`. Factory passed 310 tests. Deterministic
replay passed four with the live Bluezone frontend gate skipped as configured.
V1 also ran in the Factory workflow environment using `PYTHONPATH=.`.

The wider suites used the local Factory test environment with Playwright
Chromium and temporary HTTP workers, mailboxes and SQLite stores.

```bash
export BLUEZONE_LIVE=0 BLUEZONE_LIVE_E2E=0 PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH=.:jiuwenbox/src
run_lab_checks() {
  python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra "$@"
}
run_lab_checks tests/factory/test_{lab_rsi_features,spark_diagnostic_runners,lab_diagnostic_source}.py
run_lab_checks \
  tests/factory/test_{lab_async_gateway,lab_compiled_abi,lab_compiled_contracts,lab_compiled_delivery,lab_concurrent_reads}.py \
  tests/factory/test_{lab_control_e2e,lab_control_history,lab_control_policy,lab_control_service,lab_control_targets,lab_deploy_spark}.py \
  tests/factory/test_{lab_device_dispatch,lab_device_experiments,lab_device_heartbeat,lab_device_queue,lab_device_v2}.py \
  tests/factory/test_{lab_discord_notifications,lab_dispatcher,lab_dispatcher_manager,lab_evidence,lab_forwarded_http_e2e,lab_http}.py \
  tests/factory/test_{lab_manager,lab_manager_e2e_issues,lab_manager_readiness,lab_measurement_index,lab_model_routing,lab_observed_report}.py \
  tests/factory/test_{lab_protocol_schemas,lab_queue_api,lab_queue_storage,lab_report_context,lab_report_receipts,lab_report_subject_notifications}.py \
  tests/factory/test_{lab_report_wait,lab_sol_integration,lab_source_models,spark_command_adapter,spark_engine_routes}.py
COCKPIT_TEST_BUILT_SPA=1 run_lab_checks --confcutdir=tests/factory \
  tests/factory/test_{cockpit_tailnet_server,cockpit_benchmark_provenance,factory_cockpit_http,cockpit_issue_425}.py \
  tests/factory/test_cockpit_ux_e2e.py::test_issue_425_quant_kv_batch_progress_and_bridge_quota_banner
```

The first V2 run exposed missing RSI advisory coverage in the protocol
fixture and JSON schema. The same test failed against unmodified M2.
The updated test posts an actual advisory, checks every sender and message
kind, and verifies that the thread remains reported. The runtime permissions
are unchanged. After rebasing on #438, the V2 suite ran in four groups with
separate temporary directories. Applying the patch to a clean export of the relevant M2 files
and running V1 plus `tests/factory/test_lab_protocol_schemas.py` in the
Factory workflow environment passed all 60 tests.

For V4 set `FACTORY_LAB_E2E_LLAMA_SERVER` and `FACTORY_LAB_E2E_MODEL` to
the local assets per the [operator guide](../../../../../deploy/lab_agent/README.md#investigate-an-existing-lab-report).
Use an isolated temporary home and loopback HTTP only.

```bash
export CUDA_VISIBLE_DEVICES='' HF_HUB_OFFLINE=1 NO_PROXY=localhost,127.0.0.1
for hook in 0 1; do
  FACTORY_LAB_E2E_DISCORD=$hook run_lab_checks -s tests/factory/test_lab_rsi_live_e2e.py
done
```

The engine was llama.cpp `ba3c05f`, SHA-256
`93104a3f1294288c66cd857c138cdd03c9a74db3d09cde1e0c2c06c9a99b7197`.
The one-layer F32 GGUF used the llama.cpp SPM vocabulary and synthetic
weights from NumPy seed 121, SHA-256
`8faaa2aa108a1f67b516612bcf98539c6ea0acee496a12ff1c95da4289bc6b02`.
These runs check measurement and delivery. Nsight reported unavailable.
No live Bluezone, GPU, production mailbox or external webhook was used.
