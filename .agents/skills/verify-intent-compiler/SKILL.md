---
name: verify-intent-compiler
description: Drive the Intent Compiler CLI (`system-ontology/compiler/intent_compile.py`), `so_check.py` validation, task-input/workspace resources, `I1`–`I6` generalization invariants, and `origin/M2` `intent.contract/2` Planner handoff schema validation the way a user does and keep the proof (plus optional `--profile full` standalone System Ontology checks). Use it before claiming Intent Compiler, workspace resource, generalization invariant, or Planner handoff changes work, before packaging or pushing, or after pulling upstream changes.
---

# Verify the Intent Compiler

The Intent Compiler (`system-ontology/compiler/intent_compile.py`) is a stateless, zero-LLM-SDK deterministic CLI that grounds natural-language or structured requests against the pinned System Ontology (`system-ontology/`), inspects node types, assembles a self-contained `intent.contract/2` Contract IR, runs an independent 16-check validator (`scripts/check_core.py`), and renders an ontology-free review sheet (`scripts/sheet_core.py`). In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), it runs alongside `system-ontology/tools/so_check.py`, the pinned `O1` `llama.cpp @ 9048bad8` engine inventory, and the `origin/M2` Planner intake/seam (`jiuwenswarm/factory/planner.py`, `requirements.py`, `ai_planner.py`, and `schemas/intent-contract-2.schema.json`). Standalone System Ontology tooling (`so_docs.py`, `so_selftest.py`, `tools/spark_kit/measure.py`, `validation/held-out/llama-cpp.yaml`, `validation/open-findings.yaml`) exists only in a full standalone System Ontology checkout (`--profile full`) and is absent in the integrated runtime checkout.

There is no server and no UI: a user runs short-lived Python CLI commands and reads exit codes, stdout/stderr, and generated files. Verifying means running those real CLI commands via subprocess in isolated disposable work directories and checking exit codes, printed verdicts, generated files, and negative fault injections.

Run every command below from the repository root (`<repo-root>`).

## Launch

Nothing stays running, so there is no server to start and no port to wait for. What a drive needs:

- Python 3.10 or later with `PyYAML` and `jsonschema`. Install the optional `pypdf` dependency for PDF inputs and the `task-input-resources` drive.
- The repository checkout as-is (`system-ontology/` and git remote ref `origin/M2` for the read-only planner seam check). No database, migration, or seed service is required.
- Isolated disposable work directories: every write-producing compiler step (`ground`, `verify`, negative fault tamper, isolated sheet render) runs inside a fresh temporary directory (`verify-ic-*`) tracked in `.claude/verify-evidence/verify-intent-compiler/scratch.txt`, leaving `system-ontology/` untouched.

Each drive starts one short-lived helper process:

```bash
python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive compiler-pipeline
```

Teardown is `cleanup` (below). If a drive is interrupted and leaves `RUNNING.lock`, `cleanup` removes both the lock and tracked scratch directories.

## Doctor

Run this first, and again whenever a result looks off. It is strictly read-only.

```bash
python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor
```

It ends with `WORTH DRIVING` (exit `0`) or `NOT WORTH DRIVING` (exit `2`) and checks:

- Python >= 3.10 and imports for `yaml` and `jsonschema`. The doctor reports `pypdf` availability separately. The resource drive needs it for PDF fixtures;
- `python -B system-ontology/compiler/intent_compile.py doctor` exits `0` and prints `READY`;
- frozen `system-ontology/ontology/node-types.draft.yaml` SHA-256 matches the checksum recorded in `system-ontology/validation/criteria.yaml` (or the frozen draft 0.9 SHA when `criteria.yaml` is absent on slimmed branches);
- `python -B system-ontology/tools/so_check.py --root system-ontology validate` exits `0`;
- `system-ontology/validation/engines/llama-cpp-9048bad8.yaml` and `system-ontology/validation/engines/check-llama-cpp-9048bad8.yaml` both exist;
- no active lock file (`.claude/verify-evidence/verify-intent-compiler/RUNNING.lock`) is present;
- informational diagnostics: current git branch, `HEAD` commit, dirty path count, and whether `.claude/skills/compile-intent` exists.

## Drive

