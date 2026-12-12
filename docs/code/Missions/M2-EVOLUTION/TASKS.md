# M2 Bluezone evolution

| Field | Value |
| --- | --- |
| Program, revision and date | M2-EVOLUTION, revision 2, 2026-12-12 |
| Coordinator | Codex |
| Source authority | Muk's Bluezone directive for Runs 5.40–5.49 and the Factory integration and amendment |
| Integrated candidate | `feat/variant-evolver-and-spec-ccs` against M2 `7e8100b5b`, with the paired llama.cpp source and receipts in the campaign directory |

| Task | Outcome | Executor | Dependencies | Native record |
| --- | --- | --- | --- | --- |
| [EVOLUTION-01](EVOLUTION-01/TASK.md) | Restore paired CUDA promotion, profile and evolve Granite through four reusable CCs and ten benchmark rounds | Codex | Bluezone GPU pair, CUDA 13.2, Granite GGUFs, existing Factory DeepAgent and Cockpit | [Work and evidence](EVOLUTION-01/tasks.md) |

| Source | Allocation |
| --- | --- |
| Directive phase 1 | EVOLUTION-01/AC-001 and AC-002 |
| Directive phase 2 | EVOLUTION-01/AC-003 |
| Directive phase 3 | EVOLUTION-01/AC-004 and AC-005 |

Stage A extends the registered EVOLUTION-01 task to six methodology packages
and managed Cockpit execution. The Stage A rows in the native feature record
govern this branch. Runs 5.40–5.49 remain historical evidence.

The Stage A hardening stays within EVOLUTION-01. The writable daemon requires
operator authentication and the managed Lab requires isolated build and GPU slots.
