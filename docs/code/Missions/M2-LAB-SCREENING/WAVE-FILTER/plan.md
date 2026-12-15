# WAVE-FILTER · Implementation and verification

[TASK](TASK.md) · [Specification](spec.md) · r1 / 2026-12-15 · `feat/improve-filtering-and-ccs`

The implementation follows the Factory amendment and the December 15 mission. It runs on Linux using Python 3.12 and the existing SQLite Factory Store. The [TASK](TASK.md#4-embedded-cross-module-agreements) owns the interfaces. The Scheduler consumes Lab exclusions and optional profiles before full-combination selection. The capsule audit uses trusted-local CCv2 execution.

| Block | Responsibility | Paths and dependencies |
| --- | --- | --- |
| B01 | Index scoped history, rank by measured class and prediction, rotate compute choices, and retain wave controls. | `post_cartesian_predictor.py`, `variant_matrix.py`, `tactics_ledger.py`, `scheduler.py`, and `ccs/cdr_wave_selector/`. Consumes WAVE-FILTER-IF-001@r1. |
| B02 | Verify fresh source pins and bind optional candidate aliases to cited records. | `ccs/engine_inspector/`, `node_contract.py`, and `node_check.py`. Implements WAVE-FILTER-IF-002@r1. |
| B03 | Restore native CCv2 dispatch and declared outputs for audited capsules. | `ccs/profile_critical_path/` and `ccs/speculative_verify/`. Uses the existing CCv2 process contract. |

## Verification design

Run from `/home/tcpuser01/worktrees/improve-filtering-ccs` with `/home/tcpuser01/jiuwenswarm-m2/.venv/bin/pytest`. Reuse local Store, Git and CCv2 fixtures. The local receipt records exact invocations and results.

| Check | Level / scope | Fixtures and expected result |
| --- | --- | --- |
| V01 | Block and boundary / B01 / AC-001, AC-002 | Run the four requested Factory test modules with `-o addopts="" -v`. Scoped exact history, changed profiles, diversity, anchor order, memory screening and native selector receipts meet the specification. Every selected test passes. |
| V02 | Boundary / B02 and B03 / AC-002 | Run Inspector input hardening, Scheduler CCs, node verdict integrity, Lab quality report, host profile evidence and uSmith CC and Factory loop suites. Exercise real local CC dispatch and temporary Git checkouts. Validate every `cc.yaml` with CCv2 and run `run.py` and `verify.py` entrypoints in isolated processes with an unknown capability packet. Check the result envelopes and zero process failures. |

The software adapts to optional evidence and does not change Lab delivery custody. Overall screening system verification is tracked by [SCREENING-226](../SCREENING-226/tasks.md). This task has no external-service prerequisite.
