---
name: pd-disaggregated-parallelism
description: Develop and verify a split prefill/decode deployment with explicit KV transfer and colocated fallback.
---

Use [METHOD.md](METHOD.md) to pin placement and KV compatibility, then run `preflight` and scope any source change with `check_patch`. Gather offer, receive, acknowledgement and fallback evidence in the format in [CHECKER.md](CHECKER.md). Use the Factory/Lab deployment route to collect paired TTFT and ITL measurements and real fault results.
