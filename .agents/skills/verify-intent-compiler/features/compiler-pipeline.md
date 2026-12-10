# Compiler pipeline

The Intent Compiler CLI (`system-ontology/compiler/intent_compile.py`) grounds a natural-language or JSON request against the pinned System Ontology, inspects node types, assembles a self-contained `intent.contract/2` Contract IR from a semantic `decision.yaml`, validates it through an independent 16-check subprocess (`check_core.py`), and renders an ontology-free human review sheet (`sheet.txt`).

## Sub-features

- `compiler-isolation-and-dup-keys` AST-checks `check_core.py` (no imports from `ground_core` / `assemble_core`) and `sheet_core.py` (stdlib + `yaml` only), and proves `so_check.py validate` rejects duplicate YAML description keys with a line/column location.
- `compiler-doctor` checks Python packages, compiler references, and pinned target health (`READY`).
- `compiler-ground` normalizes a plain-text request and emits `request.json` and `ground.yaml` with pinned engine match status.
- `compiler-type` prints exact verbatim node-type definitions (`forms`, `takes`, `gives`, `owns_state`, `rules`) for requested IDs.
- `compiler-verify` re-assembles `muse-nvfp4-preload` in a disposable directory, passes all 16 independent checks (`0 findings`), and reproduces `contract.yaml` and `sheet.txt`.
- `compiler-negative-fault` tampers with a disposable `contract.yaml` and proves `check_core.py` exits non-zero with `[SOURCE]` or `[SHAPE]`.

## How to get to it (user POV)

- Run `python -B system-ontology/compiler/intent_compile.py doctor`.
- Run `python -B system-ontology/compiler/intent_compile.py ground --text "<request>" --id <slug> --out-dir <work-dir>`.
- Run `python -B system-ontology/compiler/intent_compile.py type residency-policy expert-cache`.
- Run `python -B system-ontology/compiler/intent_compile.py verify --work-dir <work-dir>`.
- Run `python -B system-ontology/compiler/scripts/check_core.py --request <req.json> --contract <contract.yaml> --ontology system-ontology`.

## Driving it with verify_compiler

Preconditions:

- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive compiler-pipeline`. It executes these actions in order:

- **Import isolation & duplicate YAML key check.** AST-scans `check_core.py` (forbids `ground_core`/`assemble_core` imports) and `sheet_core.py` (allows stdlib + `yaml` only), then runs `so_check.py --root <scratch> validate` on a disposable workspace containing duplicate key `a` and expects exit `1` with `[schema] duplicate.yaml` and `line 2, column 1: the key 'a' is written twice`.
- **Doctor check.** Runs `python -B system-ontology/compiler/intent_compile.py doctor`. Expect exit `0` and final line `READY`.
- **Ground a plain-text request.** Runs `python -B system-ontology/compiler/intent_compile.py ground --text "Add optional startup preloading of top-frequency MoE experts from an offline ranking table into the GPU expert cache for Muse Spark Open NVFP4 on DGX Spark." --id smoke-verify --out-dir <tmp_ground>`. Expect exit `0`, both `ground.yaml` and `request.json` written, and `subject.engine.inventory_matches_pinned: true`.
- **Inspect node types.** Runs `python -B system-ontology/compiler/intent_compile.py type residency-policy expert-cache`. Expect exit `0`, `missing: []`, and both `expert-cache` and `residency-policy` definitions printed.
- **Re-verify example in a disposable copy.** Copies `request.json`, `decision.yaml`, and `meta.json` from `system-ontology/compiler/examples/muse-nvfp4-preload` into `<tmp_copy>` and runs `python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_copy>`. Expect exit `0`, `0 findings`, `CONTRACT READY`, and generated `contract.yaml` and `sheet.txt` matching the committed example outputs (LF-normalized).
- **Tamper negative fault check.** Copies the verified contract to `<tmp_tamper>`, deletes `subject.model.profile`, and runs `python -B system-ontology/compiler/scripts/check_core.py --request <tmp_tamper>/request.json --contract <tmp_tamper>/contract.yaml --ontology system-ontology --out-check <tmp_tamper>/check.txt`. Expect non-zero exit code and a `[SOURCE]` or `[SHAPE]` finding in stdout.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-compiler-pipeline/` holds `transcript.txt`, `summary.json`, `smoke-ground.yaml`, `smoke-request.json`, `verified-contract.yaml`, `verified-check.txt`, and `verified-sheet.txt`.

## Gotchas

- Never run `verify` or fault tampers directly on `system-ontology/compiler/examples/muse-nvfp4-preload`; always work in a disposable temp copy so the committed example stays clean.
- Always pass `-B` to Python (`PYTHONDONTWRITEBYTECODE=1`) so `__pycache__` files are not left inside `system-ontology/compiler/scripts/`.
- Repository checkout paths may contain spaces; quote path arguments or pass explicit argv lists in subprocesses.
- `check_core.py` returns exit `1` on `[SHAPE]` before running deeper checks if required schema fields are missing; dropping `subject.model.profile` triggers `[SOURCE]` (or `[SHAPE]` if schema requires it), both of which prove the independent validator catches contract tampering.
