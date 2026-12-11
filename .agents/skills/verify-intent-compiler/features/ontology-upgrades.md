# Ontology upgrades

In a full standalone System Ontology checkout (`--profile full`), the upgraded System Ontology (`system-ontology/`) generates and cross-checks its reference documentation (`tools/so_docs.py`), validates all YAML descriptions (`tools/so_check.py`), reports the 5 `[risk]` target defects alongside the 7 blocking target decisions against `validation/open-findings.yaml`, declares direction (`better`) on every quantity plus `measured_by_quantity: peak_memory` on `memory_budget`, exposes structured measurement flags on `tools/spark_kit/measure.py`, and verifies its own checker against 38 planted faults (`tools/so_selftest.py`).

> **Scope note (`--profile full` only):** In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `system-ontology/tools/so_check.py` and `system-ontology/ontology/quantities.yaml` are present, while the standalone-only scripts and fixtures (`tools/so_docs.py`, `tools/so_selftest.py`, `tools/spark_kit/measure.py`, and `validation/open-findings.yaml`) are absent. Under `verify_compiler.py drive all` (`--profile auto`), `ontology-upgrades` is automatically `SKIPPED` on runtime checkouts; use `--profile runtime` on `jiuwenswarm` or `--profile full` on a full standalone System Ontology checkout.

## Sub-features

- `ontology-docs` regenerates and cross-checks schema reference, dictionary, examples, and unified dictionary (`all checks pass`).
- `ontology-validate` validates every description YAML file under `system-ontology/`.
- `ontology-target-risks` checks `spec/muse-spark-open-on-dgx-spark/target` and reports `blocking 7, non-blocking 8` including all 5 `[risk]` target defects as open.
- `ontology-quantities-measure` checks `better` polarity on all 6 quantities, `measured_by_quantity: peak_memory` on `memory_budget`, and the comparability flags on `tools/spark_kit/measure.py --help`.
- `ontology-selftest` runs `tools/so_selftest.py` planting 38 faults in temporary copies (`0 did not behave as written`).

## How to get to it (user POV)

- From `system-ontology/`: run `python -B tools/so_docs.py`.
- From `system-ontology/`: run `python -B tools/so_check.py validate`.
- From `system-ontology/`: run `python -B tools/so_check.py check spec/muse-spark-open-on-dgx-spark/target`.
- Inspect `system-ontology/ontology/quantities.yaml` and run `python -B tools/spark_kit/measure.py --help`.
- From `system-ontology/`: run `python -B tools/so_selftest.py`.

## Driving it with verify_compiler

Preconditions:

- Full standalone System Ontology checkout containing the offline files (`tools/so_docs.py`, `tools/so_selftest.py`, `tools/spark_kit/measure.py`, `validation/open-findings.yaml`, and `validation/held-out/llama-cpp.yaml`). Absent in the integrated `jiuwenswarm` runtime checkout (`origin/M2`).
- `python -B .agents/skills/verify-intent-compiler/verify_compiler.py doctor` exits `0` and ends with `WORTH DRIVING`.

Run `python -B .agents/skills/verify-intent-compiler/verify_compiler.py drive ontology-upgrades` (or `drive all --profile full`). It executes these actions in order (with `cwd=system-ontology`):

- **Docs check.** Runs `python -B tools/so_docs.py`. Expect exit `0` and stdout containing `all checks pass`.
- **Validate all descriptions.** Runs `python -B tools/so_check.py validate`. Expect exit `0` and every non-empty output line starting with `pass`.
- **Target check and 5 `[risk]` defects.** Runs `python -B tools/so_check.py check spec/muse-spark-open-on-dgx-spark/target`. Expect exit `1`, final `Conclusion:` line matching `validation/open-findings.yaml` (`Conclusion: cannot be finalised (blocking 7, non-blocking 8)`), and all 5 `[risk]` findings present in stdout. The open target state is recorded under `open_items` in `summary.json`, not hidden as a pass.
- **Quantity polarity and measure CLI flags.** Reads `ontology/quantities.yaml` and asserts `better` (`lower`/`higher`) on all 6 quantities (`memory_budget`, `peak_memory`, `ttft`, `decode_rate`, `quality_score`, `context_length`) and `measured_by_quantity: peak_memory` on `memory_budget`. Runs `python -B tools/spark_kit/measure.py --help` and expects exit `0` with `--model-id`, `--arm-id`, and `--resolved-settings` present.
- **38-fault self-test.** Runs `python -B tools/so_selftest.py`. Expect exit `0` and summary matching `38 faults planted, ...; 0 did not behave as written`.
- **Proof.** `.claude/verify-evidence/verify-intent-compiler/<timestamp>-ontology-upgrades/` holds `transcript.txt` and `summary.json` (including `open_items` for `target-muse`).

## Gotchas

- In the integrated `jiuwenswarm` runtime checkout (`origin/M2`), `tools/so_docs.py`, `tools/so_selftest.py`, `tools/spark_kit/measure.py`, and `validation/open-findings.yaml` are intentionally absent; `drive all` (`--profile auto`) skips this feature, `--profile runtime` excludes it, and invoking `drive ontology-upgrades` directly fails on the missing offline files.
- `so_check.py check spec/muse-spark-open-on-dgx-spark/target` exits `1` because 7 blocking target decisions remain open; that exit `1` is the expected observed state until the project settles those items and updates `validation/open-findings.yaml`.
- `so_docs.py` rewrites derived Markdown/YAML documentation in `system-ontology/` in place; if the tree is clean and in sync, git diff stays empty, so never run two drives concurrently.
- `so_selftest.py` takes ~15-30 seconds because it plants 38 faults in temporary copies; let it run to completion rather than cutting it short.
- Report the `target-muse` blocking/non-blocking issues as **open** (owned by the project and bench owner), never as a clean pass.
