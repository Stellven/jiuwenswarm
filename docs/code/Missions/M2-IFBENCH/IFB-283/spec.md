# IFB-283 · Acceptance

[Task](TASK.md) · [Source](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/283) · revision 1

- AC1. An opt-in IFBench run compares a length-matched unrelated request,
  immediate reuse, idle and busy intervals of equal duration and a shorter
  context with the same final question. Pin fixture, host, engine, model,
  tokenization and settings. Require no Factory or agent runtime.
- AC2. Record per-request timing, token counts, answers, failures, cached input
  and sampled engine memory. Missing telemetry stays unavailable. Only
  corroborated token counts support reuse conclusions.
- AC3. Exercise one pinned host and retain measurements even if retention
  does not change. Results apply only to the recorded configuration.
