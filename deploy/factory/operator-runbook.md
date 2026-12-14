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
for optional read forwarding. A writable Cockpit requires
`COCKPIT_OPERATOR_TOKEN_FILE` or `COCKPIT_OPERATOR_TOKEN` at startup. The
file takes precedence. For a worker or developer CLI operation, use the original
Factory arguments after `launch`:

```sh
jiuwenswarm-factory-operator launch bluezone-worker -- --home "$FACTORY_HOME" status "$TASK_ID" --json
jiuwenswarm-factory-operator check bluezone-worker scheduler &&
  jiuwenswarm-factory-operator check bluezone-worker actor &&
  jiuwenswarm-factory-operator check bluezone-worker checker &&
  jiuwenswarm-factory-operator check bluezone-worker node-verifier &&
  jiuwenswarm-factory-operator launch bluezone-worker -- --home "$FACTORY_HOME" run "$TASK_ID" --grant workspace.read
```

Use `run` or `resume` only for a task authorized to start work, and supply
its approved grants. The Bluezone controller handles terminal runs and
recovers current signed work under its lock before checking roles for new work.
If role configuration blocks dispatch, the controller records a paused outcome
and the launch exits 69. Native help, status and pause-only resume retain
their CLI behavior. The built-in Cockpit worker checks the same roles plus
Planner and Intent before GPU discovery. The controller issues scheduler
turn tokens and builds scoped MCP profiles after admission.

## Check effective configuration

| Model role | Endpoint | Model selection | Model-facing tools |
| --- | --- | --- | --- |
| `scheduler`, `actor` | `FACTORY_AGENT_OPENAI_BASE_URL` | `FACTORY_SCHEDULER_MODEL`, `FACTORY_ACTOR_MODEL` | Scheduler capsule or dispatch-bound CCs |
| `planner` | Same agent endpoint | `FACTORY_PLANNER_MODEL` | Text only |
| `intent` | Planner API when configured, otherwise the governed Codex subscription | Planner model on the API route. The subscription runtime selects its own model. | Text only |
| `cc-factory` | Same agent endpoint | `FACTORY_CC_FACTORY_MODEL` when set, otherwise the actor model | Text only |
| `checker`, `node-verifier` | `FACTORY_REVIEW_OPENAI_BASE_URL` | `FACTORY_REVIEW_MODEL` | The host runs checker tools. Separate Jiuwen sessions judge the evidence. |

Run the command once per role you operate:

```sh
jiuwenswarm-factory-operator check studio scheduler
jiuwenswarm-factory-operator check studio node-verifier --require-auth
jiuwenswarm-factory-operator check studio intent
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
and validates an absolute executable or a command name found on an absolute
PATH entry. The reviewer runs in an isolated working directory. Credential
files must be readable regular files of at most 8192 bytes. A command reviewer
has no model-wire smoke. When Intent selects the subscription fallback, use
the native Factory `auth-status` in the relevant service environment to inspect
that separate account. The [node review contract](../../docs/architecture/factory/NODE-CHECKS.md)
governs independent evidence and checker tools.

A successful `check` confirms local configuration. Receipts show the
resolved model, the configured tool contract, an endpoint fingerprint and
the checkout HEAD with tree status or the image build revision. The built-in
wave retains its own source revision and effective role checks in
`worker-preflight.json` and its revision in `wave-result.json`. Service and
bridge revisions come from their response headers. A legacy Studio history
listener or external bridge without those headers can provide reachability
or a model reply, with identity marked unavailable. Use `--expect-revision`
when the check must match a known full release SHA. Studio and Cockpit
also identify themselves in the response. A checkout reporting local
changes cannot satisfy an expected release pin.

For Compose Studio, set the full build SHA from the source tree before
building and run the smoke inside the resulting service once it is available:

```sh
STUDIO_BUILD_REVISION="$(git rev-parse --verify HEAD)" &&
  export STUDIO_BUILD_REVISION &&
  docker compose -f deploy/factory/compose.yaml --profile studio build studio
docker compose -f deploy/factory/compose.yaml --profile studio exec studio \
  jiuwenswarm-factory-operator smoke studio access --url http://127.0.0.1:5175 \
  --expect-revision "$STUDIO_BUILD_REVISION"
