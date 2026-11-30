# Expert precision pack validation

## Invoke the tool through the CC v2 Host

Run from the repository root. The commands seal the capsule, run its native capability and print a receipt. `GGUF_PY`
points at the `gguf-py` directory of a llama.cpp checkout when gguf is not installed.

```bash
cd "$(git rev-parse --show-toplevel)"
PY="${FACTORY_PYTHON:-python}"
CC="$PWD/jiuwenswarm/factory/ccs/expert_precision_pack"
mkdir -p "$CC/.cc-state"
STATE="$(mktemp -d "$CC/.cc-state/authoring.XXXXXX")"
cat > "$STATE/inputs.json" <<'JSON'
{"source": "/path/to/stock.gguf", "pack": "/path/to/out/pack.gguf"}
JSON
TMPDIR="$STATE" "$PY" -B -m jiuwenswarm.ccv2.ccv2 run "$CC" verify \
  --inputs "$STATE/inputs.json" --store "$STATE/host" \
  --trusted-local --grant workspace.read > "$STATE/receipt.json"
cat "$STATE/receipt.json"
rm -r "$STATE/host"
```

For `pack` add `--grant workspace.write --grant process.exec`. Remove the temporary sealed copy before running the
factory inventory, which walks all capsule subdirectories.

## Evidence ladder

| Result | Stage and evidence |
| --- | --- |
| Unittests on a synthetic GGUF and the planner arithmetic | **fixture**. |
| `plan`, `pack`, `verify` receipts on a real stock GGUF's headers and bytes | **native CC execution**. |
| The engine loads the pack and decodes (builder capsule gate set), a stock engine and stock pack unchanged | **runtime acceptance**. Needs the Spark and an engine build. |
| Perplexity or task score and decode speed against the stock and uniform packs at equal size | **hardware measurement**. |

## What the verifier cannot see

It reads headers and bytes. It cannot establish that the hot experts are the ones the target workload needs, that a
hot bank is better than the stock bytes it replaces, that the engine decodes the pack, or any speed. It does not run
`llama-quantize`; the receipt carries the command line for the quantizer route.

## Authoring checks

```bash
GGUF_PY=/path/to/llama.cpp/gguf-py "$PY" -B -m unittest discover -s "$CC/tests" -v
PYTHONPYCACHEPREFIX="$STATE/pycache" "$PY" -m py_compile "$CC"/run.py "$CC"/helpers/*.py
"$PY" -B -m jiuwenswarm.factory.cli capsules
```

## Version 1.0.0 results

- **Fixture**. 17 tests pass: 9 build a synthetic GGUF with gguf-py (they skip without numpy and gguf-py) and 8 are
  planner and map arithmetic. They cover the exact byte budget, a tight budget, zero budget and `enabled=false`
  (stock bytes), a split output, donor and stand-in-quantizer hot banks, and four corruptions.
- **Header reading on the real target**. `gguf_header.py` read the six UD-IQ2_XXS shards of Muse Spark Open on the
  DGX Spark (headers only, standard library, nothing loaded): the facts in METHOD.
- Grepped every anchor cited in `SOURCE-MAP.md` and METHOD at the pinned stock commit (76 lookups, all found).
- Not done: a pack cut from a real checkpoint, the stock `llama-quantize` route against a real binary, engine
  loading, quality or speed.
