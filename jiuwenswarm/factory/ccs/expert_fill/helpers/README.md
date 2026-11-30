# Expert fill helpers

Standard library only (Python 3.10+, git, cmake and a C++ toolchain for the build).

| File | Half | Does |
| --- | --- | --- |
| `fill_rules.py` | verifier | Static gates: scope, gate env and default off, fill keyed before the expert matmul, no tensor writes, no graph change, the MoE cache touched only by an additive const query (`moe_cache_read_only`), the GPU-cache skip and byte-budget knobs read, the stats line naming every tier counter (`STATS_KEYS`). |
| `fill_runs.py` | actor + verifier | Capped, niced `llama-simple` (short and several-ubatch prompts), `llama-perplexity -lv 4 -ub 32` and, for the GPU stage, `llama-completion -lm mmap --cpu-moe --moe-cache-mib` runs with a clean `LLAMA_EXPERT_FILL*` env; parses the `expert_fill: active` marker and the `expert_fill: stats k=v` line. |
| `patchlib.py`, `checkout.py` | verifier | Diff parse/apply, read-only checkout access and tree export, cgroup cap (same files as the scale wiring capsule). |

Tiny pack: `tiny-q2exps.gguf` (Muse tiny, Q2_K experts, mmap-backed on CPU) from the tiny-pack directory the
operator supplies as `tiny_dir` (`TINY_DIR` below); any tiny MoE GGUF whose experts are not repacked works (`pack`).
For the GPU stage pass `gpu_pack` (e.g. `tiny-deqref-q2exps.gguf`): the stock CUDA MoE-cache output of
`tiny-q2exps.gguf` is degenerate, which makes parity a weak test (VALIDATION.md).
