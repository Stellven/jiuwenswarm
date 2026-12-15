# CC-FACTORY-01

| Field | Value |
| --- | --- |
| Task register and executor | [TASKS](../TASKS.md), Codex |
| Candidate | Private remediation branch `fix/cc-factory-288-289-290-reviewed-20261214` from M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593` with reviewed transplant `1b336d2cd45bb2ecf688bd7ec4b17a97c6ffe910` |
| Transplant sources | Reviewed implementation `e441ff5d90a1be091af29cab89681cc4ed2ba419` and remediation `a828e71795e2729886ad98f06d8129494145b204` |
| Scope | CCv2 discovery, Tier 3 profile gaps, Factory qualification, experimental lanes and enrolled RSI repair. Integrated remediation preserves the accepted TaskInput and intent across Scheduler revisions, resolves supplemental capsules through Scheduler inventory and reservations, and repairs release-scoped telemetry and same-campaign resume. |
| Publication remediation | On reviewed commit `e5739245d2da13dfb39b5904c3116862a9bd137b`, reconcile exact installed and qualified release identities, use the same measured-replay rule in Scheduler offers and admission, and reproduce the original lifecycle verdict in Planner replay. |
| Dependencies | Frozen CCv2 releases and the existing #109, #176 and #181 request, qualification and repair contracts, M2 Tier 3 diagnostics (#268), and the Cockpit catalog and intake (#291/#292) |
| Native records | [Acceptance](spec.md), [Plan](plan.md), [Work and evidence](tasks.md) |

**CC-FACTORY-01-IF-001@r2** extends CCv2 declarations with optional `profile_bindings`, using the schema in `jiuwenswarm/ccv2/schemas/cc.schema.json`. Pinned matrix slots resolve their exact sealed revision.

**CC-FACTORY-01-IF-002@r2** attaches a measured gap and intake pins to an existing Scheduler capsule request. The Factory result and registration remain the qualification authority. A campaign can offer a scoped qualified release for selection in a later task.

**CC-FACTORY-01-IF-003@r2** projects reconciled campaign commits and exact sealed release pins into `factory.cc-scorecard/1` for future Planner and Scheduler selection. RSI nominations carry the parent release and the trusted finding through an explicitly enrolled active repair node. Pool exhaustion parks the current Planner run. The campaign retries its retained TaskInput with refreshed eligibility from the host ledger and installed inventory.
