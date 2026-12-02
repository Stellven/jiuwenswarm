# DGX Spark GB10 Profile (`sm_121`)

- **Platform**: NVIDIA DGX Spark (`arm64`, GB10 Blackwell `sm_121`, CUDA 13.0, unified `mem0` pool `127.25 GB` decimal).
- **Model Fit**: Large Mixture-of-Experts checkpoints whose total expert weight volume exceeds unified RAM (`127.25 GB`) rely on bounded `expert-cache` residency over `ssd0 -> mem0`.
- **Budget Discipline**: Preloaded expert blocks allocate strictly inside the existing bounded `expert-cache` budget and never allocate an unbounded side buffer outside `mem0` accounting.
