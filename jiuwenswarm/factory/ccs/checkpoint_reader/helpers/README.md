# Checkpoint reader helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/checkpoint_reader/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name checkpoint_reader --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name checkpoint_reader --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`tensors, shards, bytes_indexed, expert_tensors, rejected`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `tensors, bytes_indexed` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name checkpoint_reader --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Validate a checkpoint directory

```bash
"$PY" -B "$H/validate_ranges.py" /absolute/path/model-00001-of-00002.gguf
```

Reads only the GGUF header and tensor directory of one shard (at most 64 MiB), never tensor data. It prints the index
counts the candidate should report (`tensors`, `bytes_indexed`, `expert_tensors`, `rejected`) and the hard and soft problems
it finds. It exits 1 on a hard problem: an unaligned offset, a range outside the file, a partial overlap or a duplicate name. Compare the
candidate's stats line with this output, shard by shard. `expert_range` in the module computes a slice's byte range with the stock arithmetic.
