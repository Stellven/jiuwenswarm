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

To find prior evidence about a particular measurement, select its lab request and result pointer and run `npm run diagnose:measurement`. The [diagnosis lookup](integrations/diagnosis/README.md) returns the measured cell, its release and report citation, and ranked findings with their original workloads and units.

## Policy and compatibility

The [scope policy](01-scope.md) defines CC, verifier, and Planner targets. A library workflow belongs to the Planner. Historical workflow target records keep their original digests and map to the Planner in investigation memory. The [starter profile](profiles/starter-profile.yaml) supplies proposed values. The [runtime profile](rsi/profiles/runtime-profile.json) adds execution limits. New CLI workspaces pin the version 2 loop skills. Existing workspaces retain their baseline and historical session references.

The numbered policy documents and [decision register](DECISIONS.md) describe both implemented capabilities and prerequisites for future integrations. The [adapter specification](spec/ADAPTER.md) describes the boundary for those integrations.

## Verify

From this directory, run `npm test` and `npm run verify:policy`. Both run offline. The latter checks the ten policy sections and versioned skill files against the imported SHA-256 manifest.
