# Software Factory RSI

Software Factory RSI improves reusable capabilities across factory runs. The controller owns a private workspace with an SQLite journal, content-addressed records, budgets, and investigation memory. The factory can run independently. Observation, execution, and independent qualification are capabilities supplied by a host adapter.

## Run locally

Use Node.js 24 or later. The core and tests use Node built-ins. From the repository root, register a source directory and choose a separate writable workspace outside it.

```sh
node packages/software-factory-rsi/rsi/cli/index.js init --factory . --workspace ../rsi-workspace
node packages/software-factory-rsi/rsi/cli/index.js status --workspace ../rsi-workspace
```

Initial registration returns `budget_required` at level `A0`. To authorize inspection, fill in a copy of [the budget template](templates/budget.yaml) and use the commands below. Keep the workspace outside the source tree on subsequent runs.

```sh
node packages/software-factory-rsi/rsi/cli/index.js budget --workspace ../rsi-workspace --set ../budget.yaml
node packages/software-factory-rsi/rsi/cli/index.js refresh --workspace ../rsi-workspace
node packages/software-factory-rsi/rsi/cli/index.js run --workspace ../rsi-workspace
```

Each `run` invokes a bounded loop. Without a factory adapter, a budgeted run reports the missing `read_runs` capability. A host can supply capabilities programmatically through the [CLI entry point](rsi/cli/index.js) or use the [public module](rsi/index.js) directly.

The optional [M2 observation adapter](integrations/m2/README.md) looks up a Factory run by its UI ID and follows the sealed release, Lab Manager reports, trials and evidence. It can also join a Lab-owned read-only lookup.

The [continuous PC observer](../../deploy/factory/README.md#continuous-rsi-observer-on-the-factory-pc) discovers Studio runs and ingested Lab reports automatically. Its journal and status survive service restarts.

The [local planner admission service](operations/README.md#local-planner-admission) can propose a compiler change from an applied scheduler correction and activate it automatically for new Studio plans.

The [capsule request handoff](operations/README.md#capsule-change-requests) lets RSI propose a new CC, describe a repair, or submit an exact patch against a sealed parent for Factory qualification.

The [PC operations service and cockpit](operations/README.md) add read-only Studio discovery, policy-guided observer triage and restartable diagnosis. Operators start RSI, set a token allowance and review pending actions from the RSI cockpit.

To find prior evidence about a particular measurement, select its lab request and result pointer and run `npm run diagnose:measurement`. The [diagnosis lookup](integrations/diagnosis/README.md) returns the measured cell, its release and report citation, and ranked findings with their original workloads and units.

## Assess M2 development runs

Use `assess` on a host that can read the M2 scheduler root or Factory home, its PR04 observer journal, and the Git checkout registered with `init --factory`. Git must support `--no-lazy-fetch`. Set a human budget and publish the source map with `refresh` before assessing. Use separate controller and observer workspaces.

```sh
node packages/software-factory-rsi/rsi/cli/index.js assess \
  --workspace "$RSI_STATE" \
  --observer-workspace "$RSI_OBSERVER_STATE" \
  --home "$FACTORY_HOME" \
  --review "$REVIEW_JSON"
```

For relocated Factory data, pass its original absolute producer path with `--origin-home`. Pass `--python` to select the interpreter used by the read-only M2 trace adapter.

The review is an operator-approved JSON file with schema `software-factory-rsi/m2-opportunity-review/1`.

| Field | Contents |
| --- | --- |
| `development_run_ids` | Explicit development run IDs. Include the approved runs that supply observations, baselines and any independent reproduction. |
| `mapping` | Reviewed measurement and baseline pairs with pinned metric semantics, report cells and conditions. See the [metric mappings](integrations/m2/ttft.md). |
| `targets` | One entry per reviewed target. Supply its immutable `target_ref` matching the measurement pairs, `kind` (`cc`, `planner` or `verifier`), object `id`, exact repository-relative source `paths`, and full approved Git commit ID in `factory_revision`. Supply a fraction from 0 to 1 in `headroom_minimum` and parent checks as `mandatory_checks` entries with `test_id` and `check`. Optional `reproduction` uses the same pair format as `mapping` and selects a separate run under the same conditions with the same baseline. |
| `diagnosis_cost`, `session_cost` | Planned upper bounds for `spark_time_h`, `tokens`, `model_calls`, and `hidden_loop_queries`. Use explicit zeroes for resources the proposed work does not require. |

Assessment matches persistent observer receipts against digested Factory records before comparing finished development runs. The controller can verify bounded run-read readiness and advance from A0 to A1 with a published map, verified scoped run evidence and an active human budget that permits A1. Candidate assessments retain five results for recurrence, independent reproduction, measured headroom, mandatory parent behavior, and available budget. TTFT headroom is the difference between the reproduced median and the baseline median, divided by the reproduced median. A passing assessment returns a durable opportunity reference in `opportunities`. Missing evidence returns a gap in `unavailable` or a `NEEDS_REVIEW` candidate, and a failed opening condition can return `NO_ATTEMPT`. Verifier cases use confirmed RSI memory, a Verifier request or human escalation.

The `inspections` list summarizes source evidence for reviewed targets with verified observations and available budget, including Verifiers. Resolve an inspection's `ref` or an assessment's `inspection_ref` with the controller workspace's [`Store`](rsi/index.js) to read its cited lines and gaps. Each citation identifies a file, line, and SHA-256 at the operator-approved Git commit, even when the checkout has local changes. Establishing which code a run used requires verified lineage and a run decision record. Assessment ends after reading the existing evidence and recording findings in the controller workspace.

## Request a Lab reproduction

Use `rsi reproduce` on the Intel PC's producer host to reproduce an approved metric on one Spark. The controller journals the request and budget reservation before using the existing Lab Manager. After restart, it recovers the original request and verifies the Factory report against the PR04 observer receipt. See the [review format, commands and status](integrations/m2/reproduction.md).

Use [private development iterations](integrations/m2/iteration.md) to screen a change to the Factory's Spark build recipe after an independently reproduced opportunity opens. The producer edits and builds a private checkout under the PC's shared resource cap. The read-only observer continues separately.

## Policy and compatibility

The [scope policy](01-scope.md) defines CC, verifier, and Planner targets. A library workflow belongs to the Planner. Historical workflow target records keep their original digests and map to the Planner in investigation memory. The [starter profile](profiles/starter-profile.yaml) supplies proposed values. The [runtime profile](rsi/profiles/runtime-profile.json) adds execution limits. New CLI workspaces pin skill release 3. Existing workspaces retain their baseline and historical session references. See the [skill releases](rsi/skills/README.md#skill-releases).

The numbered policy documents and [decision register](DECISIONS.md) describe both implemented capabilities and prerequisites for future integrations. The [adapter specification](spec/ADAPTER.md) describes the boundary for those integrations.

## Verify

From this directory, run `npm test` and `npm run verify:policy`. Both run offline. The latter checks the ten policy sections and versioned skill files against the imported SHA-256 manifest.

Run `node --test integrations/m2/*.test.mjs` for the M2 adapter, assessment and reproduction lifecycle tests. Set `RSI_TEST_PYTHON` to select the Python interpreter. The [Lab reproduction verification](specs/rsi-m2-reproduction/tasks.md) includes the Linux HTTP and CLI tests and the hardware acceptance procedure.
