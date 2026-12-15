# Bluezone release gate work and evidence

Candidate base `3f4c70d38` from the isolated `canonical/M2` checkout. Verification used Python 3.12.16, Node 24.13.0 for RSI, the existing frontend dependencies, Playwright 1.65.3 and the installed Chromium 1255 browser. All verification here is offline or read-only.

| AC | Verification and result |
| --- | --- |
| UX-299/AC-001 | The focused pytest suite passed its out-of-order merge and durable superseded-state regression. This result belongs to the original worker checkout. The combined candidate delegates scheduling to the outbound poller. |
| UX-299/AC-002 | TypeScript and Vite built the SPA. The focused suite ran the actual Intent Compiler CLI with the private Q4_K_M target and verified one fixture-authored source-only contract with zero findings. The local M2 Planner admitted the contract and the runtime pin/count check rejected duplicate delivery routes. No live Planner synthesis or GPU work ran. |
| UX-299/AC-003 | Focused offline tests passed campaign-lease isolation, missing and invalid evidence, and real RSI journal acceptance, rejection and idempotency. A missing RSI decision produced a pending result. Live measurements and a live RSI decision are pending commissioning. |
| UX-299/AC-004 | The three Playwright fixtures are retained for local offline verification. The local Chromium process failed before navigation because sandboxed socket shutdown returned EPERM. Automatic approval for the same offline command outside the sandbox returned `approval request failed`. Cloud desktop tools were unavailable. No fixture result is reported as a browser pass. |

## Commands and observed limits

- `python -m pytest -o addopts='' -q tests/factory/test_bluezone_release_gate.py -k 'not offline_browser'` with the isolated data directory and Node 24. Six passed. The three Chromium cases were exercised separately and all stopped at browser startup.
- `node jiuwenswarm/scripts/generate-agent-folders.js`, followed by `node node_modules/typescript/bin/tsc` and `node node_modules/vite/bin/vite.js build` in the frontend. The build passed with existing chunk warnings.
- `verify_compiler.py doctor` passed. The compiler and generalization drives passed. The Planner handoff recipe could not read the named `origin/M2` ref in this isolated clone. The focused Q4_K_M test invoked the local M2 Planner admission with the actual compiled bytes.
- `run_tlc.py --all` with the installed Temurin 17 and TLC JAR passed eight checks with 127 distinct states each. It reproduced the skill's open `DeliveryObligationConsistent` source-only counterexample at 94 states. The release path checks its source-only policy and delivery bound before handoff.
- The adjacent `test_bluezone_e2e_handoff_239.py` gave two passes and six compiled-launch failures on both the candidate and the clean base, with the fixture launch list empty. The existing Tailnet TestClient smoke timed out in the sandbox. No corresponding suite pass is claimed.

## Live status

No live campaign, GPU use, push, remote comment, deployment or restart was performed. The existing Q4_K_M file was hashed and its GGUF metadata was inspected read-only. [Provisioning](../../../../../deploy/factory/m2-release-check.md) records the installed adapter, deployment identity, model, RSI and operator-custody requirements.

## Final #299 integration

The integration starts at `0c587a2c7` with #303 ancestor `b9fe23152`. The earlier results above remain historical.

| AC | Current verification |
| --- | --- |
| UX-299/AC-001 | Poller and adapter fixtures covered canonical recheck, queued SHA coalescing, ambiguous POST custody and replay with the original install pin. |
| UX-299/AC-002 | Clean-build fixtures covered the fresh checkout, offline install, lock and asset digest verification, and tampered manifests. Browser submit proof required the full pin. ASGI verified the same-SHA preflight and terminal identity gates. |
| UX-299/AC-003 | Stock-only, unpaired and parity-disqualified evidence failed before RSI handoff. Native accept/reject decisions and pending RSI evidence were exercised. |
| UX-299/AC-004 | Chromium failed at startup before all three journeys. Playwright reported `TargetClosedError`, with `content/browser/sandbox_host_linux.cc:41` reporting `shutdown: Operation not permitted (1)` and exit signal `SIGTRAP`. Hosted offline CI is configured and has yet to run for this revision. |

From the integration checkout, run the following with Python 3.12.16, Node
24.13.0 via `RSI_TEST_NODE`, Playwright 1.65.3 and Chromium 1255. Set
`BLUEZONE_TEST_DIST` to the copied SPA build from the browser candidate.
Keep `TMPDIR`, `JIUWENSWARM_DATA_DIR` and pytest's base temp outside the source
checkout for native RSI workspace isolation.

```sh
python -m pytest -o addopts="" -o log_cli=false -q --tb=short \
  tests/factory/test_m2_release_poller.py tests/factory/test_m2_release_browser_adapter.py \
  tests/factory/test_bluezone_release_gate.py
```

The sandbox run used the staged polling-selector wrapper for in-process ASGI
and produced 62 passes, 8 subtest passes and 3 Chromium setup errors. #299
remains open for the authorized release journey and the clearance specified in
[commissioning](../../../../../deploy/factory/m2-release-check.md#commissioning).

## #344 fixed-Q4 correction

The corrective patch applies to #309 `686b303f1b5af0fec4a09225401c4a012fa0f250`, with canonical base `3f4c70d3`. AC-002 and AC-003 passed in the in-process Cockpit, managed worker, native evidence and RSI fixtures. The generated browser request fixture uses the existing prompt with C/D/R 8/1/8. AC-004 is pending the orchestrator's exact Chromium run. TypeScript and Vite built the SPA with the existing lockfile and Node v24.23.0.

Run from the isolated patch root. Here `verify` is the private scratch directory containing `home`, `tmp`, `data`, the built SPA in `dist` and the local `offline_selector.py` test shim for sandboxed asyncio polling.

```sh
export HOME="$verify/home" TMPDIR="$verify/tmp" JIUWENSWARM_DATA_DIR="$verify/data"
export PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$PWD:$verify" BLUEZONE_TEST_DIST="$verify/dist"
export RSI_TEST_NODE=/home/tcpuser01/.local/share/rsidemo/operations/bin/node
/home/tcpuser01/jiuwenswarm-m2/.venv/bin/python -m pytest -o addopts="" -p no:cacheprovider \
  -p offline_selector -o log_cli=false -q --tb=short \
  tests/factory/test_bluezone_release_gate.py tests/factory/test_m2_release_poller.py \
  tests/factory/test_m2_release_browser_adapter.py tests/factory/test_bluezone_user_case_e2e.py \
  tests/factory/test_variant_matrix.py \
  -k 'not offline_browser and (not test_bluezone_user_case_e2e or managed_batch_recovery or managed_release_wave)'
```

Observed 116 passes and 8 subtest passes. The Factory CI test list separately produced 165 passes and 10 failures. The same 10 cases failed on the exact unpatched #309 in this sandbox. Six compiled-arm fixtures recorded empty launch lists and four OCI fixtures failed opening local sockets. Hosted CI and live evidence are unverified.
