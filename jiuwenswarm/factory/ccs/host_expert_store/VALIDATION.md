# Host expert store validation

## Invoke verify through the CC v2 Host

Run from the repository root. The command below reproduces the authoring check with the clean pinned stock
checkout and the synthetic signature fixture. It seals the capsule, runs its native capability with explicit
grants and prints a receipt.

```bash
cd "$(git rev-parse --show-toplevel)"
PY="${FACTORY_PYTHON:-python}"
CC="$PWD/jiuwenswarm/factory/ccs/host_expert_store"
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
and nonignored untracked edits relative to HEAD. Optional `env_gate` must equal `LLAMA_HOST_EXPERT_STORE`. Optional `markers` is
a JSON array of additional required INFO prefixes. Check `outputs.done` and each check in the receipt. The host
can successfully execute the verifier and return `done: false`.

## Evidence ladder

| Result | Stage and evidence |
| --- | --- |
| Unittests and helper checks on synthetic inputs | **fixture**. Exercise success, protected paths, missing or commented signatures, default-off syntax, inapplicability, and syntax failures or skips. Run the replay helper on its synthetic trace. |
| Path allowlist, protected paths, Git apply check, default-off declaration, cached gate read, INFO marker and stats-field scans, gate-unset silence | **native CC execution**. Checks source signatures and applicability without changing the checkout. |
| g++ result for new C++ units and headers | **compile** for attempted syntax checks. A skipped check has no compiler evidence and retains the native CC execution label. The configured engine build must compile all touched units and link the binary. `.cu` and `.cuh` files are scanned for markers but never syntax-checked by this probe. |
| Activation, stats, bypass, fallback and exact greedy stdout comparison | **runtime acceptance**. Run the built engine in the authorized real shell with `-lv 4` and the frozen configuration. |
| Paired measurements on the target | **hardware measurement**. Required for speed claims. |

## What the verifier cannot see

The verifier reads added lines. It does not verify the supplied checkout's commit pin; check the pin before
beginning. It cannot establish:

- whether the kernel honors the advice or how much of the resident set is actually in memory (needs `mincore` or the page-residency tool);
- whether the budget came from the ledger, since the verifier cannot read the admission arithmetic (review by inspection);
- lock ordering and the cost of the hook on the compute path;
- interaction with the native bank and with concurrent contexts sharing one pool;
- any speed or storage-traffic effect (hardware measurement only).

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

- **Fixture**. 27 tests passed on the DGX Spark with g++ 13.3, including the compile branch of the syntax probe. On a host without g++ the compile tests skip and the suite still passes. The tests cover the good diff as a native packet, protected paths, a commented and a missing marker, a stats line missing a field, a gate that enables by default, a gate without the literal 1, an env_gate other than the capsule's, an inapplicable diff, the three gate-silence cases, a missing header and a syntax error, and a working-tree check, plus the helper CLIs and the domain replay helper.
- **Native CC execution**. The verifier ran `good.diff` against the clean pinned stock checkout, read only, and returned `done: true`: allowed paths, protected paths, `git apply --check`, default-off gate, activation markers, stats fields and gate-unset silence passed. This is a fixture result, not a built candidate.
- **Compile**. All 4 C++ samples passed `g++ -std=c++17 -fsyntax-only` and the helpers and `run.py` passed `py_compile`, on the Spark against a scratch copy.
- Verified 19 source anchors at the pinned stock commit with grep, one line number per anchor in `SOURCE-MAP.md`.
- No configured engine build, candidate implementation, runtime activation, parity run or hardware measurement was performed in this revision. The capsule was authored as a method and a verifier; its builder completion criteria in `METHOD.md` are all still open.
