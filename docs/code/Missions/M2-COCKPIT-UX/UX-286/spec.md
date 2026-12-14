# UX-286 specification

[TASK](TASK.md) · Revision 1 · 2026-12-14

| AC | Issue clauses | Observable result |
| --- | --- | --- |
| UX-286/AC-001 | 1, 5 | Both plots render light historical marks, visible stock and frontier marks, and readable winner labels inside the plot. Hardware selection changes the available strata and the plotted points. |
| UX-286/AC-002 | 2–4 | Supported Bluezone receipts populate table and chart memory values. Gate 3 displays TTFT, peak VRAM and the per-card limit. The kernel card reports the latest available profile with bandwidth provenance, CUDA ops and recommended targets. Missing measurements show as gaps. |
| UX-286/AC-003 | 6, 7 | The benchmarking and trajectory controls show campaign iteration or the idle CTA. The Overview links to the active campaign and shows its ID, progress and phase. The legacy RSI composite and Bluezone Roofline are labeled with their respective sources. |

The preview runs on `127.0.0.1:19299` from the worktree build and reads the two authorized extra stores. The running production campaign and service are outside the verification boundary.
