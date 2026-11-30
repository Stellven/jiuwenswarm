# Speculative decoder helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/speculative_decoder/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name speculative_decoder --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name speculative_decoder --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`drafts, tokens_drafted, tokens_accepted, depth_changes, depth_last, depth_max`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `drafts, tokens_drafted` to be positive. Use `--expect idle` for a run that should not engage.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name speculative_decoder --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Replay the depth controller

```bash
"$PY" -B "$H/depth_controller.py" accept.jsonl --d-max 4 --marginal-cost 0.25
```

Supply one JSON object per line with `accepted_fraction` (0 to 1), the fraction of the drafted tokens that the target accepted
at that step. The helper runs the reference controller: it drafts the depth that maximizes expected accepted tokens per
verification cost, accepts that fraction of the drafted tokens, updates its exponential acceptance estimate, and prints the
stats-line fields (`drafts`, `tokens_drafted`, `tokens_accepted`, `depth_changes`, `depth_last`, `depth_max`) and the depth at each
step. Record the accepted count per step from the candidate's `common_speculative_accept` call and replay the same fractions, then
require the same depth sequence.
