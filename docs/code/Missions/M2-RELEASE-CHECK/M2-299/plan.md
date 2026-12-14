# M2-299 · Implementation and verification

[Task and M2-RELEASE-IF-001 r1](TASK.md) · [Spec](spec.md) · r1, 2026-12-14

The off-path Linux service uses Python's standard library, public HTTPS Git
ref observation, a local SQLite database and a scoped advisory lock.
The unit runs under a dedicated account. No model or browser configuration
is embedded in the observer.

| Block | Responsibility and paths | Dependency |
| --- | --- | --- |
| M2-299/B01 | Canonical Git observation and serialized SQLite state in `deploy/factory/m2_release_poller.py` | Public Git metadata in deployment |
| M2-299/B02 | Dispatch fence, child adapter, receipt reconciliation and status in the same module | B01 and M2-RELEASE-IF-001 r1 |
| M2-299/B03 | Static host unit and deployment instructions in `deploy/factory/` | B01–B02 and the operator-installed adapter |
| M2-299/B04 | Installed outbound browser adapter, exact deployment pins and per-attempt resume | B01–B03, M2-RELEASE-IF-001 r1, and the scoped Cockpit browser worker |

SQLite transactions atomically replace pending observations and settle entire
campaign records. A new activation begins only after a successful current ref
sample. The latest observation replaces any pending one, including when the
ref moves back to a previously dispatched SHA. The current active campaign
continues independently. A reserved campaign without terminal evidence
requires reconciliation even if its process never started. This favors safety
over automatic retries after ambiguous dispatch.

| ID | Level and mapping | Fixture and expected result | Procedure from candidate root |
| --- | --- | --- | --- |
| M2-299/V01 | Block · B01 · AC-001/002 | Stub Git replies and local SQLite. Wrong or malformed refs are rejected. Pending observations coalesce and old SHAs retain provenance. | `PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 -m unittest -v tests.factory.test_m2_release_poller` |
| M2-299/V02 | Boundary · B02 · IF-001 r1 · AC-003/004 | Local test executable, simulated ref movement, child failures and reopened SQLite. The child receives exact identity, the poller records its receipt and exit, and restart never repeats fenced work. | Same offline suite, including the real local fixture subprocess and status invocation |
| M2-299/V03 | Boundary · B03 · AC-004 | Linux systemd unit parses with the declared executable, state directory, and service entry point. No unit is installed or started. | `systemd-analyze verify deploy/factory/ai4r-m2-release-check.service` |
| M2-299/V04 | Boundary · B04 · IF-001 r1 · AC-001/003/004 | Local subprocess with offline Cockpit responses. Verify terminal handoff, before-POST supersession, exact origin and deployment pin, GPU readiness, RSI deadline, and replay without a second POST after an uncertain request. Use the browser worker's Chromium suite for the UI boundary. | `python -m pytest -o addopts="" -q tests/factory/test_m2_release_poller.py tests/factory/test_m2_release_browser_adapter.py tests/factory/test_bluezone_release_gate.py` with the built Cockpit SPA and Playwright Chromium |

A live journey requires an exact matching deployment and an authorized GPU
window under #299.
