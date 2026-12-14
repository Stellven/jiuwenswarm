# T3-268 verification

- [x] V0 Probe matching native and isolated Nsight Systems runs under the same GPU lease policy.
- [x] V1 AC2 collector tests and real trace verification. Linux 31 passed including IFBench windows. Real capture on the same model identified 1,359 kernel instances per estimated step and 15 ranked symbols.
- [ ] V2 AC1–3 plan, Agent, Manager and analyzer checks.
- [ ] V3 AC3 wave feedback and frontend/RSI checks.
- [ ] V4 AC4 counters, degradation and regressions.

V0 · Bluezone, 2026-12-14, M2 892eff3e, CUDA 13.2, driver 595.99.02, Nsight Systems 2026.5.2.
Granite Q2_K, 33 streamed tokens. Both smoke traces contained 43,488 GPU kernel events and 23 distinct
full names in the estimated decode window. This is diagnostic evidence only.
