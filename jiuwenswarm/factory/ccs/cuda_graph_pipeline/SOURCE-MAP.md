# llama.cpp 9048bad8 source anchors

Line numbers are for `9048bad8d6e3a0f9f1726e238e451181c7e02613`. Re-locate symbols in the owned checkout if earlier integrations shift them.

| Source at pin | Boundary |
| --- | --- |
| `ggml/src/ggml-cuda/ggml-cuda.cu:2517,2554` | `ggml_cuda_mul_mat_id_needs_sync` must agree with `ggml_cuda_mul_mat_id` dispatch. The stock sync fallback is at 2638 and 2659. |
| `ggml/src/ggml-cuda/ggml-cuda.cu:3224,3239` | `ggml_cuda_graph_check_compability` rejects nodes needing that fallback. |
| `ggml/src/ggml-cuda/ggml-cuda.cu:5189,5409,5435,5492` | `ggml_cuda_graph_evaluate_and_capture`, graph launch, `ggml_backend_cuda_graph_compute` and capture begin. Track replay after the graph's warmup and update decisions. |
| `src/llama-graph.cpp:1461,1497` | `llm_graph_result::set_inputs` and `llm_graph_result::can_reuse` bind live inputs and decide graph reuse. |
| `src/llama-context.cpp:2424,3128,3149` | Asynchronous logits readback, `llama_context::graph_compute` and scheduler submission. |
