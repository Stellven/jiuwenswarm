# UX-331 implementation plan

| Block | Responsibility | Verification |
| --- | --- | --- |
| B01 | Validate original campaign, requested budget, closed Factory batches and the current delivery | V01. Isolated SQLite replays with positive and missing or mismatched batch fixtures |
| B02 | Bind both measurement tiers to source, build, runtime and active authorization | V02. Paired rate, parity, runtime and cross-wave receipt regression fixtures |
| B03 | Project handoff and withheld completion, preserve measurement history, and validate starting points | V03. Refresh, legacy observations, source selection and built Chromium replay |
