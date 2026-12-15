# UX-299 Bluezone browser release gate

Codex implements [#299](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/299) for the Bluezone release path in [#248](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/248). Scope covers the existing Tailnet Cockpit and managed Factory wave, release evidence, and offline verification. No live run or host changes are authorized for this candidate.

The outbound poller owns M2 observation and invokes the installed adapter under [M2-RELEASE-IF-001 r2](../../M2-RELEASE-CHECK/M2-299/TASK.md#m2-release-if-001-r2).
The managed wave depends on #303 through `b9fe23152` for batch bounds, retained admitted work and isolated executable proof.

The native records are [spec](spec.md), [plan](plan.md), and [tasks](tasks.md).

## UX-299-IF-001@r3

The scoped Tailnet Cockpit supplies deployment preflight and durable release status by full M2 SHA. The existing prompt launcher submits the versioned workload with the expected SHA on the authenticated POST. The managed wave owns measured evidence and its artifact digests. The browser attaches validated fields from the receipt. The existing RSI journal owns the flat-result decision. The adapter waits on readiness before submission and settles only after browser verification. A verified wave failure or RSI rejection fails the check, and a completed graceful stop cancels it. A repeated SHA reuses the persisted campaign identity.

The installed adapter pins the commit, source tree, asset digest and full frontend build receipt. Preflight, the POST response, and durable campaign evidence must agree with those pins for release. A completed result requires a paired parity-qualified candidate before it can reach RSI review. A legacy browser fence without the new pin remains in custody for reconciliation.

#344 targets #309 at `686b303f1b5af0fec4a09225401c4a012fa0f250` over canonical M2 `3f4c70d3`. The fixed release itinerary is one C/D/R 8/1/8 wave on pinned Granite Q4_K_M and f16 K/V. Evidence and RSI handoffs require v2. Older workload identities and handoffs cannot qualify a release and remain historical records.
