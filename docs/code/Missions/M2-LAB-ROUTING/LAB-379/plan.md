# LAB-379 · Design and verification

[Agreement](TASK.md#lab-if-379-r2) · [Acceptance](spec.md) · [Evidence](tasks.md) · Revision 2 · 2026-12-16

## Factory dispatcher

- B1 implements the queue and Cockpit snapshot using SQLite transactions,
  unique GPU leases and a per-job process lock to distinguish live claims from
  abandoned work. Reopening the queue reconciles interrupted work on dispatch.
- B2 connects the queue to Bluezone's existing UUID lock files and Spark's
  report-producing Lab Manager flow. An interrupted Spark send reuses the job
  ID as its idempotency key. A crashed local runner without a receipt fails on
  reconciliation because replay could duplicate execution.

| Check | Scope | Fixture and expected result |
| --- | --- | --- |
| V1 | B1 · AC2, AC3, AC4 | Temporary SQLite queues, concurrent callers, a subprocess and controlled runners. Observe priority/FIFO, exclusive leases, failure cleanup, recovery and status. |
| V2 | B2 / LAB-IF-379 · AC1, AC2, AC3 | Provisioned temporary flock files and a fixture mailbox with real Lab Manager logic. Observe profile routing, all-or-nothing device acquisition, idempotent publication and validated terminal receipts. |

## Manager integration

| Block | Design and dependencies | Check and expected result |
| --- | --- | --- |
| B01 | `deploy/lab_agent/device_queue.py` stores the sequence, request identity, attempt generation and reservations in SQLite. | V01 · AC-001, AC-003. Race independent connections. One lease wins. Stale generations, early retries and superseded targets cannot reclaim a job. |
| B02 | The command worker in `jiuwenswarm/factory/lab_agent.py` samples the GPU through `lab_device.py`. The mailbox validates readings and serializes closure with acceptance. | V02 · AC-002, AC-003. Exercise role checks, stale and unknown observations, physical contention and a concurrent claim against a local mailbox. Exactly one of closure or acceptance wins. |
| B03 | The Manager and `deploy/lab_agent/device_dispatch.py` combine B01 and B02 with sealed delivery eligibility. It stages bytes before publishing to a receiver. | V03 · AC-001 to AC-003. Submit mixed profiles to local workers. Verify compatible assignments, restart and safe failover. Assemble a compiled fixture with an offline OCI exporter. Verify the release blobs and one runtime publication. |
| B04 | `jiuwenswarm/factory/cockpit_adapters.py` projects the B03 response for the Factory runs Lab panel. | V04 · AC-004. Use a simulated Manager response, FastAPI TestClient and Chromium. Check per-device owners, shared counts, offline and unknown values and legacy responses. |
| B05 | The Spark backend verifies the Manager admission before releasing the Factory lease. Bluezone holds its UUID lock across the command launch. | V05 · AC-002, AC-003, AC-005. Submit three jobs across two Spark workers, collect a report and reuse capacity. Exercise bad receipts, outages, restart, full queues, legacy mailboxes and local lock contention before launch. |

## Reproduce

Run from the repository root on Linux with the Factory CI Python dependencies,
Playwright Chromium and the built Cockpit SPA. Use Node 22 for the frontend.
The two Factory suites cover the priority dispatcher and its Manager handoff.

```bash
(cd jiuwenswarm/channels/web/frontend && npm ci && npm run build)
export PYTHONPATH=.:jiuwenbox/src BLUEZONE_LIVE=0 BLUEZONE_LIVE_E2E=0 COCKPIT_TEST_BUILT_SPA=1
python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -rs \
  tests/factory/test_lab_dispatcher{,_manager}.py \
  tests/factory/test_lab_device_{queue,heartbeat,dispatch,experiments,v2}.py \
  tests/factory/test_cockpit_device_queue.py
```

The tests use temporary stores and simulated GPU readings. A missing browser
build skips a required rendering check. Before enabling dispatch on a real
fleet, verify every enrolled target's UUID and heartbeat with the
[operator procedure](../../../../../deploy/lab_agent/README.md#shared-gpu-dispatch).
