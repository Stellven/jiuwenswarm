# CC-FACTORY-01

| Field | Value |
| --- | --- |
| Task register and executor | [TASKS](../TASKS.md), Codex |
| Candidate | `integration/cc-factory-288-289-290-m2-20261214` from M2 `36b18906529a9f6ab53b70c79c5140044010060f` |
| Transplant sources | Reviewed implementation `e441ff5d90a1be091af29cab89681cc4ed2ba419` and remediation `a828e71795e2729886ad98f06d8129494145b204` |
| Scope | CCv2 discovery, Tier-3 profile gaps, Factory qualification and future experimental lanes, including the adversarial follow-up on next-wave custody, lifecycle exhaustion and RSI repair routing |
| Dependencies | Frozen CCv2 releases and the existing #109, #176 and #181 request, qualification and repair contracts, M2 Tier 3 diagnostics (#268), and the Cockpit catalog and intake (#291/#292) |
| Native records | [Acceptance](spec.md), [Plan](plan.md), [Work and evidence](tasks.md) |

**CC-FACTORY-01-IF-001@r2** extends CCv2 declarations with optional `profile_bindings`, using the schema in `jiuwenswarm/ccv2/schemas/cc.schema.json`. Pinned matrix slots resolve their exact sealed revision.

**CC-FACTORY-01-IF-002@r2** attaches a measured gap and intake pins to an existing Scheduler capsule request. The Factory result and registration remain the qualification authority. A campaign can offer a scoped qualified release for selection in a later task.

**CC-FACTORY-01-IF-003@r2** projects host wave receipts into `factory.cc-scorecard/1` for future Planner and Scheduler selection. RSI nominations carry the parent release and the trusted finding for the existing proposal intake through an explicitly enrolled active repair node. Campaign commits bind the reusable dispatch ledger, and pool exhaustion parks the Planner.
