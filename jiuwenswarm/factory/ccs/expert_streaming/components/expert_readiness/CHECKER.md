# expert_readiness capsule checker

- `component_patch_identity` checks the shipped patch digests against `component.yaml`. A changed patch
  with the original descriptor must fail this row.
- For an integrated change, the checker agent reconciles the changed files, patch order, pinned base and
  dependency commits against the candidate diff and build receipt.
- For a runtime claim, pass `evidence` with `stock` and `candidate` objects. Each contains raw `stdout`
  and `stderr` strings, and a `threads` array of sampled names when the descriptor calls for it.
  Each `engagement_N` row checks the corresponding descriptor signal against both runs. Removing an
  enabled signal or leaking it into the control fails its row. `stock_output_parity` rejects different
  greedy output. The checker agent confirms the runs came from the matched workloads and builds.
- Pass only with the required rows and provenance. A missing run or dependency record for a runtime
  claim is `cant_tell`. Patch identity covers shipped source only.
