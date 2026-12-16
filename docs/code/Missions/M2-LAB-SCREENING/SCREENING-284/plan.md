# Decode screen implementation and verification

| Block | Design and verification |
| --- | --- |
| B01 | Register the paired checks in LabControl. Derive the same smoke plan during Manager drafting, composition and Agent validation. Reject substitutions even after a caller recomputes the plan hash. Exercise bad pins, windows, budgets, purposes and mandatory checks. |
| B02 | Reuse the paired Agent's launch validation, slot-cached greedy requests, token parser and Stage 1 proofs. Bound the entire command by the lower of the Agent timeout and contract budget. Replay the six native responses and verify log hashes, activation, identities and timing at report ingest. Simulate each failure in isolation. |
| B03 | Exercise the existing Lab Client operations and receipt checker. Run the LabControl lifecycle from code-ready through collection, then verify promotion refusal and an unchanged baseline. Recheck the existing Factory workflows and Lab suites. |
| B04 | On an idle GB10, prepare separate sealed releases for the short screen and full paired workload. Measure monotonic elapsed time from Manager send through verified report. Check both admitted identities, six completed streams per paired pass and all three slot resets of the warmed benchmark. Record the limits of the comparison. |
