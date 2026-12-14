# FE-314 implementation and verification

Python 3.12 and isolated Factory SQLite stores. The existing host reservation ordering remains the authority for check custody.

| Block | Behavior and dependency |
| --- | --- |
| FE-314/B01 | Project reservation custody into actor feedback. Guard advertised reuse at reservation time with the exact digest map and binding. |
| FE-314/B02 | Replay settled CC results in ledger order within the current generation and binding. Compare cited receipt content for progress accounting and route exhaustion through the existing Scheduler repair path. Reuse the final's `fix_turns` limit with a minimum of two realignments. |
| FE-314/B03 | Exercise overall verification and authoritative graph completion through existing calls and citation gates. Depends on B01. |

| Check | Level | Procedure and expected result |
| --- | --- | --- |
| FE-314/V01 | Connected boundary | From the repository root, run `tests/factory/test_evidence_alignment.py` with the M2 venv, private `TMPDIR` and `--basetemp`, and `--no-cov`. The synthetic map and bounded reads exercise supersession, exact reuse, duplicate widening, dropping coverage, late completion, reopen, isolated restart and Scheduler completion. |
| FE-314/V02 | Compatibility | Under the same CPU-only setup run the existing node check, verdict, Scheduler repair, discretion and transport regression tests. Passing fixtures preserve source integrity, replacement sign-off invalidation and both serial and parallel Scheduler behavior. |

Live system verification is out of scope for this isolated repair.
