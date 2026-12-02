# factory.spark_gap_analysis checker

**Job:** Reconstruct the supported timing comparison from retained Spark request, result, load and scope records.

**Rules:**

1. Match request and output identities, prompt tokens, cache state and launch provenance to the evidence tier used. Check its actual measured ordinals and discarded warmups; report exclusions and unmatched conditions.
2. Recompute client TTFT, native phase metrics and the supported gap from the corresponding records, keeping launch-to-ready separate. Require verify to reproduce the complete report from the same pinned inputs.

**Planted faults:**

- Mix a warmup into the steady timing sample. Rule 1 checks the retained ordinals.
- Count launch-to-ready as client first-token latency. Rule 2 checks the measurement boundaries.

**Pass / halt:** Pass only when every rule for the claimed output passes and every checker tool row passes for this candidate. Fail on contradictory evidence or a failed check. If a required input, tool, receipt or observation is missing, halt with `cant_tell` and name what is missing.
