# UX-476 · Laptop RSI tab

[Mission register](../TASKS.md) · Revision 1 · 2026-12-17 · Executor Saurav with Codex

[Issue #476](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/476) owns the read-only laptop walkthrough and both failure cases. The integration uses the Factory Cockpit, the RSI bridge, the existing RSI service, and the desktop launcher supplied by [#465](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/465). Installer packaging belongs to #465. The issue introduces no new model call or PRD obligation.

Branch `codex/rsi-laptop-476` was planned on M2 `ff5d4c88bcd208dfa940a474e8b015a7003afea8` and integrated on `9062394cc99d2eb8bdd7c4f788d912d15fa2ec06` after the three-step view landed. Its registered directory is `docs/code/Missions/M2-COCKPIT-UX/UX-476/`. [Acceptance](spec.md) · [Build plan](plan.md) · [Work and evidence](tasks.md) · [Browser captures](screenshots/)

### UX-476-IF-001

Revision 1. A laptop may explicitly select an upstream Factory Cockpit as a read source for Loop 3. It consumes the upstream public `GET /api/factory/cockpit/rsi/status` envelope, including bridge status, summary, diagnosis rows and available evidence. The existing direct RSI service and retained-file modes remain supported. The source selects a bounded, read-only GET. Operator credentials and mutation authority stay on the owning machine. The consumer preserves degraded and unavailable states, including malformed or failed responses. Missing optional detail is unknown. No persistent data migration is required. V01 and V02 exercise the boundary.

### Dependencies and changes

The closed-loop live check needs a reachable Bluezone read service and the installable launcher from #465. V03 needs a known fresh RSI root. The selected deployment and launcher revisions belong in [tasks.md](tasks.md). Revalidate affected journeys after a change to either the status contract or launcher wiring.
