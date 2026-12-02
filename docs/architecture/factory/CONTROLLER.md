# Factory controller

`jiuwenswarm factory` and `jiuwenswarm-factory` share the same CLI. Help, init,
status, show and cancel do not start a model. Run and resume start separate
Jiuwen agents for scheduler and actor turns. The scheduler
writes the final contract binding each node's CCs and the host
freezes the dispatch binding before the actor starts. [Capsule checks and the
node verifier](NODE-CHECKS.md) decide closure. Capsule check findings feed
bounded actor fix turns. A failed node verdict or exhausted fix budget returns
the node to the scheduler.

## Operator task

Schema: `jiuwenswarm/factory/schemas/task.schema.json`.
Example: `jiuwenswarm/factory/tasks/star-spark-expert_weight_cache.json`.

Required fields: objective (text), constraints (object/list), allowed_effects
(grant strings), target (text/object), budget (positive max_turns and
wall_clock_s), contract_id, initial_run_config (object), component_cc, source
(subpath relative to agent-workspace and pre_integration_commit).
Optional task_id defaults to a generated ID. Optional operator_labels is an
object passed verbatim alongside the first-turn objective. Optional resources is
also an object passed verbatim in that message. component_cc may name a whole
capability capsule, such as engine.expert_streaming, rather than one component.
The expert-streaming task is tasks/expert-streaming-qwen36.json: its source.branch
is stream. For qwen36-bare-greedy-v1 the host accepts branch names matching
[a-z][a-z0-9_-]* and creates the ref at cf34d3113 only if absent; it never switches
or resets the checkout. The example uses
J-OM11 pg8 environment with LLAMA_EXPERT_PREGATE_K="48", explicitly labeled
controlled-invalid. Neither init nor the host loop repairs operator settings.

## Live operator procedure

These commands start real services/jobs and are **not** part of the offline unit
tests. Set FACTORY_SOURCE_REPO to an existing local llama.cpp repository that
contains e14b87603, the component's pre-integration revision. The ordinary
lab llama.cpp checkout is not assumed to contain that revision.
Keep the reference repository read-only; clone into the owned workspace.

| Setting | Purpose |
|---|---|
| `FACTORY_AGENT_OPENAI_BASE_URL` | OpenAI-compatible model API for scheduler, actor and scheduler-requested replan |
| `FACTORY_SCHEDULER_MODEL` and `FACTORY_ACTOR_MODEL` | Models for the two agents |
| `FACTORY_PLANNER_MODEL` | Model for scheduler-requested replans |
| `FACTORY_AGENT_API_KEY` | Model API credential, when required |
| `FACTORY_REVIEW_OPENAI_BASE_URL` and `FACTORY_REVIEW_MODEL` | Model API for the capsule checker and node verifier. Set `FACTORY_REVIEW_API_KEY` if required. |

Use HTTPS for remote model APIs. HTTP is supported on loopback for local models and tests.
The `FACTORY_AGENT_API_KEY_FILE` and `FACTORY_REVIEW_API_KEY_FILE` settings accept
operator-owned key files and take precedence over their environment values.
Jiuwen owns the sessions and tool calls. The model API supplies replies. The
scheduler sees the scheduler capsule, and the actor sees the releases and
capabilities admitted for the dispatch. The actor uses the source workbench for
workspace edits and the LabManager capsule to seal and send the package.

```bash
cd ~/projects/jiuwenswarm
export FACTORY_HOME="$PWD/artifacts/factory-demo"
export FACTORY_SOURCE_REPO=/absolute/path/to/local/llama.cpp-with-e14b87603
mkdir -p "$FACTORY_HOME/agent-workspace"
git -C "$FACTORY_SOURCE_REPO" rev-parse --verify 'e14b87603^{commit}'
git clone --local --no-hardlinks "$FACTORY_SOURCE_REPO" "$FACTORY_HOME/agent-workspace/llama.cpp"
git -C "$FACTORY_HOME/agent-workspace/llama.cpp" checkout --detach e14b87603
FACTORY_DEMO_TASK=$(.venv/bin/jiuwenswarm-factory init jiuwenswarm/factory/tasks/star-spark-expert_weight_cache.json)
printf '%s\n' "$FACTORY_DEMO_TASK" > "$FACTORY_HOME/demo-task-id"
.venv/bin/jiuwenswarm-factory run "$FACTORY_DEMO_TASK" \
  --grant process.exec --grant workspace.read --grant workspace.write --grant gpu.use
.venv/bin/jiuwenswarm-factory status "$FACTORY_DEMO_TASK" --json
.venv/bin/jiuwenswarm-factory show "$FACTORY_DEMO_TASK"
```

