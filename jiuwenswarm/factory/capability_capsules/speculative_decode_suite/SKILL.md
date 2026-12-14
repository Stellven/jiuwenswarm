# Tune and verify speculative Granite inference

Generate bounded ngram and draft-model settings. Batch size includes the live token. Compare repeated exact greedy continuations with a matched non-speculative reference on both GPUs, including long context. Verify that actual proposals and rejections occurred. Use the checkpoint reference to diagnose differences from batched Mamba2 rollback.

## Locate the first batched verification divergence

Follow [METHOD.md](METHOD.md) to compare forward math on identical tokens before rejection, then compare the committed convolution, SSM and KV state after rejection. Use `debug_batch_parity` with observed widths and ordered probes. On Ada Granite, preserve the one-column reductions across the token grid and scope the dispatch to verification. Short prompt tails can have the same width as proposals.
