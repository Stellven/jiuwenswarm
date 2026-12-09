---
name: rust-custom-engine-workbench
description: Build an incremental Rust ggml port or bootstrap a Rust/CUDA engine with stock-reference parity.
---

Select the track in [METHOD.md](METHOD.md) that matches the Factory task. Use `preflight` to check candidate structure and gate coverage, then `check_parity` to compare independently produced stock and candidate vectors. Collect evidence as described in [CHECKER.md](CHECKER.md). Use the task's Factory build and Lab routes for compiled archive, runtime and GPU evidence.
