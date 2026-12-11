# Mamba2 SSM source map

| Reference seam in llama.cpp | What to locate in the target |
| --- | --- |
| `src/models/mamba-base.cpp` and graph state-store builders | Layer wiring, convolution history, sequence state slots and gated epilogue |
| `ggml/src/ggml-cuda/ggml-cuda.cu` | Decode match, stream dispatch, subgraph ownership and capture |
| `ggml/src/ggml-cuda/ssm-scan.{cu,cuh}` | Convolution, scan, cache writes and gated output in the overnight CUDA path |

Overnight candidate `99dfa679e036a137b8cbdfc39c022d291b225c5c` built on
`178b4cf717714cb4ccf4e897a7cf20c2b327fd64`. Its replacement ran from
convolution through scan, state stores, skip connection and SwiGLU.
The full builder also covers any separate gated normalization in the target graph.

The local `overnight-bigjump-2026-12-10/bigjump-cert10-leaderboard.json`
under `/home/tcpuser01/studio-runs/` records `bj_mamba_block_fuse__q2_k`
at 361.9 tok/s with activation and same-quant greedy parity on Granite-4.0-H-Tiny,
RTX 4080 SUPER. The combined Q2_K arm measured 461.9 tok/s and 1.547x Q4_K_M
stock throughput, with parity checked against Q2_K stock. Both fusion markers
engaged and the M6 marker was absent. The leaderboard flags Stage 1 as false
for those arms. Require fresh target evidence under [CHECKER.md](CHECKER.md).
