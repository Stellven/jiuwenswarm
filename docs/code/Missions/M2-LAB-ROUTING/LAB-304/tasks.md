# LAB-304 · Work and evidence

[Task](TASK.md) · [Spec](spec.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

The tested code and fixtures are in Git tree `6df521b1b0ff3d435d9d92beb1a8b6cb2aa4d4ca`
on M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593`. Only this evidence file
changed after the test run. All checks ran locally on Linux with Python 3.12.3.

| Acceptance | Observed in the focused suite |
| --- | --- |
| AC1 | Mixed Granite and MiMo inventories selected the requested manifest. Simulated x86 and Spark workers respected profile, team, affinity and reservation priority. |
| AC2 | Missing LFM2.5 weights blocked preparation. A generic digest, wrong alias, changed shard, altered manifest or conflicting sealed pin did not authorize the run. Corrected source retries could select a valid worker. |
| AC3 | Temporary HTTP mailboxes retained the first binding. Upload after intake and missing-only transfer passed. A changed profile blocked first publication until restored. |

## Reproduce

From the repository root in a Factory CI environment, run the focused tests
and the workflow's test selection with Bash.

```bash
export PYTHONPATH=.
python -m pytest -o addopts='' -o log_cli=false -q --tb=short -rs \
  tests/factory/test_lab_{model_routing,manager_readiness,manager_e2e_issues,source_models}.py
mapfile -t tests < <(grep -oE 'tests/factory/test_[a-z0-9_]+\.py' .github/workflows/factory-ci.yml)
python -m pytest -o addopts='' -o log_cli=false -q --tb=short -rs "${tests[@]}"
```

The focused tests passed 46/46 and the Factory CI selection passed 175/175.
The same code applied to isolated copies of #273 at `bae3c4cfa9` and #301 at
`90f516c223` with two lines of patch context. The focused suite plus
`test_lab_deploy_spark.py` passed 73/73 on #273. Adding
`test_bluezone_screening_regressions.py` on #301 passed 87/87.

## Limits

The wider `tests/factory/test_lab*.py` sweep includes three failures reproduced
individually on clean M2. The capsule trace rejected a run-scoped request ID,
the protocol fixture omitted the RSI diagnosis advisory, and the release test
could not find a send-intent artifact. The live RSI inference test skipped
because the server binary and model were unavailable. Fixtures used local
mailboxes and offline OCI exports. No GPU, model campaign, Cockpit view or
live worker deployment was verified.
