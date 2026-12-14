# Operator entrypoint work

## Governed terminal and admission follow-up

AC-002 / V01 on the correction to `981de0a51099870c1fb10f8312457b6b51186674`.
The exact-base replay failed five regressions with the new fixture. Governed
custody exited 69, expired serial work finished as `reject`, parallel work
skipped integration and worktree removal, and both loops returned the startup
decision after it was superseded. The corrected CLI returns `delivered`,
`partial` and `reject` respectively with zero turns and runs the parallel
integration and cleanup in order. If the startup decision is superseded and
new model work is needed, the CLI exits 69 and records `paused` before dispatch.

Verification used Python 3.12.16 with a private home and Factory stores, no
model configuration, and an audit hook that rejected network operations. The
custody fixture seeds the receipt and stubs the graph and dispatch binding.
The parallel fixture instruments the integration and worktree removal calls.
The launch tests use real verifier records from scripted fixture replies and
cover held and stale bindings, explicit resume, pause-only resume, missing
grants and a held controller lock.

The terminal and dispatch selection reported 5 failed and 5 passed on the
exact base. The corrected run below reported 21 passed and 34 deselected.
The separate CLI and lifecycle selection passed 21 cases, including the
public worker launch with a task budget as required by the native schema.

```sh
python -m pytest --basetemp "$TMPDIR/final" \
  -o addopts= -o log_cli=false -p no:cacheprovider --asyncio-mode=auto \
  -q --tb=short tests/factory/test_scheduler_runtime_v2.py \
  -k 'governed or startup_recovers or serial_terminal'
```

## Governed signed-node recovery

AC-002 / V01 on the correction to `7e7800c96fa65a2a081bba7519d469a88404b9d9`.
The public `python -m jiuwenswarm.factory.operator_entrypoint launch bluezone-worker -- --home <fixture> run recover --grant process.exec`
regression failed on that base. It exited 69 with both signed nodes open.
The corrected launch closes both exact signed candidates and records a paused
outcome with zero turns before reporting missing roles for the unfinished lane
with exit 69. The same fixture covers explicit resume, operator pause,
pause-only resume, a missing grant, held and reopened work, and terminal
decisions. Its child processes use a private home without role configuration
and deny provider connections and worker subprocesses.

Offline verification used Python 3.12.16 and `python -m pytest`. The 18
focused cases covered the public launch, native recovery, stale or superseded
verdicts, rollback, dispatch and verifier pins, and command guards. The
operator and ask modules passed 39 cases. The broader scheduler fixture
`test_controller_turns_repair_and_rerun[repair-in-place-serial]` failed with
`KeyError: 'deliver'` on both the exact base and the correction. Live smoke
and release acceptance are outside this verification.

## Review remediation

- [x] T004 Reproduce the review findings on the implementing checkout and add failing regressions (B01, B02).
- [x] T005 Implement the worker gate, protected listener startup, probe transport, provenance and capability receipts (B01, B02).
- [x] T006 Update the launch SOP and check the installed wheel and Compose build metadata (B03).
- [ ] T007 Verify the built Studio service and live host paths on the committed release (B03).

| Review finding | Acceptance and check | Current evidence |
| --- | --- | --- |
| 1. Writable Cockpit auth | AC-002, V01 | PASS offline. Baseline file-only config allowed an anonymous read and reached write validation. The changed app refuses missing-token startup, returns 401 on anonymous reads and writes, and accepts file-backed Basic auth. The runbook covers both private HTTPS and SSH loopback forwarding for the installed HTTP unit. |
| 2. Worker preflight and Intent | AC-001, AC-002, V01 | PASS offline. The native Bluezone subprocess refuses run and resume when the reviewer model is missing. Native status and missing-task exit 2 pass. The wave fixture stops before lab input and GPU discovery. Intent receipts distinguish API from subscription fallback. |
| 3. Source provenance | AC-001, V02 | PASS offline for the Git override regression, worker source and Studio/Cockpit response provenance. The pinned model and service response fixtures report a matched revision or fail explicitly. The deployed external bridge and legacy listener may lack revision headers. |
| 4. Sibling secret redaction | AC-002, AC-003, V01 | PASS. A model identifier containing a sibling's file-backed key is refused and the key is absent from stdout. |
| 5. Destination and transport isolation | AC-003, V02 | PASS offline. A credentialed loopback fixture makes one direct request, refuses a redirect and rejects ambiguous destinations. The client caps response size. |
| 6. Studio image and build SHA | AC-003, AC-004, V03 | PARTIAL. Compose renders the supplied full SHA. The installed wheel uses its Python transport with no curl on PATH. Docker daemon access is blocked. Built-image smoke is pending. |
| 7. Model and tool evidence | AC-003, V02 | PASS offline. Wrong and missing identity cannot qualify. Configured aliases are explicit. A wire proposal stays distinct from the correlated echo executed by a real local DeepAgent on the verified fixture proposal. Live scoped tools remain unverified. |
| 8. Time and credential budgets | AC-003, V02 | PASS offline. The Python child has a 310-second model wall deadline. The requested token limit is reported with enforcement unverified. FIFO input fails within the bounded subprocess fixture. |
| 9. Reviewer command and personal Codex | AC-001, AC-003, V02 | PASS offline. A current-directory-relative executable is refused. Codex CLI 0.175.0 in an isolated API-key-only profile reports `api_key` and exits 69 for subscription qualification. Personal subscription access is pending. |

