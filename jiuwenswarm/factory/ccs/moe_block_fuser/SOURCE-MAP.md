# MoE FFN source map

| Reference seam in llama.cpp | What to locate in the target |
| --- | --- |
| Granite hybrid model graph and `build_moe_ffn` | FFN pre-norm, router/top-k, expert weights, shared gating and residual scale |
| `ggml/src/ggml-cuda/ggml-cuda.cu` | Backend matcher and fallback, consumer checks, graph capture and stream dispatch |
| `ggml/src/ggml-cuda/granite-moe-fuse.{cu,cuh}` | Overnight gate/up + SiLU stage and down/weighted/shared/residual epilogue |
| `ggml/src/ggml-cuda/CMakeLists.txt` | Candidate CUDA compilation and target architectures |

Overnight candidate `ababbf8423c772eb913b5fcb46ac68f64d8decea` built on
`631712a6e1a7bc529c8e8367a4f484f92d3eb75b`. Its fused core consumed the
stock normalized input and router results. Integrating those stages into the
substitution is part of the whole-block builder contract.

The local `overnight-bigjump-2026-12-10/bigjump-cert10-leaderboard.json`
under `/home/tcpuser01/studio-runs/` records `bj_moe_block_fuse__q2_k`
at 400.2 tok/s with activation and same-quant greedy parity on Granite-4.0-H-Tiny,
RTX 4080 SUPER. The combined Q2_K arm measured 461.9 tok/s and 1.547x Q4_K_M
stock throughput, with parity checked against Q2_K stock. Both fusion markers
engaged and the M6 marker was absent. The leaderboard flags Stage 1 as false
for those arms. Treat these rows as reference measurements and require fresh
target evidence under [CHECKER.md](CHECKER.md).
