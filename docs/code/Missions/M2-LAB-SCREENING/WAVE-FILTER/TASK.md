# WAVE-FILTER · Factory wave filtering and capsule repairs

## 1. Identity

| Field | Value |
| --- | --- |
| Revision / date | r1 / 2026-12-15 |
| Parent register | [M2 Lab screening](../TASKS.md) |
| Executor | Factory / Codex |
| Source and scope | December 15 filtering and capsule audit mission, sections 1–3. Applies to Factory wave selection and capsule verification. GPU benchmarking and product changes are outside this task. |
| Architecture | [Factory integration, Scheduler and Actor boundaries](../../../../architecture/factory/INTEGRATION.md) and [Factory amendment](../../../../architecture/factory/AMENDMENT.md) |
| Branch and base | `feat/improve-filtering-and-ccs` at `64cfbfe7f` |
| Implementation | `jiuwenswarm/factory/` and `tests/factory/` |

## 2. Spec Kit registry

The directory containing this TASK is the registered feature. [spec.md](spec.md) owns acceptance, [plan.md](plan.md) owns the design and checks, and [tasks.md](tasks.md) records verification. The requested local receipt is `/tmp/filtering-ccs-receipt.md`.

## 3. Dependencies

The stock/parent and screened-option admission rules from [SCREENING-IF-001@r2](../SCREENING-226/TASK.md#screening-handoff-agreement) apply before ranking. Tier 3 profiles are optional.

## 4. Embedded cross-module agreements

| Interface | Provider / consumers | Semantics and compatibility | Boundary verification |
| --- | --- | --- | --- |
| WAVE-FILTER-IF-001@r1 | Tactics Ledger and Tier 3 profile loader / Scheduler and `scheduler.select_cdr_wave` | Read optional newest-first tactic rows with exact slot choices and any available target, model, pack and source pins. `decode_gain_pct` is measured gain against a matched baseline. `kernel_bottleneck` is the class observed for that attempt. Retain explicit negative rules and admissible controls. The selector returns choice maps and funnel counts. A malformed profile or target mismatch fails validation. Repeated planning against the same inputs is deterministic and read-only. | V01 |
| WAVE-FILTER-IF-002@r1 | `factory.engine_inspector.verify_source` / Node Check and standalone Checker | Compare fresh clean HEAD to the task or checker pin. The optional text ports `commit` and `observed_commit` are synonymous citations. A node evidence check requires an unpinned citation from the referenced records. The declaration marks both with `candidate_input_alias`. Supplied aliases must agree. A standalone check can rely on the pin alone. Return a check verdict for missing pins, inconsistent values or dirty HEAD. Calls can be retried against the current checkout. | V02 |
| Existing CCv2 process contract | `eval.profile_critical_path` and `engine.build_speculative_verify` / CCv2 host | The runners return the standard outcome envelope and only declared outputs. A completed check returns its measured pass/fail verdict in the outputs. Errors carry a structured code and message. | V02 |

## 5. Changes and unresolved decisions

This is the initial registration. No product obligations or existing screening evidence change.