```

The smoke uses the image's Python HTTP client. An exec against an older
running image fails the revision check.

## Run a bounded smoke when requested

```sh
jiuwenswarm-factory-operator smoke studio access
jiuwenswarm-factory-operator smoke cockpit access --url "$FACTORY_COCKPIT_URL"
jiuwenswarm-factory-operator smoke developer codex
jiuwenswarm-factory-operator smoke bluezone-worker actor --require-auth --require-tool-execution
```

- Studio reads the existing managed socket configuration and calls the
  scheduler environment route. Use `--url http://127.0.0.1:5175` for the
  local Compose gateway. The receipt reports `scheduler_configured` when
  the responder claims `studio.scheduler` and supplies the live readiness
  and custom runner flags. An HTTP 200 reply without service identity,
  including the retired Studio history endpoint, yields
  `verification: reachability` and exit 0 for the unpinned probe. Release
  qualification requires `--expect-revision` with the exact release SHA.
- Cockpit reads `/healthz` from the listener. For protected access, set
  `FACTORY_COCKPIT_URL` to the HTTPS Tailnet DNS name served by the
  site's TLS reverse proxy, or use the loopback SSH forward below for
  the existing Bluezone HTTP listener. The HTTPS frontend terminates TLS
  on the Tailnet and forwards to the Cockpit backend on the same host.
  A deployment with a dedicated Cockpit host can bind Cockpit to
  `127.0.0.1:5175` and publish it privately with
  `tailscale serve --bg http://127.0.0.1:5175` if Tailnet HTTPS is enabled
  and the port is available. Use the HTTPS URL printed by Serve. With an
  authorized Cockpit token and `--require-auth`, the probe checks for a
  401 on anonymous slots access before sending Basic authentication.
  For HTTPS endpoints issued by a private CA, set `SSL_CERT_FILE` to a
  readable PEM CA bundle in the probe environment. HTTPS verifies the
  certificate and URL hostname using that bundle when supplied and the
  default HTTP client trust bundle otherwise. The receipt distinguishes
  a certificate verification failure from a connectivity failure.
- The developer Codex smoke reads the binary version and local sign-in mode.
  Only a reported ChatGPT sign-in qualifies for local subscription evidence.
  The check makes no model request.
- A model smoke sends one challenge to the resolved OpenAI-compatible
  endpoint. The client allows up to 310 seconds, including the legacy Codex
  bridge's queue and execution deadline. It requests 64 output tokens.
  Token-limit enforcement is unverified on the legacy bridge. HTTP probes
  use no redirects, retries or ambient proxies. The reply must report the
  configured model or match an explicit `--response-model-alias`.
- Scheduler and actor smoke receipts report a matching wire function proposal.
  The legacy Codex bridge can translate a text proposal into wire `tool_calls`.
  With `--require-tool-execution`, the Factory replays that exact verified
  proposal through a local DeepAgent with a harmless echo tool and checks the
  correlated result. A separate execution receipt carries the call and result
  digests. Production scoped CCs, independent reviews and GPU workloads
  require their own execution evidence.

For the installed Bluezone HTTP unit, start this SSH tunnel under your
authorized Tailnet identity in a separate terminal. Use the existing service
address as the destination and run the probe on the machine opening the tunnel:

```sh
ssh -NT -o ExitOnForwardFailure=yes \
  -L 127.0.0.1:5175:100.95.174.50:19210 "$BLUEZONE_SSH"
```

```sh
jiuwenswarm-factory-operator smoke cockpit access \
  --url http://127.0.0.1:5175 --require-auth
```

Set `BLUEZONE_SSH` to your authorized SSH destination and
`COCKPIT_OPERATOR_TOKEN_FILE` to your authorized local token file. Use the
forward when local port 5175 is free. A legacy listener that answers the
anonymous slots read refuses probe qualification before credentials are sent.

Keep the JSON receipt if evidence is needed. The command reports unavailable
routes with exit 69 and omits credentials, raw replies and filesystem paths
from diagnostics. A provider's 401 or 403 identifies its auth/access boundary.
A missing model name or a rejected model request is visible separately. Keep
personal developer access, deployment role evidence and GPU acceptance
attributed to the identity and release that actually ran each check.
