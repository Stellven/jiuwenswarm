# M2 Factory operator runbook

Use the Python environment and release that will run the role. From a checkout,
use `python -m jiuwenswarm.factory.operator_entrypoint`. An installed wheel
also provides `jiuwenswarm-factory-operator`. Both expose
`factory.operator-receipt/1` via `--version`.

## Choose the operating environment

| Environment | Active executable route | Context for checking it |
| --- | --- | --- |
| Production Studio | `factory-production-studio.service` starts the managed ASGI app on its private Unix socket. [Studio setup](production-studio.md) explains service policy, Planner handoff and campaign submission. The [Compose Studio](README.md#studio-the-jiuwenswarm-app-in-a-container-port-5175) starts `jiuwenswarm-start` on local web port 5175. | Use the service account and the release Python with the service's model configuration. For Compose, execute the command inside the existing Studio service in its Compose project. |
| Tailnet Cockpit | `deploy/factory/cockpit_tailnet_server.py` serves the existing listener. Read-only is the default. The writable service uses `--allow-writes`, Cockpit operator auth and the builtin `gui_wave_executor` for Bluezone waves. | Check HTTP access from the operator's own Tailnet identity. Check the wave worker's model settings in the Cockpit launch environment. The worker derives its own environment and drops the operator credential. |
| Bluezone workers | The Factory controller supervises `jiuwenswarm.factory.scheduler_agent` and `jiuwenswarm.factory.node_worker` with per-task/per-node tool bindings. The managed Cockpit starts its wave executor through Cockpit. Containerized missions use the [mission supervisor](../../docs/architecture/factory/CONTROLLER.md#mission-supervisor). | Use the worker release Python and the original task home. Start or resume through the controller so it can supply task state, binding and grants. Refer to [the Lab Agent SOP](../lab_agent/README.md) for GPU admission and benchmark execution. |
| Developer | The operator command delegates Factory work to `jiuwenswarm.factory.cli`. Native `codex` uses the developer's own sign-in. `Start-Codex.cmd` and `python -m jiuwenswarm.codex_start` launch the subscription chat preview. Factory `login` and `auth-status` manage its separate subscription data directory. | Use the local project's Python and your own credentials. Check Factory model endpoints independently of the personal CLI or Studio chat sign-in. |

Plan, controller and wave lifecycle commands use their existing entrypoints
and authorization. A Cockpit service uses `COCKPIT_HOST` and `COCKPIT_PORT`
for its bind address, `--dist` for its built frontend and `--studio-socket`
for optional read forwarding. For writable operation, configure
`COCKPIT_OPERATOR_TOKEN` in the service environment and expose its listener
through HTTPS. For a worker or developer CLI operation, use the original
Factory arguments after `launch`:

```sh
jiuwenswarm-factory-operator launch bluezone-worker -- --home "$FACTORY_HOME" status "$TASK_ID" --json
jiuwenswarm-factory-operator launch bluezone-worker -- --home "$FACTORY_HOME" run "$TASK_ID" --grant workspace.read
```

Use `run` or `resume` only for a task authorized to start work, and supply
its approved grants. `launch` is the existing Factory CLI, including its
CLI output and exit statuses. The controller issues scheduler turn tokens and
builds scoped MCP profiles after admission.

## Check effective configuration

| Model role | Endpoint | Model selection | Model-facing tools |
| --- | --- | --- | --- |
| `scheduler`, `actor` | `FACTORY_AGENT_OPENAI_BASE_URL` | `FACTORY_SCHEDULER_MODEL`, `FACTORY_ACTOR_MODEL` | Scheduler capsule or dispatch-bound CCs |
| `planner` | Same agent endpoint | `FACTORY_PLANNER_MODEL` | Text only |
| `cc-factory` | Same agent endpoint | `FACTORY_CC_FACTORY_MODEL` when set, otherwise the actor model | Text only |
| `checker`, `node-verifier` | `FACTORY_REVIEW_OPENAI_BASE_URL` | `FACTORY_REVIEW_MODEL` | The host runs checker tools. Separate Jiuwen sessions judge the evidence. |

Run the command once per role you operate:

```sh
jiuwenswarm-factory-operator check studio scheduler
jiuwenswarm-factory-operator check studio node-verifier --require-auth
jiuwenswarm-factory-operator check cockpit actor
jiuwenswarm-factory-operator check cockpit checker --require-auth
jiuwenswarm-factory-operator check bluezone-worker actor
jiuwenswarm-factory-operator check developer cc-factory
```

The built-in Cockpit worker pins the actor model to its wave profile and
defaults the scheduler and planner models to that profile if unset. The
check applies the same child environment as the wave launcher. Custom or
disabled executors need their own qualification before reporting worker
capability. Studio and Cockpit retain their own review settings.

Use HTTPS for remote model APIs or HTTP for loopback model bridges. Set
`FACTORY_AGENT_API_KEY_FILE` and `FACTORY_REVIEW_API_KEY_FILE` for providers
that require keys. These files take precedence over their corresponding
environment values. Put the files outside task workspaces and mount them
read-only in containers. Use `--require-auth` where the endpoint needs a key.
If the deployment uses `FACTORY_REVIEW_CMD`, the check reports that adapter
and validates its executable. A command reviewer has no supported model-wire
smoke. The [node review contract](../../docs/architecture/factory/NODE-CHECKS.md)
governs independent evidence and checker tools.

A successful `check` confirms local configuration. Receipts show the
resolved model, the configured tool contract, an endpoint fingerprint and
the checkout HEAD or image build revision when available. A checkout HEAD
identifies the base even if local edits are present. An HTTP check from
another release cannot establish the server's revision. For a Studio image,
set the build's `REVISION` argument to its full source SHA.

## Run a bounded smoke when requested

```sh
jiuwenswarm-factory-operator smoke studio access
jiuwenswarm-factory-operator smoke cockpit access --url "$FACTORY_COCKPIT_URL"
jiuwenswarm-factory-operator smoke developer codex
jiuwenswarm-factory-operator smoke bluezone-worker actor --require-auth
```

- Studio reads the existing managed socket configuration and calls the
  scheduler environment route. Use `--url http://127.0.0.1:5175` for the
  local Compose gateway. A successful service read reports reachability
  and the scheduler readiness flag from that deployment.
- Cockpit reads `/healthz` from the existing listener. Set
  `FACTORY_COCKPIT_URL` or pass `--url`. For a writable service, use HTTPS,
  set your authorized `COCKPIT_OPERATOR_TOKEN_FILE` or
  `COCKPIT_OPERATOR_TOKEN`, and pass `--require-auth`. The check first
  verifies that the slots route refuses an anonymous request, then tries the
  authenticated read. Tailnet reachability and Cockpit auth are separate.
- The developer Codex smoke runs `codex login status` locally and records
  its exit result. It makes no model request.
- A model smoke sends one fixed challenge to the resolved OpenAI-compatible
  completions endpoint. It requests at most 64 output tokens, with an
  eight-second request deadline and no retries. Choose an approved
  non-GPU endpoint for a no-GPU verification. Scheduler and actor probes
  require an actual native `tool_calls` response for the challenge.
  Plain-text descriptions of a tool call fail that check. The probe records
  wire capability only. Executing scoped tools, validating independent
  reviews and qualifying GPU workloads require their respective runs.

Keep the JSON receipt if evidence is needed. The command reports unavailable
routes with exit 69 and omits credentials, raw replies and filesystem paths
from diagnostics. A provider's 401 or 403 identifies its auth/access boundary.
A missing model name or a rejected model request is visible separately. Keep
personal developer access, deployment role evidence and GPU acceptance
attributed to the identity and release that actually ran each check.
