---
name: gpu-kernel-lab
description: Evaluate route-preserving expert GEMV batching and CUDA shape choices.
---

## Status: RSI candidate

Included as a **no-win result** to be improved later by recursive self-improvement (RSI); see
`../RSI-CANDIDATES.md`.

- Run 3 on Muse Spark Open stopped before any build. The dispatch trace showed that llama.cpp already batches
  the 8 routed experts of a decode token into one launch (nsys grid `[4096, 8, 1]`, checked by
  `components/muse_dispatch.py`; METHOD.md "Verify dispatch before proposing an engine change"). No kernel win
  was found. The run records are not included.
- Fix direction: profile a different bottleneck before writing a kernel. The independent baseline report
  (Benchmark-M2, 2026-11-27) found the GPU 96.5-98.4% idle on this workload and ranks kernel tuning last (L5, P2:
  only after GPU busy exceeds about 30%). Low priority until the expert streaming bottleneck moves.

Use the finite inline JSON tools in cc.yaml. Full inputs for every capability are in EXAMPLES.json. Read METHOD.md before applying results. Run `python3 verification.py` for reference checks; native experiments require the documented local build. Native tools execute only the fixed bundled binary, accept no paths, commands or network endpoints, and never compile on invocation. GPU benchmarking requires an idle measurement slot.

Results describe component experiments. They do not establish Strata integration, model throughput, whole-system RSS reduction or task quality.

Portable bundles contain source and retained JSON evidence, not executable native binaries. Build is a separate explicit operator action; a CC invocation never compiles. CPU-only verification does not grant GPU access.
