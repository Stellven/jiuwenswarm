# MiMo MoE Specialist Method (DGX Spark / llama.cpp)

Use this specialist capsule when modifying MiMo MoE routing, expert residency, KV cache layout, or grouped-expert dispatch in `llama.cpp`.

## Workflow

1. **Anchor first with `locate_moe_symbols`**:
   Run `mimo.moe_specialist.locate_moe_symbols` on your checkout before editing so every change targets verified `{file, line, symbol}` anchors (`build_moe_ffn`, `ggml_mul_mat_id`, `llm_build_mimo`, `llama_kv_cache`, `ggml_cuda_mul_mat_id`, etc.) without wasting turns grepping broadly.
2. **Keep edits surgical and reversible**:
   Keep changes bounded to `src/` and `ggml/` source files, preserve default stock behavior when any new optimization gate/env var is unset, and avoid altering unrelated model architectures.
3. **Self-check with `local_patch_check`**:
   Run `mimo.moe_specialist.local_patch_check` inside your actor session before handoff to verify patch applicability against `HEAD`, UTF-8 integrity, conflict-marker absence, and balanced syntax without invoking a second agent.
