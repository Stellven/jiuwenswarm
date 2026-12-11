# Generalization invariants (I1–I6)

The Intent Compiler (`system-ontology/compiler/intent_compile.py`) and Stage-1 orchestrator must generalize across arbitrary engineering requests, target specs, and local workspace inputs without overfitting to a single model/target or trapping the model in unwinnable verification loops. This feature recipe encodes the six permanent invariants (`I1`–`I6`) distilled from post-fix failure analysis and drives deterministic CLI and static checks for them on every runtime verification pass.

## Invariant-to-failure map

| Invariant | Historical failure prevented | Deterministic enforcement |
|---|---|---|
| `I1` Joint satisfiability & Round-0 fail-fast | Requests containing CLI flags/filenames/URLs were copied verbatim into `/objective/request` and then rejected by `[FORBIDDEN]`, making compilation mathematically impossible; host paths in prose wasted 3 LLM retry rounds before failing `[FORBIDDEN]`. | Dirty provenance requests (flags, filenames, URLs, YAML-hazardous notes) must ground and verify with `0 findings`; real OS host paths in prose must fail immediately in `ground` (exit != 0, clean `[ERROR]` naming the offending field, 0 LLM calls). |
| `I2` Field-ownership separation | Loosening `[FORBIDDEN]` globally would allow compiler-authored obligations, arm settings, scope rationales, or need descriptions to leak CLI flags or source/model filenames. | Verbatim provenance fields (`/objective/request`, `/execution_constraints/operational_notes/*`, quotes) allow dirty request tokens, while injecting any CLI flag, filename, or URL into compiler-authored fields MUST still fail `check_core.py` with `[FORBIDDEN]`. |
| `I3` Cross-stage seam monotonicity | Contracts accepted with `0 findings` by Intent Compiler could be silently rejected by Stage-2 Planner intake (`requirements.problems`), breaking Stage-1 -> Stage-2 handoff. | Verified contracts covering multi-resource tasks, `behavior` requirements (`polarity: none`), and empty-observed build smokes are probed against Planner intake (`tests/factory/test_intent_compiler_invariants.py`, P7). |
| `I4` Retry-round isolation, deduplication & atomic publication | Round-2 `[ASSEMBLE-ERROR]` leaked stale Round-1 `check.txt` findings; `check_core.py` errors were printed twice; failed runs could leave unverified `contract.yaml` exposed. | Orchestrator unlinks prior `check.txt`/`contract.yaml`/`sheet.txt` before each `verify`, deduplicates stdout/check output, hints canonical IDs on undefined `N-*`/`U-*`, and HTTP returns 404 / `planner_compatible: false` for any non-succeeded run (`test_intent_compiler_invariants.py`, P5). |
| `I5` Security filter precision & input robustness | Over-broad slash regexes corrupted API routes (`/v1/chat/completions`), container fixture paths (`-m /fixture.gguf`), units (`273 GB/s`), or truncated YAML scalars to EOL; blank optional JSON fields, colliding upload names, null `read_doc` slices, or Windows >260-char paths caused avoidable 400s/crashes. | `_HOST_PATH` / `public_value()` preserves non-host slash expressions and YAML quoting while redacting real OS paths; HTTP normalizes blank optional fields and suffixes colliding uploads; non-git `code_dir` uses extended paths internally without leaking `\\?\` (`test_intent_compiler_invariants.py`, P3 & P6). |
| `I6` Target agnosticism & anti-overfitting | Hardcoded Muse requirement IDs (`c-mem`, `c-quality`, `c-context`) and assuming every target requirement has a numeric `quantity` caused `KeyError: 'quantity'` on `spec/qwen-flash-on-pc/target` (`c-equiv`, `kind: behavior`). | Dynamic discovery runs `doctor` + `ground` on EVERY `*target*.yaml` under `system-ontology/`; static AST/regex scan forbids hardcoded Muse requirement IDs or model names (`muse`, `mimo`, `stories260k`) in `ground_core.py`, `assemble_core.py`, and `check_core.py`; `behavior` requirements accept `relation: holds` and reject numeric relations with `[DIRECTION]`. |

## Sub-features

- `gen-all-targets-ground` dynamically discovers every `*target*.yaml` under `system-ontology/` and proves each exits `0` (`READY`) in `doctor` and exits `0` with zero `KeyError` in `ground`.
- `gen-static-anti-overfit` AST- and regex-scans `ground_core.py`, `assemble_core.py`, and `check_core.py` to assert zero hardcoded Muse requirement IDs (`c-mem`, `c-quality`, `c-context`) or model names (`muse`, `mimo`, `stories260k`).
- `gen-dirty-provenance-vs-authored` grounds and verifies a dirty engineering `intent.task-input/1` request (CLI flags, model/source filenames, URLs, YAML-hazardous operational notes) with `0 findings`, then proves tampering compiler-authored fields (`obligations[0].statement`, `scope.parts[0].why`) fails `check_core.py` with `[FORBIDDEN]`.
- `gen-host-path-fail-fast` proves `intent_compile.py ground` rejects real OS host paths (Unix, Windows, `file://`) in prose and `execution_constraints.notes` at Round 0 with a clean `[ERROR]` naming the offending field and no Python traceback.

