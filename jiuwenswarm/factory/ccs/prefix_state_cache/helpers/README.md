# Prefix state cache helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/prefix_state_cache/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name prefix_state_cache --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name prefix_state_cache --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`saves, hits, misses, evictions, tokens_reused, peak_bytes`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `hits, tokens_reused` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name prefix_state_cache --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Replay a save and load sequence

```bash
"$PY" -B "$H/replay_prefix.py" trace.jsonl --limit-bytes 4194304 --bytes-per-token 1024 --policy reuse
```

Supply one JSON object per line with `op` (`save` or `load`), a `tokens` list and an optional `identity`. The helper models
the server prompt cache: contained prompts are skipped, entries fully contained in a new prompt are removed, over-limit entries
are skipped, and a load reuses the longest common prefix of an entry with the same identity when at least 25 percent of that
entry is kept. `fifo` evicts the oldest insertion (stock), `reuse` the least recently reused. It prints `saves`, `hits`, `misses`,
`evictions`, `tokens_reused` and `peak_bytes`, and exits 1 if the peak exceeded the limit. Run the candidate's implementation on the same
trace and require the same counts. Run both policies and keep the trace where they differ as the regression case.

For a load event, supply `resumed` from the final slot accounting to model partial reuse.
Omitting it models an ideal full match. A `{"op":"failure"}` event retires all retained
states and stops component accounting. Both FIFO and reuse here retain entries; compare
stock's consuming restore with an actual server run.
