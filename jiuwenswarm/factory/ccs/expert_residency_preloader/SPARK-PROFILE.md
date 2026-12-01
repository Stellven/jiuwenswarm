# DGX Spark GB10 Profile (`sm_121`)

- **Platform**: NVIDIA DGX Spark (`arm64`, GB10 Blackwell `sm_121`, CUDA 13.0, unified `mem0` pool `127.25 GB` decimal).
- **Model Fit (`M1`)**: `Muse-Spark-Open-816B-A42B-NVFP4` carries `399.43 GB` of expert weights (`62` layers $\times$ `256` experts, top-`8` per token) over `ssd0 -> mem0` (`~4.3–4.8 GB/s`), exceeding unified RAM (`127.25 GB`).
- **Budget Discipline (`O11`)**: Preloaded expert blocks allocate strictly inside the existing bounded `expert-cache` budget (`held_equal` across all six arms) and never allocate an unbounded side buffer outside `mem0` accounting.
