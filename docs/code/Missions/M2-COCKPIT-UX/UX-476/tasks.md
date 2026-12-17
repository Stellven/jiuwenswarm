# UX-476 work and verification

[TASK](TASK.md) · [Acceptance](spec.md) · [Build plan](plan.md) · 2026-12-17

| Work | Acceptance | Block and check | Observed on the final candidate |
| --- | --- | --- | --- |
| T001 · Laptop read source | AC-001, AC-002 | B01, V01–V02 | PASS. The installed launcher read the public Bluezone envelope with operator actions disabled. The same endpoint returned `degraded_offline` when the configured source was unreachable. |
| T002 · Render recorded evidence | AC-001–003 | B02, V01–V03 | PASS. Four frontend regression tests passed. Two backend regressions passed, including the existing retained-file fallback. |
| T003 · Connected walkthrough | AC-001 | B03, V01 | PASS. The UI matched the live source with 26 diagnoses, 39 handoffs and one planner finding comparing two distinct runs across three workloads. Five API GETs returned 200. [Healthy screenshot](screenshots/rsi-healthy.png) |
| T004 · Disconnect and recover | AC-002 | B03, V02 | PASS. Both the RSI tab and panel showed Offline. Refresh retried the unreachable source. Overview and return navigation worked. Six API GETs returned 200. Restoring Bluezone returned all the live records. [Offline screenshot](screenshots/rsi-offline.png) |
| T005 · Fresh root | AC-003 | B03, V03 | PASS. The production investigation reader returned zero rows for an empty root. The reachable RSI service produced zero diagnosis and admission rows. The tab showed “No published diagnoses or cross-run findings yet.” Five API GETs returned 200. [Empty screenshot](screenshots/rsi-empty.png) |

The 16 browser API requests across V01–V03 were read-only. Edge recorded zero console errors, page errors, failed requests or failed API responses. Each launcher's successful requests produced access lines with zero logging errors or tracebacks. The earlier walkthrough on `27ff4e787` exposed a formatter exception on successful requests. The three screenshots above come from the repeat after that repair.

## Candidate and commands

Product commit `b48818d2c31334f50e1743488a7ccd02c9774b06` includes M2 `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06`. The Windows installer came from [PR #465](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/465) at `35867e1f789736d6f7fc496d71a885864aa0a764`. The clean local integration tree from `git merge-tree --write-tree` was `5e709e6cb34b37a8c982d488a88a9c3963bfb11e`. Windows 11 Pro build 26300, Python 3.12.10, Node 24.22.3, npm 11.21.3, FastAPI 0.168.2, Uvicorn 0.58.0, Playwright 1.66.0 and Edge 159.0.4402.55.

From `jiuwenswarm/channels/web/frontend`, run `npm ci --no-audit --no-fund`, `npm run build` and `npm run test:cockpit-day4`. This laptop used `pnpm dlx npm@11` to invoke npm. In the isolated integration source, run `.\scripts\install_factory.ps1 -Python (Get-Command python).Source` with the built frontend available. The installer produced `.\.venv\Scripts\factory-cockpit.cmd`. Point its supported `--dist` option at the candidate's built `dist` directory.

```powershell
$env:RSI_COCKPIT_READ_URL = 'http://<bluezone-tailnet-address>:19210'
.\.venv\Scripts\factory-cockpit.cmd --dist $dist
```

Open the installed root at `http://127.0.0.1:5175/`. Select **Simple Mode → Open Developer Cockpit → RSI**. Compare the rendered text with `GET /api/factory/cockpit/rsi/status` on the configured upstream. At 1440 × 900, capture the tab and record console errors, page errors, request failures and API response statuses. For V02 restart the launcher with the source set to the unused `http://127.0.0.3:5175`, click **Refresh RSI status**, then visit Overview and return to RSI.

For V03, give the production `InvestigationFeed` and `createCockpitServer` from `packages/software-factory-rsi/operations/cockpit/` the same new empty directory. Check `feed.read()` and bind the Node server with `{host: '::1', port: 5175, ipv6Only: true}`. Start the integration's Factory read server with `RSI_COCKPIT_READ_URL` unset and the fresh directory as `$freshRoot`.

```powershell
.\.venv\Scripts\python.exe -m deploy.factory.cockpit_tailnet_server --host 127.0.0.2 --port 5175 --rsi-url http://localhost:5175 --rsi-ops-dir $freshRoot
```

Set the installed launcher's read source to `http://127.0.0.2:5175` and repeat the same navigation. The final recovery command read the installed launcher's RSI status after restarting with Bluezone selected. It returned `live`, 26 diagnoses, 39 handoffs and one admission.

In the integration source, `python -m pytest -o addopts='' -o log_cli=false -q tests/factory/test_factory_cockpit_http.py::test_laptop_rsi_reads_published_status_only tests/factory/test_factory_cockpit_http.py::test_cockpit_full_offline_and_partial_file_fallback` passed both cases. Re-run affected checks after changing the launcher, read bridge or rendered RSI state.
