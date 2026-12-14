# runtime.speculative_decode_suite

Choose explicit ngram and draft-model settings based on the measured workload. Batch size includes the live token. Compare repeated exact greedy continuations with a matched non-speculative reference on both GPUs, including long context. Verify that actual proposals and rejections occurred. Use the checkpoint reference to diagnose differences from batched Mamba2 rollback.

- `generate_configs` Translate explicit settings into flags. Each setting includes `mode` and `batch`, with optional `lookup`, `exact`, `draft_model` and `draft_max`.
- `verify_rollback` Verify exact token, text and stop parity alongside actual proposal and rejection counters.
- `tune_acceptance` Rank parity-qualified speculative configurations with rejection coverage. Provide matching `gpu_ids`, `verification` and `tok_s` arrays for both GPU measurements.

## Locate the first batched verification divergence

Pin the engine, models, GPU, prompt and prefill split, seed, cache types and graph settings. Capture B=1 and real B=2 through B=8 verification passes with `LLAMA_M6_MAMBA_SPEC=1`. For forward probes, feed the same token IDs at the same positions before any removal or replay. For rollback probes, force each partial acceptance width, including zero accepted proposals with the carried token committed. Compare the serialized convolution history, SSM state and active KV against a B=1 replay of the committed inputs. Then compare the next logits. Exercise native snapshots and the server's checkpoint-and-replay path independently.

Each capture contains `batch`, generated `tokens` and ordered `events` with `workload`, `position`, `layer`, `op`, `probe`, `prefix_sha256` and finite tensor `values`. Label events `forward` or `post_rollback` through `phase` and record the kernel in `dispatch`. Candidates also report `mode`, `env` and `observed_batch`. Run `debug_batch_parity` on identical causal slices in reference execution order. Exclude future and unused KV rows before comparing raw attention scores. A changed prefix calls for replay from the preceding agreed checkpoint.

On the Granite Q2_K SM89 champion for issue #278, B=4 first changed the layer-0 FP32 router matmul dispatch, and B=6 and B=8 first switched the layer-0 Q2_K Mamba input projection away from MMVQ. Preserving the linear projection reductions exposed an independent switch in layer-5 attention matmuls. Keep the one-column MMVF/MMVQ reductions in a single CUDA grid across token slices, including routed expert IDs and quantized activation strides. Keep this dispatch scoped to verification graphs. The server can also submit a four-token prefill tail when it creates a prompt checkpoint, and changing that tail's math changes the subsequent greedy stream.

Certify all four Tier-2 workloads with both ngram modes and the tokenizer-matched draft GGUF on both GPUs. Require each repeat to match the stock reference's token IDs, text and stop reason. Record observed verification widths, actual drafts and partial acceptance, paired decode throughput and peak VRAM.

For `ngram-simple`, use a lookup length no greater than `B - 1`. The proposer requires the copied draft to be at least as long as the lookup, so an incompatible setting can yield perfect output parity with zero speculative work.
