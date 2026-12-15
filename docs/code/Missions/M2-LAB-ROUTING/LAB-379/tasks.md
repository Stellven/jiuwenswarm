# LAB-379 · Work and evidence

[Task](TASK.md) · [Plan](plan.md) · [Worker receipt](../../../../../WORKER_RECEIPT.md) · Revision 1 · 2026-12-15

| Work | Acceptance | Check | Observed |
| --- | --- | --- | --- |
| SQLite queue, priority and leases | AC2, AC3 | V1 | PASS. Eight callers opened a fresh queue. Parallel dispatch leased distinct GPUs. Reopen preserved queue order and receipts, and recovered the interrupted local job. |
| Bluezone and Spark adapters | AC1, AC2, AC3 | V2 | PASS. Temporary physical lock files gated both one- and two-GPU claims. The Spark fixture reused a request after a lost reply and collected the validated report after reopen. Terminal outcomes released the lease. |
| Queue and capacity snapshot | AC4 | V1 | PASS. The snapshot tracked zero, partial and full occupancy, and preserved waiting queue depth during contention. |

From `/home/tcpuser01/worktrees/lab-unify-379` on Linux, Python 3.12.16 and pytest
9.2.0, the following returned exit code 0.

```bash
/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v tests/factory/test_lab_dispatcher.py
/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest -o addopts="" -v tests/factory/test_cockpit_tailnet_server.py -k gpu_locks
```

The dispatcher suite passed 15/15 with zero skips. The existing lock test
passed 1/1 with 24 unrelated tests deselected. The fixtures in the committed
test module used temporary databases and lock directories, a child process
and an in-process mailbox. Live GPU workloads and a live Spark endpoint were
outside the fixture run.

Tested candidate uses base `97971ed43152edea7b0ab8d171ef2dea11c339c2` and
these SHA-256 digests.

| File | SHA-256 |
| --- | --- |
| `jiuwenswarm/factory/lab_dispatcher.py` | `f9aa050cdbe745809c94a96ab21dfda46de72d378adbdfaa64fe8bc44c04f340` |
| `jiuwenswarm/factory/gui_wave_isolation.py` | `dae2b9890722547cc7312c15a0fba8a595ad768427c5760abe9f92733f525314` |
| `tests/factory/test_lab_dispatcher.py` | `a46edf23139c3d79c1b7ba8b8db82ab078a19bf286864f7ba03962c7c8d901a5` |
