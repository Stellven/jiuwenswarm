# LAB-CONTROL-V04 implementation plan

B01 interfaces/planning: strict dataclasses, trusted catalog, pinned contract,
native LabManager draft and schema validation. B02 history/verification: protocol
plus local SQLite adapter; real report/admission ingestion, coverage checks,
historical or paired comparison. B03 targets/lifecycle: locked local queue and
leases, nonpreemptive aging, explicit idempotent cleanup/GC sideband. B04
source/service: immutable local Git snapshot, upstream release/compose/send,
local Scheduler/RSI facade and lease completion after cleanup receipt.

## Required verification

All V IDs below are prefixed `LAB-CONTROL-V04/`. Commands run from the repository
root in Linux with Git/CMake/Java/TLC, SQLite, pytest and repository Python
dependencies. Use `python -m pytest -o addopts= -p no:cacheprovider -q` followed by
the selections below. No Spark, GPU, remote account or Docker daemon is required
inside the test container. The CPU command adapter and lifecycle executor are
explicit offline stand-ins; the source, schema validation, Store, LabManager,
mailbox, authenticated HTTP transport and SHA ingestion are real local components.

| Check | Level; blocks; interfaces; acceptance | Fixtures / dependency mode | Expected result and threshold source | Pytest selection |
|---|---|---|---|---|
| V01 | BLOCK; B01; IF-001/002; AC-001/002 | Pinned format-2 contract, registered catalog and agreed plan; local real validator | Reject commands, missing gates, relaxed thresholds and missing required T3 hooks. Identical input yields identical sealed plan; no mandatory purpose order. Numeric values are synthetic frozen contract fixtures, never production thresholds. | `tests/factory/test_lab_control_policy.py` |
| V02 | BLOCK + BOUNDARY; B02; IF-002/003; AC-003/005 | SQLite WAL, actual report/admission and artifact bytes; local real | Reject incompatible baseline, wrong target, replayed run evidence, incomplete repeats and profiled speed. Each test/request/arm is checked separately; unavailable is never zero. SHA ACK must hash Factory bytes. Bounds come only from the pinned fixture contract and sealed plan. | `tests/factory/test_lab_control_history.py` |
| V03 | BLOCK + BOUNDARY; B03; IF-002/003; AC-004/005 | Two targets, controlled clock, actual mailbox directives; local real with explicit deletion stand-in | Exclusive team-pinned leases, optional spillover, priority and configured max-wait aging; exact idempotency; only infra failure quarantines. Reject cleanup for another execution; protect active/frontier/baseline/shared resources and unsynced evidence. | `tests/factory/test_lab_control_targets.py` |
| V04 | BOUNDARY; B02/03/04; IF-001/002/003; AC-001/003/004/005 | Frozen Git repository, real Store and both mailbox/HTTP fixtures | Dirty mutable checkout and caller response edits cannot alter frozen source. Delivery/reply retries cannot duplicate work or free a lease early. Failed/cancelled executions need bound teardown ACK; current-run evidence controls GC. | `tests/factory/test_lab_control_service.py` |
| V05 | SYSTEM; B01–04; IF-001/002/003; AC-001–006 | Toy CPU engine with real Git reconstruction and command execution; local mailbox and authenticated HTTP | Complete source → screening → diagnostic → paired acceptance → discard/GC loop. Real measured paired samples, frozen fixture thresholds, SHA ingestion and bound cleanup. No claim of production speed or live image deletion. | `tests/factory/test_lab_control_e2e.py` |
| V06 | SYSTEM regression; B01–04; IF-001/002/003; AC-006 | Unchanged origin/M2 tests and all additive tests; local real | Every requested case passes, zero required skips; 100% is the user's explicit acceptance criterion. A reproduced upstream failure remains FAIL rather than an exclusion. | `tests/factory/test_lab*.py tests/factory/test_e2e_factory_pipeline.py` |

Interface IDs in this table mean `LAB-IF-001/002/003@r1`, owned by TASK.md.
Retain candidate manifest, exact expanded commands, environment, counts and raw
log locations in tasks.md; stale results are superseded explicitly after fixes.
Windows source checkout is read-only; a temporary Git archive preserves upstream
LF bytes and executable modes, with only the additive files overlaid. No test
assertions or upstream files are changed to accommodate the host.

Review diff names/stat against origin/M2, whitespace, exact runtime counts and
limitations. Native tasks records actual outcomes. Production storage and
restart/lease recovery are host adapter decisions pending Saurav.

B05 and V07 cover AC-007 through LAB-IF-003. The Manager seals the compiled
archive and assembles the AMD64 release. The Agent verifies either the locally
staged layer or the direct candidate path and launches the stock, candidate,
opt-out and promoted warmed processes through the shared verifier. The
requested pytest selection exercises the package and returned evidence with
real local subprocesses serving mock llama-server responses, alongside the
existing warmed, paired and offline reliability regressions.
