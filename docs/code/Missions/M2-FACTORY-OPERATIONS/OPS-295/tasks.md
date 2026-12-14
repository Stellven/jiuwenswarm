# Operator entrypoint work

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
