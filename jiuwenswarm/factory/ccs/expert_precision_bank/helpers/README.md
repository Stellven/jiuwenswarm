# Expert precision bank builder helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/expert_precision_bank/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name expert_precision_bank --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name expert_precision_bank --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`layers, banked_layers, experts, hot_experts, cold_experts, hot_nodes, cold_nodes`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `banked_layers, hot_experts, hot_nodes` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name expert_precision_bank --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Replay the remap and the combine

```bash
"$PY" -B "$H/remap_ids.py" --n-expert 256 --hot 3 17 200 --ids 17 4 200 9 --out remap.json
```

The helper builds the expert to (bank, slot) map from a hot set, prints the per-bank ids of one token (a slot whose
expert is in the other bank reads a distinct zero slot of this bank) and the bank sizes. `remap_ids.combine` is the
reference two-bank result, equal to the single-bank matmul exactly; compare a candidate's per-bank id lists with it.
