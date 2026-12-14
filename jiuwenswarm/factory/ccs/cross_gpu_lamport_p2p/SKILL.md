---
name: cross-gpu-lamport-p2p
description: Develop and check a two-rank Lamport transport and local CUDA PDL experiment for linked DGX Sparks.
---

Read [METHOD.md](METHOD.md) before choosing a change. Use `preflight` for the topology, `check_patch` for the task-owned diff and the evidence format in [CHECKER.md](CHECKER.md) to collect a replayable trace. Capture both rank directions. Keep the transport, PDL and fusion experiments independently attributable. Use the existing Factory/Lab route for real builds, fault drills and timing.
