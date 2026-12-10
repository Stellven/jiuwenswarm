# llama.cpp 9048bad8 source anchors

Use commit `9048bad8d6e3a0f9f1726e238e451181c7e02613` for line numbers. Re-locate the symbol in the owned checkout if earlier integrations shift it.

| Source at pin | Boundary |
| --- | --- |
| `ggml/src/ggml-cuda/ggml-cuda.cu:4059,4355` | `ggml_cuda_can_fuse` and `ggml_cuda_try_fuse` own eligibility and dispatch. |
| `ggml/src/ggml-cuda/ggml-cuda.cu:5129,5134` | Existing RMSNorm–MUL–RoPE patterns, including the RoPE–VIEW–SET_ROWS extension. |
| `ggml/src/ggml-cuda/ggml-cuda.cu:4825,4888` | Gate/up GLU patterns with and without biases. |
| `ggml/src/ggml-cuda/norm.cu:637`, `rope.cu:714`, `unary.cu:229,401` (same directory) | Stock RMSNorm, RoPE, SiLU and SwiGLU dispatch. |
| `src/llama-graph.cpp:1671,1814,1979,2252` | `build_rope`, `build_norm`, `build_ffn` and the main `build_moe_ffn` overload. |
| `src/llama-graph.cpp:2450,2525,2594` | Packed gate/up, split SwiGLU and the separate expert down projection. |
