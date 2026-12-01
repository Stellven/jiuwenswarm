# Speculative depth checker

**Job.** Decide whether the per-slot controller correctly limits the existing drafter and
leaves target verification, sampling and request isolation intact.

1. Trace every gate-set path. Allocate slot state inside a no-throw boundary before
   publishing its maximum. Inject allocation failure during initial configuration and
   reconfiguration. Reset, choose and observe must then use stock for every slot.
2. Verify the effective ceiling against the operator, slot room and selected mode. For
   ngram-simple set size-m as well as the operator maximum for a fixed-width comparison.
   Checkpoint-only partial acceptance returns early to replay; exclude unsupported replay
   and synthetic rounds or prove exactly-once observation, rollback and accepted end tokens.
3. Replay per-slot decisions against the recorded drafted and accepted prefix lengths.
   Include the guaranteed target token in the round objective. Reset on each new request.
   Exercise mixed acceptance and two slots. Verify the reject, bonus and all-accepted
   cases against the stock sampler. Require the selected drafter's model/vocabulary identity.
4. Locate one aggregate report in server teardown, then run multiple requests and count
   decisions and reports. Compare byte-stable stock with unset output, including logs.
   A changed gate-set greedy token requires fixed-prefix logits and matched-width stock
   controls. Keep unresolved mismatches open. Sampled comparisons need frozen distribution
   criteria; depth one and speculation disabled have different draft-call counts.

| Planted fault | Detection |
| --- | --- |
| Assign the slot vector without recovery or publish its maximum before the allocation succeeds | `allocation_boundary` identifies exposed growth. Rule 1 injects the failure and checks the next request. |
| Early replay misses or double-counts a partial rejection | Rule 2 follows checkpoint-only and synthetic branches. |
| Depth-one baseline still drafts up to ngram size-m | Rule 2 checks actual draft lengths. |
| Drop the N+1 bonus row, rewind only full-layer KV, or use a foreign drafter | Rule 3 checks target steps, state after rejection and identity. For probability-based verification compare the actual filtered proposal distribution on a two-token fixture. |
| Emit shutdown stats from per-request timings | `stats_lifetime` flags direct reporting in the request timing hook. Rule 4 checks indirect calls and multi-request log cardinality. |
| Ignore the fourth prompt that diverges from repeated stable stock | Rule 4 compares each response and its first differing token. |
| Read state or log while unset | `env_gate_default_off`, `activation_markers`, `gate_unset_silence` and rule 4. |

**Pass** with current evidence for every applicable rule. **Halt** on tool failure, a
missing required tool or stage, unverified replay or divergence. Static rows identify
local operations. Trace indirect exception handling and mode eligibility. An inconclusive
silence row requires a call-path trace and silent unset logs with byte-identical output.

An inconclusive local gate scan pauses native completion. Supply `unset_capture` with
the exact diff SHA-256, paths to distinct stock and unset outputs, and the unset log.
`gate_unset_parity` checks those bytes and silence. Check the run receipts independently
for build, flags, verbosity and workload, and trace the unresolved call paths. A failed
source row still halts sign-off. `allocation_result` flags an unchecked nullable acquisition.