```bash
python -B .agents/skills/verify-intent-compiler/verify_compiler.py features
python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive FEATURE [FEATURE ...]
python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive all
```

`drive all --profile auto|runtime|full` defaults to `auto`. In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `auto` resolves to the four runtime features (`compiler-pipeline`, `planner-handoff`, `task-input-resources`, `generalization-invariants`) and prints `SKIPPED` for both standalone-ontology-only features (`ontology-upgrades`, `pinned-engine-o1`). Use `--profile runtime` to select those four explicitly on any checkout, or `--profile full` on a full standalone System Ontology checkout to require all six (missing offline files fail explicitly under `full`).

The six mapped features are `compiler-pipeline`, `planner-handoff`, `task-input-resources`, `generalization-invariants` ([`features/06-generalization-invariants.md`](features/06-generalization-invariants.md)), plus the two standalone-ontology-only features `ontology-upgrades` and `pinned-engine-o1`; [`features/README.md`](features/README.md) indexes all six feature recipes and their profiles. A drive runs each feature's real CLI commands via subprocess, prints `ok` or `FAIL` for every expectation, and finishes each feature with `PROVED` or `NOT PROVED`. Exit codes: `0` when all expectations hold, `1` when any expectation fails, `2` when `doctor` refuses or arguments are invalid.

What a change needs:

| You changed | Drive |
|---|---|
| `system-ontology/compiler/` CLI, scripts, schemas, or example | `compiler-pipeline`, `planner-handoff`, `task-input-resources`, `generalization-invariants` |
| `task-input.schema.json`, `--task-dir`, resource preflight, or `muse-nvfp4-task-input-demo` | `task-input-resources`, `compiler-pipeline`, `generalization-invariants` |
| `system-ontology/ontology/`, `tools/`, or `spec/` descriptions | `compiler-pipeline`, `generalization-invariants` (plus `ontology-upgrades` in a `--profile full` standalone ontology checkout) |
| `system-ontology/validation/engines/llama-cpp-9048bad8.yaml` or mapping | `compiler-pipeline`, `planner-handoff` (plus `pinned-engine-o1` in a `--profile full` standalone ontology checkout) |
| Planner handoff contract format or `origin/M2` planner seam | `planner-handoff`, `generalization-invariants` |
| Before declaring delivery ready, packaging, or pushing | `drive all` (or `drive all --profile runtime` in the integrated runtime checkout) |

**Isolation.** `verify_compiler.py` writes `.claude/verify-evidence/verify-intent-compiler/RUNNING.lock` during a drive and refuses concurrent drives in the same checkout (in full standalone ontology checkouts, `so_docs.py` also rewrites derived docs in `system-ontology/` in place). All compiler runs (`ground`, `verify`, fault tampers, isolated sheet renders) operate only inside disposable temp directories (`verify-ic-*`). Never run two drives simultaneously against the same checkout.

**Real CLI commands by hand** (each feature file lists its exact sequence):

Runtime checkout commands (present in integrated `jiuwenswarm` / `origin/M2`):

```bash
python -B system-ontology/compiler/intent_compile.py doctor
python -B system-ontology/compiler/intent_compile.py ground --task-dir system-ontology/compiler/examples/muse-nvfp4-task-input-demo --out-dir <tmp>
python -B system-ontology/compiler/intent_compile.py ground --text "..." --id smoke-verify --out-dir <tmp>
python -B system-ontology/compiler/intent_compile.py type residency-policy expert-cache
python -B system-ontology/compiler/intent_compile.py verify --work-dir <tmp_copy>
python -B system-ontology/compiler/scripts/sheet_core.py <isolated_dir>/contract.yaml <isolated_dir>/isolated_sheet.txt
python -B system-ontology/compiler/scripts/check_core.py --request <req> --contract <contract> --ontology system-ontology
python -B system-ontology/tools/so_check.py --root system-ontology validate
git show origin/M2:jiuwenswarm/factory/planner.py
git show origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json
```

Standalone System Ontology checkout commands (`--profile full` only; these offline scripts and fixtures are absent from the integrated `jiuwenswarm` runtime checkout):

```bash
python -B system-ontology/tools/so_docs.py
python -B system-ontology/tools/so_check.py --root system-ontology check spec/muse-spark-open-on-dgx-spark/target
python -B system-ontology/tools/spark_kit/measure.py --help
python -B system-ontology/tools/so_selftest.py
```

