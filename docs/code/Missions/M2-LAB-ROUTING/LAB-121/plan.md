# LAB-121 · Implementation and verification

[Task](TASK.md) · [Acceptance](spec.md) · Revision 1 · 2026-12-16

| Block | Interface | Procedure and expected result |
| --- | --- | --- |
| B1 · Catalog and runner | LAB-IF-121 | V1 · Use bounded HTTP and mocked engine responses including empty chunks, an interrupted stream and a slow warm-up. Check raw values, ranges, timing sources, isolation and limits. |
| B2 · Manager, queue and evidence | LAB-IF-002, LAB-IF-003, LAB-IF-379, LAB-IF-121 | V2 · Run local mailbox, Store, HTTP, device and SQLite regressions. Check valid, damaged and mismatched reports, advisory schema coverage, restart, replay and baseline comparisons. |
| B3 · Consumers | LAB-IF-121 | V3 · Sort diagnostic values ahead of the baseline in Cockpit. Verify overview and detail retain the baseline. Run the Factory and deterministic replay workflow commands. |
| B4 · Integrated execution | LAB-IF-121 | V4 · Run the opt-in real CPU engine test with and without a local webhook. Check three reports, linked evidence, timing measurements, rebuild, restart and notification deduplication. |

Use temporary services, files and credentials. CPU results validate the
reporting path. They cannot establish production GPU performance.
