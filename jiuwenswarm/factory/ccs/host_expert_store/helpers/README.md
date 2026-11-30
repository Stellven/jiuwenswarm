# Host expert store helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/host_expert_store/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name host_expert_store --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name host_expert_store --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`hits, misses, evictions, advised_bytes, peak_bytes`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `hits, advised_bytes` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name host_expert_store --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Replay the admission policy

```bash
"$PY" -B "$H/replay_policy.py" trace.jsonl --budget-bytes 8388608 --expert-bytes 4194304 --policy lfulru --pin 3:17
```

Supply one JSON object per line with an integer `layer` and a list of `experts` in demand order. The helper
replays the trace against a budgeted resident set for `lru`, `lfu` or `lfulru`, with optional pinned experts, and prints
`hits`, `misses`, `evictions`, `advised_bytes` and `peak_bytes`. It exits 1 if a pinned expert was evicted or the peak exceeded the
budget. Run the candidate's implementation on the same trace and require the same counts. The helper replays the
policy only; it says nothing about kernel residency.
