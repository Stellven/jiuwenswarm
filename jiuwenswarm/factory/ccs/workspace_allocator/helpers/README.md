# Workspace allocator helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/workspace_allocator/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name workspace_allocator --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name workspace_allocator --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`reserved_bytes, peak_bytes, n_ubatch_requested, n_ubatch_admitted, reserves, alloc_failures`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `reserved_bytes, reserves` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name workspace_allocator --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Read compute buffer sizes and check a budget

```bash
"$PY" -B "$H/workspace_budget.py" load.server.log --budget-bytes 2147483648
```

Reads the stock `compute buffer size = <n> MiB` lines of a load log captured at `-lv 4`, sums them by buffer type and compares
the total with a budget. It prints the total and `within_budget` and exits 1 when the total exceeds the budget. Use it on
the gate-unset and gate-set logs and compare the totals with `reserved_bytes`. The module also offers `fit_linear` (two
measured `(n_ubatch, bytes)` points to a fixed and a per-token term), `predict` and `admit_ubatch`, which picks the largest
divisor of `n_batch` that fits. These order the search only; the component must measure each candidate, since compute buffers are
not exactly linear.
