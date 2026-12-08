# Selective Between-Kernel Fusion & PDL (DGX Spark GB10 / sm_121)

Adapted from uSmith (arXiv:2612.02898, Sec. 4.1-4.2):
- Between-kernel boundary elimination drives >2x more decode speedup than single-kernel micro-tuning.
- **Target safe adjacent fusions:** RMSNorm + RoPE, gate/up + SiLU activation, MoE router top-k + gather, dropping glue kernels.
- **Negative results (DO NOT repeat):**
  - Do NOT fuse full Attention + MoE into a single megakernel (+244 us icache/register spill regression).
  - Do NOT fuse MoE GEMM1 + GEMM2 into one persistent kernel (+68 us regression vs. overlapping pair).
- Guard behind LLAMA_KERNEL_FUSE=1 and emit GGML_LOG_INFO("between_kernel_fuser: active ...") at -lv 3.
