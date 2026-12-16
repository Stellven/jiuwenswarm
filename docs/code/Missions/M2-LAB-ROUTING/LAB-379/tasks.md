# LAB-379 · Work and evidence

[Task](TASK.md) · [Acceptance](spec.md) · [Verification](plan.md#reproduce) · Revision 2 · 2026-12-16

## T04 · Queue visibility follow-up on M2 `ffbeda61b`

AC-004 / V04 · The Overview card and diagram now show a count only when
the Manager supplies the device list and shared pending count. The Lab
panel keeps the request history and explains when the live queue is
unavailable. The snapshot API retains its existing fallback count.

The Chromium regression reproduced `Queue 2` on M2 with two stored requests
and HTTP 401 from the queue. The fix showed `Queue unavailable` for both
HTTP 401 and a receipt-only response. Refreshing with scheduler data showed
3, 1 and 0 jobs while both request records remained accessible.

On Linux with Python 3.12.3 and Node 22.24.0, the [focused suite](plan.md#reproduce)
passed 111 tests with the built frontend. Run `npm run test:cockpit-day3` in
`jiuwenswarm/channels/web/frontend` for the model checks. All three passed.
The Manager and GPU readings were simulated. No live fleet was exercised.

## Rebase after #391 on M2 `2ed26bb81`

The Agent validates the sealed decode plan and caps the timeout before
acquiring the device lease. The 110 focused tests, 310 Factory tests and
four offline replays passed again. The live frontend gate was skipped.
The three stress runs again recorded one claim for each of the 96 jobs.

The command below passed 149 tests. Two additional loopback checks routed
the simulated decode screen through a queued Spark worker. The passing run
returned `screening_pass`. The timeout case honored the 90-second budget.
Both released the reservation.

```bash
PYTHONPATH=.:jiuwenbox/src BLUEZONE_LIVE=0 BLUEZONE_LIVE_E2E=0 python -m pytest \
  -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra \
  tests/unit_tests/lab_agent/test_decode_screen_284.py tests/factory/test_resident_*.py
```

The SHA-256 of `git diff --binary --full-index 2ed26bb81 HEAD -- deploy jiuwenswarm tests .github`
is `62e0037c78e98963c9ce37d6227d12f6241c2ef8d177d39b5e1726038de65419`.

## Integration with the Factory dispatcher on M2 `83f320e32`

On Linux with Python 3.12.3, Node 22 and Chromium, all 110 tests in the
[focused selection](plan.md#reproduce) passed. The SHA-256 of
`git diff --binary --full-index 83f320e32 2084e91be -- deploy jiuwenswarm tests .github`
is `8a95986bf222fe8085387e465a62b8dd52fe40842d00238b4adf7df7d66fd5f3`.

| Work | Acceptance | Check | Observed |
| --- | --- | --- | --- |
| T05 · Verify Manager admission | AC-001, AC-003, AC-005 | B05 / V05 | Two Spark workers each received a job before either finished. A third job took the next free slot. Factory preserved priority and FIFO ties. A concurrent dispatcher waited for the admission transaction. |
| T06 · Recover publication | AC-003, AC-005 | B05 / V05 | A full queue, interrupted send, invalid receipt and unavailable worker retained the original request. Reopening Factory recovered the Manager sequence. A direct HTTP mailbox kept its slot until completion. |
| T07 · Coordinate local and queued Bluezone jobs | AC-002, AC-003 | B02 / V02 | Late lock contention left the accepted request prepared. The native child verified the inherited lock and ran once. A failed command stayed terminal. |

Local execution of the [Factory workflow](../../../../../.github/workflows/factory-ci.yml)
passed 310 Factory tests and four deterministic replay tests. The opt-in live
frontend gate was skipped. The production frontend built and the five Cockpit
frontend suites passed 24 tests. The existing Cockpit GPU lock test passed.
Three loopback stress runs each submitted 32 jobs twice and restarted the
Manager six times while rotating a busy worker. Each job was claimed once.
GPU observations were simulated. No live inference or deployment was performed.

The wider Lab suite passed 1,047 tests. The two failures reproduced with
identical diagnostics on clean M2 `83f320e32`. The protocol examples lack
the RSI diagnosis advisory, and the retained OCI predecessor test cannot
find its send-intent record. Run the offline suite in four groups using the
same environment as the focused tests.

```bash
files=(tests/factory/test_lab*.py)
for i in 0 1 2 3; do
  cases=()
  for ((k=i; k<${#files[@]}; k+=4)); do
    [[ ${files[k]} == tests/factory/test_lab_rsi_live_e2e.py ]] || cases+=("${files[k]}")
  done
  python -m pytest -p no:cacheprovider -o addopts='' -o log_cli=false -q --tb=short -ra "${cases[@]}"
done
```

## Original Manager checks

| Work | Acceptance | Check | Original Manager evidence |
| --- | --- | --- | --- |
| T01 · Persist Manager ordering and guard each reservation | AC-001, AC-003 | B01 / V01 | Concurrent admission, ownership, backoff, restart, closure races and stale-generation rejection passed. |
| T02 · Publish validated worker health and close unclaimed requests | AC-002, AC-003 | B02 / V02 | Local worker and mailbox tests passed with simulated GPU tools. |
| T03 · Route native and compiled requests through the Manager | AC-001 to AC-003 | B03 / V03 | Six concurrent requests filled four compatible slots. HTTP backpressure, lost acknowledgements, pre-claim failover, v2 release transfer and fixed screening target checks passed. Profiled experiments resumed after restart and ignored the old worker after reassignment. |
| T04 · Show shared and assigned work in Cockpit | AC-004 | B04 / V04 | Fixture projection and Chromium rendering passed, including stale, unavailable and legacy data. |

## Manager verification on M2 `6ff8b69c2`

On 2026-12-15 the original Manager selection passed 79/79 tests
on Linux with Python 3.12.3 and the Factory replay dependencies. The 73 Lab
tests and 6 Cockpit tests also passed separately. Run them using the linked
command since the current CI workflow does not select these files.
The SHA-256 of the sorted file checksum list for the local candidate on M2 `6ff8b69c2f3d` was
`7aa8eb0fc6625a4294f1d3cfdf83b33d03dac24c5a3215778596a6559b4633cd`.

```bash
{
  git diff --name-only 6ff8b69c2f3d -- deploy jiuwenswarm tests .github
  git ls-files --others --exclude-standard -- deploy jiuwenswarm tests .github
} | grep -v '\.md$' | LC_ALL=C sort -u | xargs sha256sum | sha256sum
```

The Factory suite passed 196 tests. Deterministic replay passed four and
skipped the opt-in live Bluezone test. Both jobs ran locally with their
workflow dependencies. The Cockpit tests used the built SPA and Chromium.

The wider offline Lab run covered `tests/factory/test_lab*.py`, excluding
`test_lab_rsi_live_e2e.py`, in four groups. It produced 940 passes and two
failures. Both failed identically in a clean archive of M2 `6ff8b69c2f3d`.
The protocol fixture lacks an RSI diagnosis advisory and the retained OCI
predecessor test cannot locate the expected send-intent record.

A supplementary loopback exercise submitted 32 distinct jobs twice in
shuffled order per run, for three runs. With one of four simulated devices
busy in each round and the Manager repeatedly restarted, each of the 96
requests had one claim. A separate read-only sample of a local NVIDIA GB10
reported unavailable dedicated VRAM. Linux shared memory was available and
a temporary Manager correctly selected the associated local test mailbox.

These tests did not launch inference, deploy a worker or qualify the live fleet.

## Factory dispatcher verification from [#403](https://github.com/Stellven/Inferece-Engine-SW-Factory/pull/403)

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