The tested working tree was based on `3814019f75b5458eba6d28eaab221bfee0666150`
with parent `869019e1ac0186f97dd1915da4a25348aff3a76d`. The SHA-256 of the
binary Git diff for `jiuwenswarm/`, `deploy/factory/` and `tests/factory/`
with the four new implementation files appended as binary diffs in path order
was `344fc5dcb2bd4c8bfc84b288d36b753581ce11c3f3f688e01f6f9bfa1337aaf7`.
Python 3.12.16 ran the focused suite with isolated data and test directories:

```sh
python -m pytest --basetemp "$OPS_TEST_DIR/final" -o addopts= -o log_cli=false \
  --asyncio-mode=auto -q -rs --tb=short \
  tests/factory/test_operator_entrypoint.py tests/factory/test_factory_agent_runtime.py \
  tests/factory/test_factory_deep_agent_runtime.py tests/factory/test_openjiuwen_deep_agent_architecture_guard.py \
  tests/factory/test_node_check.py tests/factory/test_cockpit_tailnet_server.py \
  tests/factory/test_production_studio.py \
  -k 'not outgoing_model_request and not jiuwen_scheduler_and_actor_send and not built_spa and not lab_bridge_ingests_runs and not managed_plans_and_handoffs_follow_admission and not spa_html and not cockpit_tailnet_server_serves_spa and not wave_hillclimb_cc and not writable_cockpit_dispatches'
```

Result was 97 passed, one skipped for unavailable Java/TLC and 12 deselected
socket, browser or environment-dependent cases. Baseline focused regressions
failed before fixes. The file-only Cockpit reproduction on `3814019f7`
returned 200 for an anonymous read and 400 for a malformed anonymous write.
The changed fixture returned 401 for both and 200 with the file-backed token.
An earlier broader attempt was interrupted after hanging in an existing
Cockpit web test under the sandbox.

The wheel was built with `python -m build --wheel --no-isolation` from a
temporary copy and installed with `uv pip install --offline --no-deps --target`.
The wheel SHA-256 was
`ade6aa82009a70c3ebf5000f27de49b97bc6b133edbe87f814279c3ef00129c3`.
The installed entrypoint returned `factory.operator-receipt/1`. An isolated
nonexistent Unix socket returned `route_unreachable` with curl absent from
PATH. `docker compose -f deploy/factory/compose.yaml --profile studio config --format json`
retained the supplied `STUDIO_BUILD_REVISION`. The Compose image query hit
permission denied on `/var/run/docker.sock`. Host service configuration,
Tailnet connectivity, subscription access, live model and CC execution,
the built Studio image and GPU acceptance remain outside these results.

## Independent rereview findings 2 and 3

| Finding | Acceptance and check | Evidence |
| --- | --- | --- |
| 2. TLS verification and explicit trust | AC-003, V02 | PASS for socket-free OpenSSL handshakes with a private CA, hostname mismatch and unrelated CA, plus invalid CA file and default transport settings. The four real loopback TLS cases are blocked by sandbox socket permissions. |
| 3. Studio reachability and provenance | AC-001, AC-003, V02 | PASS with the actual history and current scheduler ASGI routes. The history route returns HTTP 200 and exit 0 for unpinned reachability, with no scheduler configuration claim. A missing or mismatched revision fails an explicit pin. The current route reports its scheduler flag and matches the exact fixture revision. |

The patch is based on `7e7800c96fa65a2a081bba7519d469a88404b9d9`. Python
3.12.16 in the Bluezone repository virtualenv ran the following from the
private checkout with an empty environment, then isolated `HOME`, `TMPDIR`
and `JIUWENSWARM_DATA_DIR` under the run directory. Exit 0, 38 passed,
4 socket skips and 4 unrelated worker or tool-execution cases deselected.

```sh
python -m pytest --basetemp "$TMPDIR/receipts-final" -o addopts= -o log_cli=false \
  -p no:cacheprovider --asyncio-mode=auto -q -rs --tb=short \
  tests/factory/test_operator_receipt_http.py tests/factory/test_operator_receipt_studio.py \
  tests/factory/test_operator_entrypoint.py \
  -k 'not worker_launch and not builtin_wave and not verified_proposal_executes'
```

