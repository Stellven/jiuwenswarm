# Expert precision pack helpers

Standard library: `gguf_header.py` (header reader, never touches tensor data), `pack_plan.py` (planner and map),
`pack_verify.py` (verifier). Needs numpy and gguf-py (the `gguf-py` directory of a llama.cpp checkout; set
`GGUF_PY` to it when gguf is not installed): `pack_writer.py`.

```bash
PY="${FACTORY_PYTHON:-python}"
CC=jiuwenswarm/factory/ccs/expert_precision_pack
echo '{"capability":"plan","inputs":{"source":"stock.gguf","profile":"counts.json","budget_extra_bytes":8589934592,"hot_type":"iq4_xs"}}' | "$PY" -B "$CC/run.py"
echo '{"capability":"verify","inputs":{"source":"stock.gguf","pack":"out/pack.gguf"}}' | "$PY" -B "$CC/run.py"
"$PY" -B "$CC/helpers/gguf_header.py" model-00001-of-00006.gguf   # header summary, first 4000 characters
```

The profile is `{"layers": [{"layer": 0, "counts": [..one count per expert..]}]}`, or the raw little-endian uint32
rows the routing profile analysis reads (then the tool takes the layer and expert counts from the GGUF metadata).
`pack` writes `out_dir/pack.gguf` (or `pack-0000N-of-0000M.gguf` with `max_shard_bytes`) and returns the receipt.
`zero_slots` defaults to the model's `expert_used_count` plus one.
