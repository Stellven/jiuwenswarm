# WAVE-FILTER · Work and verification

[TASK](TASK.md) · [Specification](spec.md) · [Plan](plan.md) · r1

- [x] T001 Implement history and measured-profile ranking, diversified selection and memory screening. B01 / AC-001.
- [x] T002 Repair native selector, Inspector, critical-path profiler and speculative verifier boundaries. B01–B03 / AC-002.
- [x] T003 Execute the requested selection, Factory boundary checks and capsule audit. V01–V02.

| AC | Blocks / interfaces | Work | Check and observed result | Run evidence |
| --- | --- | --- | --- | --- |
| AC-001 | B01 / WAVE-FILTER-IF-001@r1 | T001, T003 | V01 PASS, 67 passed | `/tmp/filtering-ccs-required-pytest.log` |
| AC-002 | B01–B03 / WAVE-FILTER-IF-001@r1, WAVE-FILTER-IF-002@r1 | T002, T003 | V01 PASS. V02 PASS, 79 passed, 101 declarations accepted and 96 native entrypoints returned a JSON result envelope. | `/tmp/filtering-ccs-focused-boundary-pytest.log`, `/tmp/filtering-ccs-audit.log` |

The local candidate used Python 3.12.16 on Linux with temporary Factory Stores, Git checkouts and sealed CC bundles. Base commit `64cfbfe7fe14995599266fcfafaae82e99651a2c` and source/test diff SHA-256 `093b02f871f437d6f2003193cfe5b9940983386508847bc3660433849a0eb74a`. Commands are recorded in `/tmp/filtering-ccs-receipt.md`.

The broader diagnostic run reproduced `test_node_contracts.py::test_check_inputs_scope_and_timing` on the base commit. Its fixture expects a failed verdict receipt for a supplied `diff_path`, and admission raises `CheckError`. Live GPU timing was outside this run. Changes to the wave or verifier interfaces invalidate the corresponding V01 or V02 evidence.