The existing durable campaign jobq worker must be available for submitted work;
Docker/group access, Jetson toolchain, model/prompt/reference-image prerequisites
belong to the operator. No worker, Docker/GPU run or reference freeze is launched
by init/configure. The current example permits local commits only in the owned checkout and forbids
push/publication. The agent must stop with bounded evidence if integration/build
requires authority or prerequisites it lacks.
A scored accept also requires a frozen reference under qwen36-greedy-v1; the
agent must never edit/freeze the contract itself.

After a controller restart, use the saved task ID and repeat the operator grants:

```bash
FACTORY_DEMO_TASK=$(cat "$FACTORY_HOME/demo-task-id")
.venv/bin/jiuwenswarm-factory resume "$FACTORY_DEMO_TASK" \
  --grant process.exec --grant workspace.read --grant workspace.write --grant gpu.use
# In another terminal, to record cancellation intent for active attempts:
.venv/bin/jiuwenswarm-factory cancel "$FACTORY_DEMO_TASK"
```

Resume reconciles attempts before model calls. The controller rebuilds a
fresh actor turn from the retained task, current dispatch and evidence.
Budgets persist across restarts and
cannot be reset by resume. Exhaustion produces partial with pending attempts and
questions; it does not cancel running jobs or imply a pass. Grant defaults are
empty, and effective grants are always task allowed_effects intersect CLI flags.

### Mission supervisor

On a Linux host, run `python -m jiuwenswarm.factory.mission_supervisor` with
`--home`, `--task`, `--workspace`, `--source` and the immutable Studio image ID
in `--image`. The supervisor starts the controller with the Studio image's
`/opt/venv/bin/python`. For a custom control image, `--python-bin` selects the
absolute path to its interpreter with openJiuwen and MCP installed.

Set the model endpoints and model names above in the supervisor's environment.
Use endpoint URLs without embedded credentials, query parameters or fragments.
When authentication is required, set `FACTORY_AGENT_API_KEY_FILE` or
`FACTORY_REVIEW_API_KEY_FILE` to a key file outside the Factory workspace
that the supervisor user can read. The supervisor mounts each configured file
read-only under `/run/secrets` and gives the controller its container path.
Model endpoints must be reachable from the control container.

## Read the run record

Use the same `FACTORY_HOME` as the run.

```bash
jiuwenswarm-factory status TASK_ID --json
jiuwenswarm-factory plan TASK_ID --json
jiuwenswarm-factory show TASK_ID OBSERVATION_ID
jiuwenswarm-factory run-record TASK_ID --out run-record.json
```

`status` shows progress, `plan` shows the graph, and `show` reads an individual
record by ID or dumps the task when the ID is omitted. The export requires stored contract provenance and wraps a
`factory.run-record/2` document in `{record, sha256}`. Under `record.nodes`, read
`finals`, `revisions`, `cc_signoffs` and `node_verdicts`. Match the verdict's
`signoffs` IDs to the capsule checks and compare their candidate digests and
dispatch binding. For the full binding, read the observation
`TASK_ID:binding:NODE_ID:DIGEST_PREFIX` using the first 16 characters of the
binding digest. `record.actions` includes capsule fix turns and request
resolution. Use `show` for the underlying observations including
[reused measurements](DELIVERY.md#the-release) and
[selection receipts](selection-interface.md).

Transcripts append scrubbed events (including tool calls/results) to
`FACTORY_HOME/sessions/<task_id>.jsonl`. Host progress is in the adjacent
`.state.json`; evidence stays in Store at FACTORY_HOME. MCP configuration lives
outside the agent workspace, with data in agent-data and CC receipts in ccstore.
