# runtime.speculative_decode_suite

Generate bounded ngram and draft-model settings. Batch size includes the live token. Compare repeated exact greedy continuations with a matched non-speculative reference on both GPUs, including long context. Verify that actual proposals and rejections occurred. Use the checkpoint reference to diagnose differences from batched Mamba2 rollback.

- `generate_configs` Generate runnable speculative configurations for requested batch sizes.
- `verify_rollback` Verify exact token, text and stop parity alongside actual proposal and rejection counters.
- `tune_acceptance` Rank parity-qualified speculative configurations with rejection coverage.

## Locate the first batched verification divergence

Capture a B=1 greedy run and real B=3 through B=8 verification passes with `LLAMA_M6_MAMBA_SPEC=1` and either IBM granite-4.0-h-350m-GGUF or an ngram mode. Pin the target checkpoint, prompt, seed, cache types and graph settings. Record actual verification batch sizes, including rejected proposals. Replay the same token prefix and checkpoint when measuring each lane. Instrument layer probes in execution order at projection, normalization, recurrent scan/conv, router, residual and logits boundaries. Each capture contains `batch`, generated `tokens` and ordered `events` with `workload`, `position`, `layer`, `op`, `probe`, `prefix_sha256` and finite tensor `values`. Candidates also report `mode`, `env` and `observed_batch`. Limit captures to the affected position and matched tensor slices when investigating a large layer.

Run `debug_batch_parity` to find the earliest mismatched probe under the same prefix. Compare reduction order, accumulation type and batched kernel dispatch at that boundary. Enforce deterministic FP32 accumulation where the verification path diverges and recheck exact greedy tokens, checkpoint restore after rejection, and both GPU timings. A changed prefix calls for replay from the preceding agreed checkpoint.
