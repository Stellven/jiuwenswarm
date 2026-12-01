# Sequence KV manager helpers

From the repository root, set the Python and helper paths.

```bash
PY="${FACTORY_PYTHON:-python}"
H=jiuwenswarm/factory/ccs/sequence_kv_cache/helpers
```

Each helper accepts `--help`. The tests use synthetic inputs.

## Read markers and counters

```bash
"$PY" -B "$H/check_markers.py" run.server.log --name sequence_kv_cache --require-active
"$PY" -B "$H/check_stats.py" run.server.log --name sequence_kv_cache --expect engaged
```

Capture the log at `-lv 4` through orderly exit. `check_markers.py` lists the active, inactive and stats lines and
the effective load modes. `--require-active` requires one active line and no inactive line, `--require-mmap` adds
the sole-mode check. `check_stats.py` requires one stats line carrying every field in
`kv_bytes, n_ctx_requested, n_ctx_admitted, pos_peak, seq_releases, slot_failures`, applies the arithmetic rules in its `RULES` list and, with `--expect engaged`,
requires `kv_bytes, pos_peak` to be positive. Use `--expect idle` for a stock fallback. Require one inactive decision and the restored request. Stock allocation bytes may be positive.

## Prove the gate-unset arm

```bash
"$PY" -B "$H/check_markers.py" candidate-unset.server.log --name sequence_kv_cache --expect-silent
"$PY" -B "$H/compare_outputs.py" stock.stdout candidate-unset.stdout candidate-set.stdout
```

`--expect-silent` exits nonzero for any line carrying the prefix, including unrecognized marker kinds.
`compare_outputs.py` compares the captured stdout byte for byte and reports the first differing offset.

## Check the byte arithmetic and the clamp

```bash
"$PY" -B "$H/kv_ledger.py" --layers 43 --n-embd-k 512 --n-embd-v 512 --n-ctx 32768 --admitted-bytes 1073741824 --type-k q8_0 --type-v q8_0
```

Computes bytes per cell as the sum over layers of the K and V row sizes (`ggml_row_size`, whole blocks only), the total for a
context, and the largest context padded to 256 that fits the admitted bytes (per sequence, rounded as stock does, when the
cache is not unified and `--no-unified` and `--n-seq-max` are given). It prints `n_ctx_requested`, `n_ctx_admitted` and `kv_bytes`, and exits
1 when nothing fits. Use per-layer widths from the model (`n_embd_k_gqa`, `n_embd_v_gqa`); a layer with no V cache passes 0. The result is
an estimate for a plain cache: compare it with the live memory object’s allocation breakdown and record the difference for windowed
and compressed models.
