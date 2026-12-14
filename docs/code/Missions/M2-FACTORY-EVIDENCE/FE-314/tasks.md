# FE-314 work and evidence

- [x] Reproduce missing candidate custody in a two-CC synthetic task before implementation. The red command and failure are retained privately.
- [x] Implement exact actor feedback, guarded reuse and stale retry rejection for B01.
- [x] Implement persisted Scheduler repair accounting for B02 without charging the capsule fix-turn ledger.
- [x] Exercise the existing verdict, citation and successor gates for B03.

| Acceptance | Block | Check | Evidence |
| --- | --- | --- | --- |
| FE-314/AC-01 | B01 | V01, V02 | PASS, synthetic actor next-work and capability replay, stale request rejection |
| FE-314/AC-02 | B02 | V01, V02 | PASS, synthetic receipt and restart replay, existing Scheduler repair and transport tests |
| FE-314/AC-03 | B03 | V01, V02 | PASS, synthetic Scheduler completion and existing verdict integrity tests |

The scoped CPU selection passed 176 distinct tests, including all four replay cases. Three discretion failures reproduced on the M2 baseline and were excluded from the passing selection. The fixture that binds an arbitrary loopback port was also excluded from the final selection. Two Scheduler cases that share the fixed fixture port passed on a serial rerun.

Candidate, binding, verdict or closure changes require re-running the affected checks. Exact commands and raw output are retained outside the repository.