The `test_cockpit_receipt_over_real_tls` fixture generates its own trust
material and binds only to loopback. It checks the anonymous request and
subsequent authenticated request on trusted TLS, and checks that the server
receives no HTTP request on failed TLS. It can run on the authorized host
without service credentials or live routes.

## Original implementation evidence

The entries below retain the earlier run results. The r2 matrix above
provides current evidence for the changed behavior.

- [x] T001 Implement role configuration and worker launch reuse (B01).
- [x] T002 Implement the entrypoint and verify red/green behavior (B02).
- [x] T003 Reconcile the runbook and attempt bounded own-identity access checks (B03).

| Acceptance | Block | Check | Evidence |
| --- | --- | --- | --- |
| AC-001, AC-002 | B01 | V01 | PASS, role routing, Cockpit model projection and credential stripping, Jiuwen review separation, native CLI argument and exit behavior |
| AC-002, AC-003 | B02 | V02 | PASS, 64 focused tests on the M2 candidate. The five socket-backed integration cases were separately attempted and blocked by sandbox socket creation. |
| AC-004 | B03 | V03 | PASS, active Factory deployment, controller and reviewer guidance points to the [operator runbook](../../../../../deploy/factory/operator-runbook.md). |
| AC-001, AC-003 | B03 | V03 | PARTIAL, real developer CLI status and blocked service/model smoke receipts below. Deployment role acceptance is open. |

## Candidate and commands

The provisioned branch started at `3f4c70d38`. The final verification ran
in the isolated checkout based directly on `origin/M2` at
`869019e1ac0186f97dd1915da4a25348aff3a76d` with the #295 changes applied
and Python 3.12.16. The new entrypoint tests initially failed to import the
missing implementation. Thirteen focused operator cases passed in the final
suite. They use fixtures for provider responses and tool calls.

```sh
python -m pytest --basetemp "$OPS_TEST_DIR/cases" -o addopts= --asyncio-mode=auto -q --tb=short \
  tests/factory/test_operator_entrypoint.py \
  tests/factory/test_factory_agent_runtime.py \
  tests/factory/test_factory_deep_agent_runtime.py \
  tests/factory/test_openjiuwen_deep_agent_architecture_guard.py \
  tests/factory/test_node_check.py \
  tests/factory/test_production_studio.py::test_production_start_requires_service_and_exclusive_process_lock \
  tests/factory/test_production_studio.py::test_production_refuses_misconfigured_missing_or_corrupt_registry \
  tests/factory/test_cockpit_tailnet_server.py::test_builtin_worker_reports_missing_model_endpoint \
  -k 'not outgoing_model_request and not jiuwen_scheduler_and_actor_send'
```

Use a writable `JIUWENSWARM_DATA_DIR` for the test process. The five
deselected cases hit `PermissionError: [Errno 1]` in their loopback HTTP
fixture when run separately. The unchanged M2 baseline also reproduced
the broader Studio/preset test failures, one from the installed production
Studio policy and two from unavailable Java/TLC. These are excluded from
the passing result.

## Bluezone access

On `tpcbluezone2` under OS identity `tcpuser01`, run
`python -m jiuwenswarm.factory.operator_entrypoint` with the arguments
below. The [local JSONL receipts](evidence/bluezone-access.jsonl) retain UTC
times, exact receipt IDs and sanitized results. The checkout revision in
these receipts is the M2 parent with working changes applied.

| Arguments | Expected observation | Observed |
| --- | --- | --- |
| `smoke studio access` | Managed socket and scheduler environment reply | `6d029c6786a941cbbbbe1b43d5f64bfb`, exit 69. Socket is present, but the managed sandbox blocked the connection. |
| `smoke cockpit access --url http://100.95.174.50:19210` | Tailnet Cockpit health response | `07b9fd64bafc4caba1f1fd5a7084337a`, exit 69. Managed socket restrictions blocked reachability. The escalation request did not open access. |
| `smoke bluezone-worker actor --require-auth` | Configured worker model API and native tool-call response | `1f03e6497294462287edd2aac985aecc`, exit 69. The operator shell lacked the endpoint, model identifier and key, so no model request ran. |
| `smoke developer codex` | Current account's local login status | `7c321e819d0743e79f14681ea7141f48`, exit 0. The existing Codex CLI reported an authenticated local session. |

The developer result covers the current OS account's CLI login status.
Outstanding live evidence includes Studio and Cockpit role checks from
their service environments, the Bluezone worker model and tool smoke,
individual developer acceptance and GPU acceptance. No service settings,
credentials or GPU jobs were changed.
