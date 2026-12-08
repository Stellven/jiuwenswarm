# Whole-Step Host-Free CUDA Graph Pipeline (DGX Spark GB10 / sm_121)

Adapted from uSmith (arXiv:2612.02898, Sec. 3.3 & 4.3):
- Keep whole-step CUDA Graph capture & replay intact across decode (atch=1..8) including MoE ggml_cuda_mul_mat_id.
- Eliminate per-layer CPU/GPU synchronization (cudaDeviceSynchronize, unguarded cudaStreamSynchronize) so host CPU only prepares the next batch and reads pinned-memory output tokens (2-step pipelining).
- Guard behind LLAMA_CUDA_GRAPH_PIPELINE=1 and emit GGML_LOG_INFO("cuda_graph_pipeline: active ...") at -lv 3.
