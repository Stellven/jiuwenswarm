# Verification

Local candidate based on M2 `54dcb286454b1c94e19505aaf30f41b32e3f1db3`. The production acceptance remains open.

With every profile enabled, `docker compose config --format json` for the base file matched unmodified M2. Adding `-f deploy/factory/compose.rsi.yaml` reproduced the full rendered configuration used in the observer tests below.

| Acceptance | Check and outcome |
| --- | --- |
| AC-1 | Built and started `rsi-observer` with Studio stopped in isolated Docker Desktop Compose projects. Verified fresh and existing Studio volumes, UID 10001, read-only scheduler subtree, inaccessible neighboring Studio data, writable journal, 0.5 CPU, 512 MiB, no GPU and no network. A restart and a container replacement retained state. Image runtime was Node 24.23.0 and Python 3.11.2. |
| AC-2 | The Linux writer integration started the observer on an empty scheduler root and created a run with no report. A Lab mailbox response first became visible after Factory ingestion. The report survived restart exactly once and a later dispatch for the same run produced another receipt. The test also discovered a second task with no report. |
| AC-3 | The writer test checked the run ID, request ID, report hash and timestamp. A corrupted artifact produced a persistent error. A different report still processed, a retry accepted the repaired artifact, and an invalid admission remained invalid. Source database and WAL bytes were preserved. |
| AC-4 | Pending access to the official PC and Spark. Local tests use fixture inputs. Installation evidence must include a scheduler-created run, actual Spark-targeted build, admission, inference report and the two post-restart checks described in the [operator procedure](../../../../deploy/factory/README.md#continuous-rsi-observer-on-the-factory-pc). |

From `packages/software-factory-rsi`:

```sh
node --test rsi/tests/*.test.js integrations/m2/adapter.test.mjs
node scripts/verify-policy.mjs
python3 -B integrations/m2/test_trace.py
```

The Node suites passed all 105 tests and the manifest verified all 31 policy and skill files. The five existing Linux trace tests and the new observer integration passed with Python 3.12, Node 24 and the Factory dependencies from `deploy/factory/requirements.txt`.

All 59 tests in `tests/factory/{test_lab_release,test_lab_manager,test_lab_http}.py` passed on Linux with the tracked prompt fixtures. In a separate check, `tests/factory/test_smoke_container.py` had five passes and two failures on both the PR candidate and the unmodified M2 base. One assertion expects Studio to have no environment settings and the other expects the Studio Dockerfile to set `FACTORY_SCHEDULER_CODEX_BIN`.

A separate isolated Compose run used the packaged observer and a writer container with the M2 Factory and Lab Manager fixture. The writer used a small fixture pack and reported synthetic samples. The observer polled the same named volume it uses in deployment.

| Local checkpoint | Retained reports | Run ID | Report SHA-256 |
| --- | ---: | --- | --- |
| Observer running before producer | 0 | — | — |
| First report ingested | 1 | `2f09b51dc1698c2026a37626` | `04633dafdd1bd85b3c74b7c27882b6bd69d6f1af6a5ad7b8a11957dd9eb9185e` |
| Restart and next poll | 1 | `2f09b51dc1698c2026a37626` | Same digest, receipt ID and processing timestamp |
| Later report in a second scheduler home | 2 | `ee9c4bacdd712c4fbfdefa85` | `1df15d5fc0339b361035be2a61505b9a67b3e33c17d4a7e8e9409f42343b0cdd` |
