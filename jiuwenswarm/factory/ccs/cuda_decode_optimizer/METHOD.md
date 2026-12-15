# CUDA decode optimization on Bluezone

Use one independent hypothesis per source delivery. Read the pinned task measurement before choosing a path. Treat CUDA-event timing as operation timing and distinguish Nsight kernels from estimated GGUF traffic.

- For Q4_K_M matvec, identify the actual GGUF tensor type and SM89 dispatch, then preserve the B=1 reduction and stock activation packing. Consider adjacent weight loads, vectorization, CTA shape and register pressure on the measured input shapes.
- For activation preparation, fuse only operations whose output layout and rounding the downstream dot product expects. For RMSNorm plus Q8_1, retain its float accumulation, scale and sum rounding, and handling of incomplete blocks.
- For routed MoE, preserve expert IDs, routing ties, activation and output strides, gate/up and Q8_1 packing order, and weighted reduction. Use the profiler to pick between projection, router and aggregation changes.
- For speculative verification, keep #278 single-column reductions across verification samples for MMVF, MMVQ and MoE, and preserve recurrent snapshots and KV trimming after partial acceptance. Leave prompt checkpoint tails on their original path.

Locate hooks in the task-owned checkout. Activate the candidate only at its eligible decode site under a cached literal `LLAMA_BLUEZONE_CUDA_DECODE=1` check. Emit `bluezone_cuda_decode: active` through the native INFO logger only when the path engages. Keep inherited runtime settings in `factory-bluezone-runtime.json` and enable the new switch there for lab evaluation.

Submit the independent source delta for custody. Paired Tier-1 screening and Tier-2 certification belong to the Bluezone lab. Include negative or null observations when the evidence supports them.
