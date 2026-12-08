# MiMo MoE Specialist Method (DGX Spark GB10 / llama.cpp `9048bad`)

Use this specialist capsule when optimizing MiMo-V2.6-Flash MOPD decode performance (including **Uniform `IQ2_XS`**, 94.04 GB, 256 routed experts, top-8 active per token, 48 MoE layers) on NVIDIA DGX Spark (ARM64 + GB10 `sm_121`, 128 GB unified memory, >=16 GB runtime reserve) in `llama.cpp`.

## Workflow

1. **Anchor first with `locate_moe_symbols`**:
   Run `mimo.moe_specialist.locate_moe_symbols` on your checkout before editing so every change targets verified `{file, line, symbol}` anchors (`build_moe_ffn`, `ggml_mul_mat_id`, `GGML_TYPE_IQ2_XS`, `get_mmvq_mmid_max_batch`, `ggml_cuda_mul_mat_id`, `llm_build_mimo`, `llama_kv_cache`) without wasting turns grepping broadly.
2. **Multi-Hypothesis Decode Optimization (Same Goal, Distinct Implementations)**:
   When executing as one branch of a multi-delivery campaign, implement **only your branch's assigned `branch.hypothesis`** so sibling branches explore genuinely different decode-acceleration theories under the same goal:
   - **Quantized Matvec / MMVQ Dispatch (`iq2xs_mmvq_*`)**: Tune `GGML_TYPE_IQ2_XS` MMVQ vs. MMQ dispatch thresholds, Blackwell `sm_121` tile/warp selection, or `MUL_MAT_ID` batch cutoffs in `ggml/src/ggml-cuda/ggml-cuda.cu`, `mmvq.cu`, `mmvq.cuh`, `mmq.cu`, `mmq-config-blackwell.cuh`.
   - **MoE Routing & Graph Scheduling (`moe_dispatch_*`)**: Improve MoE expert dispatch ordering, `build_moe_ffn` / `ggml_mul_mat_id` scheduling, host-device sync elimination, or CUDA graph capture friendliness in `src/llama-graph.cpp`, `src/models/mimo2.cpp`, and `ggml/src/ggml-cuda/ggml-cuda.cu`.
   - **Fused Gate/Up & Memory-Bandwidth Path (`moe_fused_*`)**: Reduce global memory traffic across the 8 active `IQ2_XS` experts per token via fused/batched gate+up dispatch, SwiGLU scheduling, or workspace/shared-memory reuse in `src/llama-graph.cpp`, `ggml/src/ggml-cuda/mmq.cu`, and `ggml/src/ggml-cuda/mmvq.cu`.
3. **Keep edits surgical, CUDA-safe, and verifiable**:
   - Bound changes to `src/` and `ggml/` source files; do **not** break numerical parity or touch core dequantization references (`vecdotq.cuh`, `convert.cu`).
   - Respect the 16 GB DGX Spark runtime reserve (avoid large persistent extra allocations).
   - Ensure every touched C++/CUDA file compiles cleanly for both CPU and CUDA `sm_121` without undefined identifiers or missing headers.
4. **Self-check before handoff**:
   Run `mimo.moe_specialist.local_patch_check` (and `source_workbench.verify_change` if available) inside your actor session to verify non-empty diff, patch applicability against `HEAD`, UTF-8 integrity, conflict-marker absence, and balanced syntax.

## Mandatory Opt-In Gate & Activation Marker
- Guard all candidate changes behind LLAMA_MIMO_MOE_OPT=1 (default-off parity when unset).
- Emit an explicit LLAMA_LOG_INFO("mimo_moe_specialist: active ...") startup/first-call marker visible at -lv 3 so Lab benchmarks can verify the new path actually executed.

## Speculative Decode & Host-Free Pipeline Guidance (DGX Spark GB10)

- **Amortize 273 GB/s bandwidth via atch=2..8 verification:** Single-token decode is strictly memory-bandwidth-bound on GB10. Prioritize draftless 
gram-cache / MTP speculative verification (K=3..4) where mmq-few MUL_MAT_ID merges overlapping top-k expert weight reads across tokens.
- **Host-free decode loop:** Avoid per-step CPU/GPU synchronization during MoE routing so CUDA Graph replay covers drafting + verification + sampling end-to-end.
- **Anti-gaming check:** Never trade away TTFT (e.g. via host KV offload) to inflate decode ITL; keep TTFT within +10% of matched stock.
