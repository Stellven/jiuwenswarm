# Quantized matmul kernel helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/quantized_matmul_kernel/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name quantized_matmul_kernel --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name quantized_matmul_kernel --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`calls, vector_path, tile_path, fallback_path, switch_changed`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `calls, switch_changed` to be positive. Use `--expect unchanged` for a positive-submission, zero-change control and `--expect idle` for zero submissions. Every submission must appear in exactly one path total.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name quantized_matmul_kernel --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Generate and compare the sweep

```bash
"$PY" -B "$H/switch_sweep.py" cases --block 256 --threshold 4 --experts 8 > cases.json
"$PY" -B "$H/switch_sweep.py" compare reference.json candidate.json --limit 5e-4
```

`cases` prints boundary cases: contraction sizes at one, two and five blocks, batch widths at one, the switch minus one, the
switch, the switch plus one, the kernel ceiling, ceiling plus one, 16 and 33, and for each three expert groupings (even, all tokens on one
expert, skewed with empty groups), each with the isolated cutoff prediction. Check final dispatch separately, including few-row priority and fallback. Feed them to `test-backend-ops` or an equivalent
and save the dequantize-reference and candidate outputs as JSON maps from case id to a flat list of floats. `compare` computes
NMSE per case, the metric of the backend op tests, and exits 1 on any case over the limit or missing.