## How to get to it (user POV)

- Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive generalization-invariants`.
- Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive all --profile runtime`.
- For full combinatorial property testing (including HTTP, tool-loop, retry isolation, Windows long paths, and Planner seam monotonicity), run:
  `python -B -m pytest --noconftest -W default -o addopts="" tests/factory/test_intent_compiler_invariants.py -v`.

## Driving it with verify_compiler

Preconditions:

- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive generalization-invariants`. It executes these actions in order:

- **Dynamic target sweep (`I6`).** Discovers every `spec_level: target` YAML under `system-ontology/` and runs `intent_compile.py doctor --target <id>` and `intent_compile.py ground --target <id> --text "..." --out-dir <tmp>`. Expect exit `0`, `READY`, `ground.yaml` written, and zero `KeyError` or traceback for every target.
- **Static anti-overfitting gate (`I6`).** Scans `system-ontology/compiler/scripts/{ground_core,assemble_core,check_core}.py` via AST string constants and line regex for `'c-mem'`, `'c-quality'`, `'c-context'`, `'muse'`, `'mimo'`, and `'stories260k'`. Expect zero matches.
- **Dirty provenance positive + authored-field negative (`I1` + `I2`).** Grounds an `intent.task-input/1` JSON containing CLI flags (`-m /fixture.gguf`, `-ngl 99`, `--ctx-size 16384`, `--port 8080`), filenames (`stories260K.gguf`, `moe_cache.cpp`, `bench.py`), a URL (`https://example.org/spec`), and YAML-hazardous notes (`key: value`, `ratio 1:4`, `wait_for_report false.`), verifies with clean authored fields in `decision.yaml` (expect exit `0`, `0 findings`, verbatim preservation), then injects `--ctx-size 16384` into `obligations[0].statement` and `moe_cache.cpp` into `scope.parts[0].why` and runs `check_core.py` (expect non-zero exit with `[FORBIDDEN]` on both paths).
- **Round-0 host-path fail-fast (`I1` + `I5`).** Runs `intent_compile.py ground` with synthetic Unix/Windows host paths (`/mnt/example/model.gguf`, `Z:\example\a.txt`) in `--text` and `file:///tmp/example/secret.md` in `execution_constraints.notes`. Expect non-zero exit, clean `[ERROR]` on stderr naming the offending field, and zero Python traceback.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-generalization-invariants/` holds `transcript.txt`, `summary.json`, `dirty-contract.yaml`, and `dirty-check.txt`.

## Gotchas

- Never hardcode target IDs in `feat_generalization_invariants`: always discover `*target*.yaml` dynamically so newly added targets are automatically covered.
- Keep `generalization-invariants` in `RUNTIME_FEATURES` so `verify_compiler.py drive all --profile runtime` enforces it on slimmed runtime branches as well as full checkouts.
- Do not weaken any assertion in `generalization-invariants` or `tests/factory/test_intent_compiler_invariants.py` to hide a real counterexample; fix the compiler/orchestrator or record the open seam item honestly.
