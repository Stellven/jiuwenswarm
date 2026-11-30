# CPU weight repack helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/cpu_weight_repack/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name cpu_weight_repack --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name cpu_weight_repack --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`tensors, bytes_in, bytes_out, fallback_tensors, selfcheck_fail`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `tensors, bytes_out` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name cpu_weight_repack --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Check the layout and a toy kernel

```bash
"$PY" -B "$H/repack_reference.py" --blocks 3 --interleave 8
```

Builds random IQ2_XXS-shaped blocks (a half scale and 64 quantized bytes), repacks four rows into the interleaved
layout, unpacks them and compares. It prints `roundtrip_exact`, `bytes_in` and `bytes_out`, and exits 1 unless the
round trip is exact and the sizes are equal. The module also holds a toy gemv over the plain and the repacked layout (a signed
byte times the half scale in place of the real grid decode), which the unit tests use to show that a layout-only change
leaves the result unchanged. Use the same replay shape against the candidate's pack and unpack, then compare its real kernel with
the plain dot on shared Q8_K activations.
