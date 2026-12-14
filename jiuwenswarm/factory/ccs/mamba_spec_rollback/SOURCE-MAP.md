# M6 rollback source map

[Issue #227](https://github.com/Stellven/jiuwenswarm/issues/227) defines the M6
forced-rejection proof and zero-drafter `ngram-cache` path.

| Reference seam in llama.cpp | What to locate in the target |
| --- | --- |
| `common/common.cpp`, `common/speculative.cpp` | Context snapshot budget, draft mode selection and proposer width |
| `src/llama-context.{cpp,h}` | Recurrent eligibility, effective microbatch width and graph cache keys |
| `src/llama-graph.{cpp,h}`, `src/models/mamba-base.cpp` | Per-token convolution and scan snapshots, and attention verification order |
| `tools/server/server-context.cpp` | Slot draft cap, sampler checkpoint, suffix removal and accepted-prefix replay |

Overnight candidate `2ccc096188397adbfb59d580bc110bfa2997b71c` built on
`5d96daba90f8115fc8200c1f8b2462fae8b8b965`. The local
`overnight-bigjump-2026-12-10/bigjump-cert10-leaderboard.json` under
`/home/tcpuser01/studio-runs/` records the standalone `bj_m6_spec_rollback__q2_k`
arm at 387.4 tok/s on Granite-4.0-H-Tiny, RTX 4080 SUPER. The structured
`struct_m6_spec__q2_k` row records activation and exact parity against its
non-speculative control. Consult the retained `lab/m6-final-rollback.log` and
`lab/m6-final-*-ngram-cache.log` for the reference runs. The 461.9 tok/s
combined arm ran without speculation. Apply the target-specific proof in
[CHECKER.md](CHECKER.md).
