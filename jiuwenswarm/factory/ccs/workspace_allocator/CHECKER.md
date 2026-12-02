# Workspace admission checker

**Job.** Decide whether the scheduler receives the largest eligible microbatch that fits
its real compute grant and can still reserve at the stock request after feature failure.

1. Follow reservation ownership and re-reservation credit. Bound the shared pool by
   MemAvailable and remaining cgroup capacity. Deduct outstanding weights, KV, expert
   reservations and headroom exactly once. Check all candidates descending until a fit,
   including a fit below the first eight. No fit means inactive at the stock request.
2. Measure on a fresh scheduler. Check every graph result before reading any sizes.
   Include retained prompt and decode shapes using per-backend maxima. Account for host
   metadata and possible release of old buffers. Reject overflow and unsupported contexts.
3. Put ledger creation, candidate/size vector growth, callbacks and measurements inside
   a no-throw boundary. Inject nulls and exceptions. Restore the original microbatch,
   derived shape and scheduler state, preserve stock's pipeline retry and report the reason.
4. Compare completed bytes against exact scheduler counters at the admitted size. Rounded
   two-decimal MiB logs have an uncertainty of 0.005 MiB per backend. Run an active to
   inactive re-reservation and check current bytes, lifetime peak and failure count.
5. Verify gate location after the early return, one decision and teardown stats. Check
   stock/unset silence and byte equality, then compare gate-set output with stock at the
   admitted microbatch. Record compiler/tool availability and positive completed reserves.

| Planted fault | Detection |
| --- | --- |
| Acquire a known byte count before comparing it with the grant | `budget_before_allocation` and rule 1. |
| Use backend free as budget | `host_capacity` and rule 1. |
| Stop after eight probes; batch 2520 fits only at 280 or smaller | `all_candidates` and rule 1 replay the complete divisor sequence. |
| Ignore either measure-only graph result, admitting zero-filled output | `measure_result` plus rule 2 failure injection for both passes. |
| Allocate the ledger, callback or vectors without stock recovery | `allocation_boundary` and rule 3. Trace helper allocations through their caller. |
| Record only while active and lose the final stock allocation | `reservation_history` and rule 4. |
| Omit gate markers or execute a measurement while unset | `activation_markers`, `stats_fields`, `gate_unset_silence` and rule 5. |

**Pass** when every applicable rule has evidence at the required stage. **Halt** on a
failed row, missing required tool, unknown demand charged as zero, incomplete search or
unproved rollback. Trace indirect measurements and exception paths. An inconclusive
silence scan requires source evidence and a silent, byte-identical unset run.

An inconclusive local gate scan pauses native completion. Supply `unset_capture` with
the exact diff SHA-256, paths to distinct stock and unset outputs, and the unset log.
`gate_unset_parity` checks those bytes and silence. Check the run receipts independently
for build, flags, verbosity and workload, and trace the unresolved call paths. A failed
source row still halts sign-off. `allocation_result` flags an unchecked nullable acquisition.
