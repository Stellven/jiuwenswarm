# T3-268 verification

- [x] V0 Probe matching native and isolated Nsight Systems runs under the same GPU lease policy.
- [x] V1 AC2 collector tests and real trace verification. Linux 31 passed including IFBench windows. Real capture on the same model identified 1,359 kernel instances per estimated step and 15 ranked symbols.
- [x] V2 AC1–3 plan, Agent, Manager and analyzer checks. 92 existing tests and 3 new tests passed on Linux.
  The isolated Agent adapter on Bluezone recorded 284.7608 tokens/s, then 32 diagnostic steps with
  15 kernels. The test used a real binary, model, GPU, mailbox and adapter with fixture admission
  and a simulated cached release. No production request was sent.
- [x] V3 AC3 wave feedback, 11 Cockpit tests, TypeScript, 15 RSI adapter tests and Linux GUI checks.
  Bluezone paired measurement passed for both GPUs. The isolated collector on one of those GPUs
  returned 15 kernels, 5 of which were loaded through the next-wave parent resolver and analyzer.
  This check used existing binaries and did not invoke external model services.
- [ ] V4 AC4 counters, degradation and regressions.

V0 · Bluezone, 2026-12-14, M2 892eff3e, CUDA 13.2, driver 595.99.02, Nsight Systems 2026.5.2.
Granite Q2_K, 33 streamed tokens. Both smoke traces contained 43,488 GPU kernel events and 23 distinct
full names in the estimated decode window. This is diagnostic evidence only.
