# T3-268 · Optional Bluezone decode profiling

[Register](../TASKS.md) · [Spec](spec.md) · [Plan](plan.md) · [Verification](tasks.md)
Revision 1, 2026-12-14. The Lab owner requested a single M2 branch with four reviewable commits.
Preserve scored evidence and existing per-GPU leases. No implicit activation on old requests.

## T3-IF-1 r1
The Scheduler requests a profile of selected qualified candidates. Lab binds an independent diagnostic
to its parent evidence and emits factory.kernel-profile/1. The analyzer, subsequent wave, RSI and
Cockpit consume verified evidence. Only operators select executable paths, mounts and devices.
