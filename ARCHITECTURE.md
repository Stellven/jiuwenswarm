# Inference Engine Software Factory — System Architecture

> **Purpose:** One-page map of how the frontend, backend, Planner, Scheduler, Builder CCs, Labs (Bluezone PC + DGX Spark), and RSI fit together — with exact entry-point files, shared receipts, and module ownership.

## End-to-End Pipeline

```mermaid
flowchart LR
    UI["1. Cockpit UI<br/>(React SPA + Playwright)<br/>:19210"] -->|POST /continuous-runs/fresh-bluezone| EXEC["2. Wave Executor<br/>gui_wave_executor.py<br/>fresh_bluezone.py"]
    EXEC -->|Qualification + op-profile-sm89.md| PLAN["3. Intent & AI Planner<br/>intent_compiler.py<br/>ai_planner.py + TLC"]
    PLAN -->|graph.json + selection.json| SCHED["4. Controller & Scheduler<br/>controller.py / scheduler.py<br/>node_check.py / Builder CCs"]
    SCHED -->|Verified diff --git + custody| LAB["5. Lab Execution<br/>Bluezone: gui_wave_lab.py<br/>Spark: lab_http.py / lab_mailbox.py<br/>(Unifying under #379)"]
    LAB -->|lab-report.json + kernel-profile.json| READBACK["6. Cockpit Readback<br/>cockpit_adapters.py<br/>LiveBenchmarkingPage.tsx"]
    LAB -->|wave-result.json + receipts| RSI["7. RSI Closed-Loop<br/>#239 / #230 / #290"]
    RSI -->|Prior findings & tactic scorecard| PLAN
```

## The 6 Runtime Boxes & Where They Live

| Layer | Primary Files | Inputs → Persisted Outputs | Current Owner(s) |
| :--- | :--- | :--- | :--- |
| **1. Cockpit UI & Playwright UX** | `jiuwenswarm/channels/web/frontend/src/features/factoryRuns/`<br>`tests/factory/test_cockpit_playwright_ux.py` | Operator prompt, target profile (`bluezone-sm89`, `spark-gb10`), shape (`2x1x1`, `4x1x4`) → `POST /api/factory/cockpit/continuous-runs/*` | `@ERHUTUZI123`, `@Muxite` (`#281`) |
| **2. Wave Executor & Qualification** | `jiuwenswarm/factory/gui_wave_executor.py`<br>`jiuwenswarm/factory/fresh_bluezone.py` | Runs dual-GPU paired stock+seed qualification, attaches verified `seed-kernel-profile.json` → `wave-request.json`, `op-profile-sm89.md`, `gui-cuda-op-profile` | `@Muxite` (`#248`) |
| **3. Intent Compiler & AI Planner / TLC** | `jiuwenswarm/factory/intent_compiler.py`<br>`jiuwenswarm/factory/ai_planner.py`<br>`jiuwenswarm/factory/tla_check.py` | Natural operator intent + ontology (`#396`, `#397`) + measured profile → `contract.yaml`, `graph.json`, `selection.json` | `@zihan` / Intent team (`#395`, `#396`, `#397`) |
| **4. Controller, Scheduler & Builder CCs** | `jiuwenswarm/factory/controller.py`<br>`jiuwenswarm/factory/scheduler.py`<br>`jiuwenswarm/factory/node_check.py`<br>`jiuwenswarm/factory/ccs/`<br>`jiuwenswarm/server/runtime/codex_subscription/factory_api.py` | Executes `inspect_engine` → `integrate_*` (`backend.build_cuda_decode_optimizer`) → `deliver_*` via `:18768` parallel model bridge → verified `diff --git` patches | `@Muxite` (`#132`, `#288–#290`), `@sakets-dev` |
| **5. Lab Execution (Bluezone PC + DGX Spark)** | **Bluezone PC (2× RTX 4080 SUPER):** `jiuwenswarm/factory/gui_wave_lab.py`<br>**DGX Spark (GB10):** `jiuwenswarm/factory/lab_http.py`, `lab_mailbox.py`<br>**Profiling:** `jiuwenswarm/factory/kernel_profile.py` | Compiles candidate `llama-server` binaries, runs screening (`#284`, `#285`, `#226`) + paired stock parity (16/16) + Tier-3 `nsys`/`ncu` (`#268`) → `lab-report.json`, `*-leaderboard.json`, `kernel-profile.json` | Interim shared coverage: `@Muxite`, `@PennXue` (`#268`, `#228`), `@sakets-dev` (`#226`, `#284`, `#285`) — unifying under `#379` |
| **6. RSI Closed-Loop & Cockpit Readback** | `jiuwenswarm/factory/cockpit_adapters.py`<br>`jiuwenswarm/factory/component_seals.py` | Feeds wave receipts & flat/failed outcomes into RSI (`#239`, `#230`), updates CC scorecard (`#290`), serves truthful live/historical state + blockers to Cockpit | `@Saurav` (`#239`, `#230`), `@Muxite` (`#248`, `#281`) |

## Important Clarifications for Every Teammate

1. **Labs run on BOTH Bluezone PC and DGX Spark:**
   - Today, Bluezone PC (`2× RTX 4080 SUPER`, `bluezone-sm89`) runs locally via `gui_wave_lab.py` while DGX Spark (`GB10`, `spark-gb10`) uses the remote Lab Manager (`lab_http.py` / `lab_mailbox.py`).
   - Issue `#379` unifies both hardware pools behind one shared multi-GPU `LabManager` queue and dispatcher.
2. **Frontend truthfulness:**
   - Cockpit must never fabricate defaults (e.g., hardcoded `52 ms` TTFT) or hide blockers behind `status: "running", error: null`. All displayed metrics trace directly to `lab-report.json`, `wave-result.json`, and `factory.sqlite` receipts.
3. **Production services on Bluezone (`tpcbluezone2`):**
   - Cockpit: `cockpit-tailnet-19210.service` (`http://100.95.174.50:19210/`) running from `/home/tcpuser01/jiuwenswarm-m2` (`M2`).
   - Studio Model Bridge: `factory-studio-model.service` (`http://127.0.0.1:18768/healthz`) running `jiuwenswarm.server.runtime.codex_subscription.factory_api` from `/home/tcpuser01/jiuwenswarm-m2` with `FACTORY_BRIDGE_CONCURRENCY=4` and OpenAI `parallel_tool_calls`.
