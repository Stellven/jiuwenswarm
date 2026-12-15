# UX-328 verification

[TASK](TASK.md) · [Plan](plan.md) · Revision 1 · 2026-12-15

The first five API regressions reproduced the unwanted campaign admission
on M2 `3f4c70d38748e468ed0edfd356a4acf59c4f8593`. The checked code and test
diff against that base (`git diff --binary --full-index -- jiuwenswarm tests`)
had SHA-256 `00d6d7cb6394abd6627c4f65f2ff327aabbc6cd98df605f3d2c015d11c133c31`.

| Task | Acceptance | Block and check | Observed result |
| --- | --- | --- | --- |
| T001 | AC-001 | B01/V01 | The API refused missing Java, Java 8, a missing jar, unsuccessful TLC, a missing verdict and timeout before campaign registration. A scratch error returned a fixed remedy. |
| T002 | AC-001, AC-003 | B02/V02 | The subprocess stopped before Intent when the runtime failed after admission. Qualified offline waves reached Planner admission for stock and two parent scenarios. The custom and mock executors ran without a proof runtime. |
| T003 | AC-002 | B03/V03 | The production frontend built. Chromium displayed both remedies on the offline launcher at 1440×900 and 1280×800. The four Cockpit and Bluezone files passed 44 tests with three live checks skipped. |
| T004 | AC-003 | B04/V04 | All 12 TLC and graph tests passed with real tools. The unchanged M2 Factory CI command passed 175 tests locally in a separate environment. |

## Local reproduction

Linux aarch64, Python 3.12.3, Node 22.24.0, Playwright 1.66.0 and Chromium 160.
The web tests used FastAPI 0.163.2, Starlette 0.52.1 and OpenJiuwen 0.1.19.
Run the Cockpit tests without live credentials or a running campaign.

```bash
(cd jiuwenswarm/channels/web/frontend && npm ci && npm run build)
PYTHONPATH=. COCKPIT_TEST_BUILT_SPA=1 python -m pytest -o addopts='' -o log_cli=false -q --tb=short -rs \
  tests/factory/test_cockpit_tailnet_server.py tests/factory/test_cockpit_ux_e2e.py \
  tests/factory/test_factory_cockpit_http.py tests/factory/test_bluezone_user_case_e2e.py
```

For real proofs set `FACTORY_JAVA` to the Java 17 executable and
`FACTORY_TLA2TOOLS` to the absolute path of the Factory image's pinned
tla2tools 1.7.4 jar. OpenJDK 17.0.11 passed. A separate local check
rejected the system Java 8 and a corrupt jar with the corresponding codes.

```bash
PYTHONPATH=. python -c 'import os; from jiuwenswarm.factory import tla_check; tla_check.preflight(os.environ)'
PYTHONPATH=. python -m pytest -o addopts='' -o log_cli=false -q --tb=short \
  tests/factory/test_tla_check.py tests/factory/test_tla_graph.py
```

The targeted checks above are separate from the M2 workflow. Hosted CI
and the live Bluezone browser, Lab and RSI checks were outside this run.
