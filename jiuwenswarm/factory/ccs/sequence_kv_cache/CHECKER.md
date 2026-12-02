# Sequence KV admission checker

**Job.** Sign off the bound cache admission change. Inspect the candidate and its own
evidence at the requested stage. Report findings to the actor by rule and source location.

1. Follow the grant from the capacity owner to the live cache. Before allocation, reserve
   future compute and headroom separately. On unified memory check MemAvailable and remaining
   cgroup limit, competing reservations, release and double charging of resident weights.
2. Check the stock-normalized context and split-stream padding, dtype block sizes and
   architecture-specific costs. Read actual bytes from the live memory object, including
   rotation buffers. Release an oversized attempt before one smaller retry. Only active
   admission promises a bound. Verify dense and windowed/compressed cases independently.
3. Inject null and throwing failures on ledger construction, both cache creates, breakdown
   and owner registration. Restore both context sizes, invalidate partial state and retry
   stock once. A genuine stock failure propagates. The new path must return to a consistent
   state even if its first allocation fails.
4. Trace memory-handle ownership through successful decode, full removal, cancellation,
   release and reuse. Count the observed position high-water mark and actual placement
   failures separately. Read marked positions on both sides of a window wrap. Where a
   snapshot is involved, a changed layout cannot accept an old snapshot.
5. Run the scoped native tool and configured compile for the requested stage. Inspect the
   active/inactive decision and one teardown record. Compare stock and unset CLI/server
   outputs byte-for-byte at the same settings, with no feature markers or counter work.
   Compare a reduced request with stock at its admitted size.

| Planted fault | Detection |
| --- | --- |
| Acquire a known byte count before comparing it with the grant | `budget_before_allocation` and rule 1. |
| Derive grant from the backend free figure | `host_capacity` flags the added query used for admission. Rule 1 checks the real pool and cgroup. |
| Subtract model bytes and a fixed reserve while future compute is uncharged | `compute_reservation` flags the local formula. Rule 1 checks the amount and ownership of an indirect grant. |
| Ledger allocation or admitted cache creation throws through startup | `allocation_boundary`, `kv_create_recovery` and rule 3. Verify the first create as well as the retry. |
| Count rotation bytes twice or include a freed cache | Rule 2 compares the final memory object's exact bytes. |
| Publish half a replacement or reuse a recycled memory handle | Rules 3–4 inspect both generations after injected failure. |
| Count CLI prompt rejection as a placement failure | Rule 4 drives the API to fill, fail, clear and reuse a sequence. |
| Log while unset or omit teardown counters | `activation_markers`, `stats_fields`, `gate_unset_silence` and rule 5. |

**Pass** when each applicable rule has candidate-specific evidence. **Halt** on a failed
row, missing required tool or stage, or unproved grant, rollback or parity. The source
tool identifies local patterns. Follow indirect calls and grant provenance yourself.
An inconclusive gate scan requires a call-path trace and the silent unset comparison.

An inconclusive local gate scan pauses native completion. Supply `unset_capture` with
the exact diff SHA-256, paths to distinct stock and unset outputs, and the unset log.
`gate_unset_parity` checks those bytes and silence. Check the run receipts independently
for build, flags, verbosity and workload, and trace the unresolved call paths. A failed
source row still halts sign-off. `allocation_result` flags an unchecked nullable acquisition.
