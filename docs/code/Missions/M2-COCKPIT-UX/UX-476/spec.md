# UX-476 acceptance

[TASK](TASK.md) · [Register](../TASKS.md) · Revision 1 · 2026-12-17 · `codex/rsi-laptop-476`

A laptop operator opens Developer Cockpit and selects RSI to see what the service learned, or which connection needs attention. [Issue scope and proof](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/476)

| AC | Source | Required observable outcome | Level |
| --- | --- | --- | --- |
| AC-001 | Walkthrough | In the installable Cockpit connected to Bluezone, the RSI tab reflects current service status and displays recorded diagnoses and cross-run findings with readable labels. The walkthrough has zero console and API errors. | Boundary and system |
| AC-002 | Failure bait 1 | With an unreachable RSI source, the tab explains how to reconnect, clears any live indication and leaves Cockpit navigation usable. Retained evidence is identified as such. | Boundary and system |
| AC-003 | Failure bait 2 | With a known fresh root containing zero investigations, the tab gives an explicit empty state. Unavailable or restricted evidence cannot establish an empty root. | Boundary and system |

Capture the built UI at 1440 × 900 for the healthy, disconnected and clean-slate cases. Use read-only operations throughout the laptop walkthrough. Deliberate service failure belongs to AC-002.
