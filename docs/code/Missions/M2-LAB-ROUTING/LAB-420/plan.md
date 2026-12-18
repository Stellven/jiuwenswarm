# LAB-420 · Implementation and verification

[Task](TASK.md) · [Acceptance](spec.md) · Revision 1 · 2026-12-16

| Block | Interface | Check and expected result |
| --- | --- | --- |
| B1 · Profile and owner routing | LAB-IF-379, LAB-IF-420 | V1 · Exercise shared SQLite dispatch with temporary UUID locks and Manager mailboxes. Check contention, replay and lease cleanup after Cockpit timeouts and interrupted seed qualification. |
| B2 · Native wave request | LAB-IF-420 | V2 · Use real Agent, Manager and paired benchmark code with temporary files and simulated build and GPU outputs. Check SSH sources, all-failed and mixed builds, stock-only results, incomplete device pairs and report integrity. |
| B3 · Cockpit integration | LAB-IF-420 | V3 · Run Factory CI, deterministic replay and focused native evidence, release, profile and Cockpit regressions. Preserve the existing certification boundaries. |
| B4 · Managed execution | LAB-IF-420 | V4 · Exercise screened, resident and combined runs. Check duplicate launches, a rejected shortlist, metered time and replay after changing the retained driver or screen. |
| B5 · Report delivery | LAB-IF-420 | V5 · Check read-only queue reconciliation, policy binding and retry using a loopback webhook. Use the opt-in Cockpit test on Bluezone for separate live evidence. |

Live verification requires the provisioned Bluezone devices, Spark workers,
operator credentials, pinned engine and model. Record this separately from
the offline tests.
