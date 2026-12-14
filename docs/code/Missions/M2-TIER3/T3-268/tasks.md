# T3-268 verification

- [x] V0 Probe matching native and isolated Nsight Systems runs under the same GPU lease policy.
- [x] V1 AC2 collector tests and real trace verification. Linux 31 passed including IFBench windows. Real capture on the same model identified 1,359 kernel instances per estimated step and 15 ranked symbols.
- [x] V2 AC1–3 plan, Agent, Manager and analyzer checks. 92 existing tests and 3 new tests passed on Linux.
  A follow-up on M2 1572634a used a locally assembled release of the native server, Granite Q2_K
  and an isolated mailbox. The Agent verified both admissions. A controlled comparison with one
  real scored delivery and terminal failure fixtures produced 293.2739 tokens/s without tracing.
  The diagnostic recorded 15 kernel symbols over 32 estimated decode steps. Manager custody,
  Factory Store and RSI recovered the same profile. No production request was sent.
- [x] V3 AC3 wave feedback, 11 Cockpit tests, TypeScript, 15 RSI adapter tests and Linux GUI checks.
  Bluezone paired measurement passed for both GPUs. The isolated collector on one of those GPUs
  returned 15 kernels, 5 of which were loaded through the next-wave parent resolver and analyzer.
  This check used existing binaries and did not invoke external model services.
- [x] V4 AC4 offline counter parsing, replay consistency, timeout, partial and mixed precision cases.
  A marked CUDA probe verified step selection on Bluezone. Real Nsight Compute 2026.4.1 reported
  ERR_NVGPUCTRPERM. Strict mode failed only the diagnostic and retained the 15 kernel timings.
  Focused regression on Linux passed 214 checks, with 3 opt-in skips and 1 expected failure.
- [ ] Live positive calibration needs counter access and a sealed server with synchronized decode
  markers. Only precision-matched measurements with a verified peak may replace the modeled point.
  See [the operator guide](../../../../../deploy/lab_agent/TIER3.md).

V0 · Bluezone, 2026-12-14, M2 892eff3e, CUDA 13.2, driver 595.99.02, Nsight Systems 2026.5.2.
Granite Q2_K, 33 streamed tokens. Both smoke traces contained 43,488 GPU kernel events and 23 distinct
full names in the estimated decode window. This is diagnostic evidence only.
