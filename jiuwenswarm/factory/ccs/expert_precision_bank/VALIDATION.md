# Expert precision bank validation

## Invoke verify through the CC v2 Host

Run from the repository root. The command below reproduces the authoring check with the clean pinned stock
checkout and the synthetic signature fixture. It seals the capsule, runs its native capability with explicit
grants and prints a receipt.

```bash
cd "$(git rev-parse --show-toplevel)"
PY="${FACTORY_PYTHON:-python}"
CC="$PWD/jiuwenswarm/factory/ccs/expert_precision_bank"
mkdir -p "$CC/.cc-state"
STATE="$(mktemp -d "$CC/.cc-state/authoring.XXXXXX")"
"$PY" -B - "$FACTORY_LLAMA_SOURCE" "$CC/tests/fixtures/good.diff" \
  > "$STATE/verify-inputs.json" <<'PYTHON'
import json
import sys
print(json.dumps({"checkout": sys.argv[1], "diff_path": sys.argv[2]}))
PYTHON
TMPDIR="$STATE" "$PY" -B -m jiuwenswarm.ccv2.ccv2 run "$CC" verify \
  --inputs "$STATE/verify-inputs.json" --store "$STATE/host" \
  --trusted-local --grant workspace.read --grant process.exec \
  > "$STATE/verify-receipt.json"
cat "$STATE/verify-receipt.json"
```

Retain the receipt with the task. Remove the temporary sealed copy before running the factory inventory, which
walks all capsule subdirectories.

```bash
rm -r "$STATE/host"
```

For a builder run, replace the two inputs with the absolute paths to the owned Git checkout root and the
authored diff. Supply a diff whose preimage matches that checkout. Omit `diff_path` to check staged, unstaged
and nonignored untracked edits relative to HEAD. Optional `env_gate` must equal `LLAMA_EXPERT_PRECISION_BANKS`. Optional
`markers` is a JSON array of additional required INFO prefixes. Check `outputs.done` and each check in the receipt.
The host can successfully execute the verifier and return `done: false`.

## Evidence ladder

| Result | Stage and evidence |
| --- | --- |
| Unittests and helper checks on synthetic inputs | **fixture**. Exercise success, protected paths, missing or commented signatures, default-off syntax, inapplicability, and syntax failures or skips. Run the remap replay helper. |
| Path allowlist, protected paths, Git apply check, default-off declaration, cached gate read, INFO marker and stats-field scans, gate-unset silence | **native CC execution**. Checks source signatures and applicability without changing the checkout. |
| g++ result for new C++ units and headers | **compile** for attempted syntax checks. A skipped check has no compiler evidence and retains the native CC execution label. The configured engine build must compile all touched units and link the binary. `.cu` and `.cuh` files are scanned for markers but never syntax-checked by this probe. |
| Activation, stats, bypass, fallback, exact greedy stdout and logit comparison | **runtime acceptance**. Run the built engine in the authorized real shell with `-lv 4` and the frozen configuration. |
| Paired measurements on the target | **hardware measurement**. Required for speed claims; quality needs the paired quality measurement. |

## What the verifier cannot see

The verifier reads added lines. It does not verify the supplied checkout's commit pin; check the pin before
beginning. It cannot establish:

- that the remap is right (no -1, distinct zero slots, per-bank ids), which the id replay and runtime acceptance cover;
- that the combine sits before the bias, the post-expert norm and the router weights;
- that both bank types stay on a CUDA graph-capturable `mul_mat_id` path;
- where each bank is placed (effective buffer type), speed, memory or quality.

## Authoring checks

Run local verification from the repository root with `PY`, `CC` and `STATE` from the example above.

```bash
TMPDIR="$STATE" "$PY" -B -m unittest discover -s "$CC/tests" -v
for sample in "$CC"/samples/*.cpp; do
  g++ -std=c++17 -fsyntax-only "$sample" || exit 1
done
PYTHONPYCACHEPREFIX="$STATE/pycache" "$PY" -m py_compile "$CC"/helpers/*.py
"$PY" -B -m jiuwenswarm.factory.cli capsules
```

## Version 1.0.0 results

- **Fixture**. 26 tests, from the weight pack compiler's verifier suite adapted to this capsule's paths, gate,
  markers and stats fields, plus the remap and combine replay (a map covering every expert once, ascending slots,
  distinct zero slots, and the two-bank sum equal to the single-bank result for empty, partial and full hot sets).
  Compile-branch tests skip on a host without g++.
- **Compile**. Not run in this revision: the four C++ samples are syntax-checked by the authoring command above on a
  host with g++.
- Grepped every anchor cited in `SOURCE-MAP.md` and METHOD at the pinned stock commit (76 lookups, all found).
- No configured engine build, candidate implementation, runtime activation, parity run or hardware measurement was
  performed in this revision. The capsule was authored as a method and a verifier; its builder completion criteria in
  `METHOD.md` are all still open.
