# Build plan for the laptop RSI tab

[TASK](TASK.md) · [Acceptance](spec.md) · Revision 1 · 2026-12-17 · `codex/rsi-laptop-476`

Build against M2 `ff5d4c88b`. The Windows desktop launcher is supplied by the separate installer PR. Use the built React/TypeScript Cockpit, its Python ASGI server and the existing Bluezone read service. Serve the laptop UI on 127.0.0.1:5175. No GPU job, model call or new storage is required.

| Block | Change | Dependency and check |
| --- | --- | --- |
| B01 | Connect the laptop read path to the public upstream RSI envelope. Propagate the provider’s status, recorded rows and evidence availability. Treat timeouts, upstream disconnects and invalid payloads as degraded. Keep privileged controls local to their owner. | [UX-476-IF-001](TASK.md#ux-476-if-001), RSI bridge and laptop launcher. Check the connected boundary in V01 and V02. |
| B02 | In the existing Cockpit shell and RSI deck, derive the badge, diagnosis entries and learning summaries from recorded observations. Distinguish live, retained, offline and empty states and give the operator a recovery action. | Existing snapshot and B01. Check the built view in V01–V03. |
| B03 | Build the candidate and run the operator journey through the launcher. Store only the screenshots and reproduction details needed for #476. | B01, B02, #465 launcher, reachable public Bluezone status, isolated empty root. |

| Check | Procedure and expected outcome |
| --- | --- |
| V01 · live | Build the frontend with the repository lockfile. Launch the laptop Cockpit and select RSI, connected to the published Bluezone Cockpit whose native RSI listener is on port 19207. Compare the view with the current public status, diagnosis entries and cross-run evidence. Capture 1440 × 900 and count browser console errors, page errors and failed API responses. |
| V02 · disconnected | Point the laptop at an unreachable RSI source. Open RSI and another Cockpit tab. Verify the status names the disconnection and a practical remedy, with no live badge or stale success. Capture at the same viewport. Check recovery after selecting a working source. |
| V03 · fresh root | Run the actual RSI status producer against an isolated fresh root with zero investigations. Verify the read result and the explicit empty state in the built tab. Preserve the mode and data provenance in the screenshot evidence. |

Use the registered [work matrix](tasks.md) to record exact commands, candidate, dependencies and outcomes. A fixture may diagnose a rendering issue. Live Bluezone acceptance requires a real read. If #465 is still open, check its launcher in an isolated integration build and record that distinction. The checks exercise read-only behavior and leave the shared lab operational.

## Integration update after the first walkthrough

M2 gained the three-step view in #477. Repeat V01–V03 from the installed landing page through **Simple Mode → Open Developer Cockpit → RSI**. The first walkthrough also exposed a Uvicorn formatter error in the launcher console on successful GETs. Use the already-redacted access message in the standalone Cockpit, then check both the browser and the launcher logs on the final candidate. The issue scope and read interface are unchanged.
