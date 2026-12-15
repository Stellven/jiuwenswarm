# M2 Bluezone release check

| Field | Value |
| --- | --- |
| Program, revision and coordinator | M2-RELEASE-CHECK r1, 2026-12-14, Codex |
| Source | [Issue #299](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/299), acceptance bullets 1, 3–5 as scoped by the requested poller assignment |
| PRD and architecture | N/A for this off-path deployment tool. Existing product and Factory contracts are consumed by the independently owned browser worker. |
| System verification and candidate | [M2-299](M2-299/TASK.md) covers the poller candidate containing this record. The live release-check journey belongs to the separately owned browser work. |

| Task | Bounded outcome | Executor | Required and dependencies | Native directory and progress |
| --- | --- | --- | --- | --- |
| [M2-299](M2-299/TASK.md) | Observe canonical M2, serialize release campaigns and provision a local outbound service | Codex | Required for #299. Linux, Python, Git, outbound public read and the browser adapter contract | [M2-299/](M2-299/) · [Verification](M2-299/tasks.md) |

| Source locator | Poller acceptance | Allocation |
| --- | --- | --- |
| Acceptance bullet 1 and assignment's canonical-ref constraints | M2-299/AC-001, AC-002 | Exact observed SHAs and one active campaign with persisted coalescing |
| Acceptance bullets 3–4 and assignment's restart constraint | M2-299/AC-003 | Terminal result custody and offline adapter boundary. Browser validation and live GPU acceptance are owned separately. |
| Acceptance bullet 5 | M2-299/AC-004 | Dedicated host service and credential-free observation. Local offline verification precedes any separately authorized activation. |

[M2-RELEASE-IF-001 r1](M2-299/TASK.md#m2-release-if-001-r1) connects the outbound poller to the Bluezone browser worker through its installed adapter. Boundary coverage is in [M2-299 verification](M2-299/tasks.md). Commissioning and live verification need an exact deployed candidate and a separately authorized window.

#344 advances the terminal envelope to r2. The [compatibility rules](M2-299/TASK.md#m2-release-if-001-r2) apply when reconciling receipts across the upgrade.
