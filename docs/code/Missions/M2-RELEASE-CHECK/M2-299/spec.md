# M2-299 · Acceptance

[Task](TASK.md) · [Register](../TASKS.md) · r1, 2026-12-14

The Bluezone operator can inspect which exact public M2 revisions were observed,
which check is still active and which revisions were replaced in the queue.

| ID | Source | Observable criterion | Level |
| --- | --- | --- | --- |
| M2-299/AC-001 | Issue acceptance 1, assignment's canonical-ref constraint | Only full 40-digit SHAs from the canonical public `refs/heads/M2` are accepted. Ref failure cannot release a stale pending SHA. | Block |
| M2-299/AC-002 | Issue acceptance 1 | At most one campaign is active. Persist the latest pending SHA and each superseded SHA's replacement. M2 changes leave active work alone. An already dispatched SHA cannot cause a second request. | Block |
| M2-299/AC-003 | Issue acceptance 3–4, assignment's restart constraint | Persist identity before dispatch. On missing or invalid terminal proof, retain the dispatch fence across restart. Exact matching terminal receipts retain verdict and provenance and allow progress after a fresh ref observation. | Boundary |
| M2-299/AC-004 | Issue acceptance 5 | Provide an inactive Linux systemd unit and a local status command. The observer needs no GitHub credentials, runner registration or listener. The static executable receives validated SHA data only. | Boundary |

Repeated samples of the same head are deduplicated. Changes between samples
are outside the poller's observation window. Real browser, lab and RSI
validation belong to the worker described in [M2-RELEASE-IF-001 r1](TASK.md#m2-release-if-001-r1).
