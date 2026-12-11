# CC-247 Big-Jump builder capsules

| Field | Value |
| --- | --- |
| Task ID, revision and date | CC-247, revision 1, 2026-12-11 |
| Parent and executor | [TASKS](../TASKS.md), Codex |
| Required scope | Create the MoE and Mamba2 fusion builders and M6 rollback builder, register and seal them, test loader and dynamic Scheduler admission, update CI, commit and retain the receipt. |
| Source | [Issue #247 deliverables 1–2](https://github.com/Stellven/jiuwenswarm/issues/247), [Issue #227 M6 scope](https://github.com/Stellven/jiuwenswarm/issues/227), and the user-specified capsule and CI requirements. |
| Branch and base | `feat/bigjump-ccs-247` from M2 `a888e5b1244362693dd1dbf7afa45fb31904d174` |
| Implementation paths | Factory capsule bundles and atlas, native source tools, reseal CLI and catalog, Factory CI and tests. |
| Scope boundary | Engine integrations are future Actor work. Issue #247's 64-delivery Run 5 is outside this task. |

| Native artifact | Authority |
| --- | --- |
| This directory | Sole feature directory |
| [spec.md](spec.md) | Acceptance |
| [plan.md](plan.md) | Build and verification |
| [tasks.md](tasks.md) | Progress and evidence |
| `/home/tcpuser01/studio-runs/bigjump-ccs-pr/` | Requested receipt and raw CI output |

## CC-247-IF-001@r1 named first releases

The reseal CLI provides a named `factory-cc-migration/1` ledger. A first-release row uses explicit null predecessor fields and a sealed `to_release` digest, version, file inventory and reason. The Capsule Catalog consumes the row to seed an unpinned path, preserving existing pins and the digest-chain rules for advances. A missing or invalid digest is ignored by the catalog. The CLI rejects an existing destination and an unchanged pinned release. Retrying after creation requires an intentional migration from the pinned release. This is an offline file interface with no service timeout or cancellation protocol. The sealed host remains the authority on bundle bytes. The catalog and host boundary is exercised by CC-247/V02.

## Dependencies and change record

| Dependency or change | Condition and affected work |
| --- | --- |
| CCv2 loader, native host and DeepAgent roles | Existing M2 entry points provide declaration, sealing and role validation for B01–B02. |
| Scheduler dispatch and task authority | An admitted node final, a frozen binding and grants for source inspection precede Actor kit admission in B02. |
| CC-247-IF-001@r1 | New first-release branch for named ledgers. Existing digest-chain migration behavior is retained. Provider paths are `scripts/factory/reseal_capsules.py` and `jiuwenswarm/gateway/channel_manager/web/capsule_catalog.py`. |
| Remaining source decisions | None for the capsule delivery. Future engine targets need their own integration and runtime evidence. |