## Evidence

Every drive writes an immutable proof folder at `.claude/verify-evidence/verify-intent-compiler/<timestamp>-<feature>/`:

- `transcript.txt`: every command as executed, complete stdout/stderr, exit code, and elapsed seconds;
- `summary.json`: feature ID, `held` boolean, timestamp, Python version, every expectation (`expectation`, `held`, `seen`), extracted `facts`, and any `open_items` honestly classified as open;
- captured artifacts copied from disposable work directories (such as verified `contract.yaml`, `check.txt`, `sheet.txt`, `ground.yaml`) so the proof can be inspected after `cleanup`.

Proof standards enforced by this skill:

- **Real user path:** Drive real CLI entrypoints via subprocess (`subprocess.run`). Never import internal compiler or ontology functions to fabricate a pass.
- **Action and resulting state:** Pair printed output checks with side-effect checks on files written, parsed YAML/JSON fields, and byte-level identity (normalized LF) against committed references.
- **Negative fault checks must be seen to fail:** `compiler-pipeline` tampers with a disposable `contract.yaml` and requires `check_core.py` to exit non-zero with `[SOURCE]`/`[SHAPE]`; `task-input-resources` proves preflight rejects missing resource files, malformed `.jsonl`, and missing `anchors.engine`, and proves `check_core.py` rejects tampered `workspace_resources` `sha256`, fabricated `supplied` bindings, `met: true` on an uploaded input, missing qualification obligations, and injected host paths; `generalization-invariants` proves authored-field CLI flags/filenames fail `[FORBIDDEN]` and Round-0 host paths fail fast in `ground` without a traceback. In a full standalone System Ontology checkout (`--profile full`), `ontology-upgrades` additionally runs `so_selftest.py` (`38 faults planted`, `0 did not behave as written`) and `pinned-engine-o1` grounds a stale revision and requires `verify` omitting `N-desc` to fail with `[SCOPE_HONESTY]`.
- The standalone offline target check (`--profile full`) records unresolved target findings in `summary.json`. The `planner-handoff` drive reads `origin/M2:jiuwenswarm/factory/planner.py` (`factory.plan/1`) and `origin/M2:jiuwenswarm/factory/schemas/intent-contract-2.schema.json` and validates both the zero-resource and supplied-input contracts against the live `origin/M2` Planner schema; an unavailable schema (e.g. unfetched `origin/M2`) is recorded under `open_items`.

The resource drive checks smoke, partial and production-candidate rankings. Every supplied need stays `met: false`. Only production candidates receive an `O<k>` qualification obligation. A mismatched HEAD stops grounding. Dirty git and non-git snapshots open `N-local-diff`, mark the description as drift or unversioned (unverified), and suppress derived `acted_through` parts. Digest cases cover hyphenated line breaks, `minItems: 1`, stale read locks and removal of orphan document state.

## Cleanup

```bash
python -B .agents/skills/verify-intent-compiler/verify_compiler.py cleanup
```

Removes ONLY the disposable scratch directories tracked in `.claude/verify-evidence/verify-intent-compiler/scratch.txt` (verified to start with `verify-ic-`) and `.claude/verify-evidence/verify-intent-compiler/RUNNING.lock`. Cleanup **never** deletes evidence folders under `.claude/verify-evidence/verify-intent-compiler/`. No background daemons are started by this skill.

## Helpers

`verify_compiler.py` uses the Python 3.10+ standard library, PyYAML and jsonschema.

- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` — read-only health check (`WORTH DRIVING` / `NOT WORTH DRIVING`).
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py features` — list mapped features and one-line descriptions.
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive <feature...> | all` — execute mapped feature recipes and save evidence.
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py cleanup` — remove tracked scratch directories and lock file while preserving all evidence folders.
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py --help` — print usage.

## Host compatibility

This skill lives in `.agents/skills/verify-intent-compiler/`, which Codex and Gemini CLI discover automatically as a shared project-local skill. For Claude Code, expose the exact same directory via a directory symlink or Windows junction at `.claude/skills/verify-intent-compiler` (avoid independent copies that drift). All commands use `python -B` and repository-relative paths, working identically on Windows PowerShell and POSIX shells.
