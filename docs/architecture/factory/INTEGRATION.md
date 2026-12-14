# Where the factory fits, and how to connect your component

The software factory sits after the planner and before the lab manager. It takes:

- the **node contracts** from the task contract, and
- the **plan** (a task graph) from the planner.

It schedules the nodes and works each one with capsules (CCs) and tools. Each node's outputs are checked before the node can close. The last node hands the inference engine to the lab manager, which passes it to a lab agent.

```mermaid
flowchart LR
  C["Task contract<br/>(arms, metrics, checks<br/>+ node contracts)"] --> P["Planner<br/>(stand-in included)"]
  P -->|"factory.plan/1"| F
  subgraph F["Software factory (this PR)"]
    direction TB
    S["Scheduler<br/>writes final contract"] --> W["Actor works a node<br/>with bound CCs"]
    W --> C1["Capsule checks<br/>one per bound CC"]
    C1 -->|"findings"| W
    C1 -->|"passing sign-offs"| V["Node verifier<br/>one verdict per attempt"]
    V -->|"verdict"| S
  end
  F -->|"deliver node:<br/>lab package"| LM["Lab manager<br/>(ours; transport replaceable)"]
  LM -->|"factory.lab-package/1<br/>mailbox, dir or HTTP"| LA["Lab agent<br/>(stand-ins included)"]
  LA -->|"factory.lab-report/1"| LM
```

## What is ours and what you can replace

| Component | Who owns it | In this PR | The interface | How to replace it |
|---|---|---|---|---|
| Task contract | Contract or planner team | `factory.contract/2` files in `jiuwenswarm/factory/contracts/` | `schemas/contract-2.schema.json`, `contract_v2.py`, [CONTRACT.md](CONTRACT.md) | Write your contracts in this format, or convert yours to it |
| **Node contracts** | Contract or planner team writes the input; the scheduler writes the final for a preliminary node | Hand-written and planner-produced contracts | `extensions["factory.node-contracts"]` in the contract, `schemas/node-contract-2.schema.json`, `node_contract.py`, [NODE-CONTRACTS.md](NODE-CONTRACTS.md) | Generate them; `node_contract.problems()` says what is wrong |
| **Planner** | Planner team | `ai_planner` (TLC-checked task graphs) delivers a planning run that `scheduler_handoff` takes (below). **Stand-in** for hand-written contracts: `planner.contract_plan` orders the node contracts as they are | `factory.plan/1`, `planner.py`, `plan` in the task file (`schemas/task.schema.json`) or `FACTORY_PLANNER=module:function` | Return a plan; the factory checks it against the node contracts |
| M1 run plan | M1 planner | Adapter, `run_plan_adapter.from_run_plan` | M1 `run_plan` (design package, `reference/run-plan.md`) | Use the adapter as a starting point. A research plan still needs a deliver node |
| Scheduler, task graph | **Ours** | `scheduler.py`, `taskgraph.py` | `factory.evidence.plan_next` and `plan_get`/`plan_patch` | Keep |
| Node work (agent, CCs, tools) | **Ours** | `controller.py`, `ccs/` (53 capsules), `AGENT.md` | CC v2 host (`jiuwenswarm/ccv2`) through the agent MCP tools | Keep; add capsules |
| **Capsule checks and node verifier** | **Ours** | `node_check.py`, `ccs/node_check/` | `node_check.start` / `status`, `node_check` observations | Keep. Choose the reviewer model with `FACTORY_REVIEW_*` |
| CC releases and request selection | CCv2 Host owns sealed releases in `FACTORY_HOME/ccstore`. The CC Factory registers qualified releases for requests. | `ccv2.ccv2.Host`, `cc_selection.py` | [Selection interface](selection-interface.md) | Use the same sealed release pool and request receipt |
| Agent runtime | Runtime team | The Codex subscription runtime under `jiuwenswarm/server/runtime/codex_subscription/` | `configure_agent` in `controller.py` (MCP config, environment variables) | Point the controller at another runtime |
| Lab manager | Ours, until a lab team takes it | `lab_manager.py`, `ccs/lab_manager/` | `factory.lab-task/1`, `factory.lab-package/1`, `factory.lab-message/1`, `factory.lab-report/1` (all under `schemas/`); [LAB-MANAGER.md](LAB-MANAGER.md) | Keep the four documents; replace the transport behind `open_mailbox` |
| Lab mailbox transport | Ours | A directory, or HTTP (`lab-server`) | `lab_mailbox.py`, `lab_http.py` (`/v1/requests`, `.../messages`, `.../files/<sha256>`, `.../blobs/<sha256>`) | Any service that serves the same messages, files and blobs |
| Release and delivery | Ours (manifest); lab team (intake policy) | `release.py`, `blobstore.py`, `factory.release/1`, `factory.admission/1` | [DELIVERY.md](DELIVERY.md): one digest-addressed release, negotiated blob transfer, admission before launch | Keep the release and receipt; fetch the blobs any way (registry, mirror, disk) |
| **Lab agent** | Lab team | **Stand-ins:** operator, factory lab queue, lab command (`lab_agent.py`) | The mailbox protocol above; the command stand-in runs `RUNNER {package} {output} {payloads}` | Implement the mailbox side (`LabAgent` is a client you can reuse) |
| Lab kit (queue, image builder, runner) | Lab team | Bundled copy in `factory/labkit/` | `FACTORY_LAB_ROOT`, `FACTORY_JOBQ_BIN`, and the others in [REPOS.md](REPOS.md) | Point the variables at yours |
| System Ontology | Ontology team | Not merged; each builder's `ONTOLOGY.yaml` is the component map | `ontology.py`; slices can carry `node_types` (README "Component map") | Add `node_types` to slices; no factory change |
| Web UI | Ours | Factory runs page, `factory_http.py` | `/api/factory/*` ([FACTORY-RUNS-HTTP.md](FACTORY-RUNS-HTTP.md)) | Optional |
| Cleanup | Ours | `cleanup.py`, `jiuwenswarm-factory cleanup` (dry run unless `--apply`) | `org.jiuwenswarm.factory*` Docker labels, `<home>/cleanup/registry.jsonl`, blob cache `pins/`; [CLEANUP.md](CLEANUP.md) | Label your own Docker objects the same way and they are cleaned with the factory's |

## The hand-offs, in order

1. **Contract → factory.**
   - `jiuwenswarm-factory init <task.json>` loads the task's contract.
   - A contract with node contracts must pass `node_contract.problems()`:
     - the node graph has no cycles;
     - every input comes from a predecessor's output;
     - every required output in a final format-2 node has a responsible CC;
     - there is exactly one leaf, a `deliver` node that hands a `lab_request` to `lab_manager`;
     - requirement ids name contract arms, checks or metrics.
2. **Planner → factory.** The task graph is seeded from the plan, with revision 1 recording which planner made it.
   - **Where the plan comes from:** the task file's `plan`, else `FACTORY_PLANNER`, else the stand-in.
   - **What a plan must do:** cover every node contract exactly once, add no other work, and keep each contract's predecessors.
   - **What each graph node takes from its node contract:** its kind, title and check policy.
   - **What the planner decides:** the initial order within the contract’s dependency and output obligations.
3. **Scheduler → actor.** The scheduler writes the final before each node runs, assigning responsible CCs and their outputs. The host admits the contract and freezes the dispatch binding. `next_work` is also available from `factory.evidence.plan_next`. For each runnable node it lists:
   - the objective;
   - the inputs, resolved to the passing checks of the nodes that produced them;
   - the outputs owed, with their criteria, the capsule checks and the node verifier policy;
   - the bound capsules and any helpful capsules;
   - what is left of the node's limits.

   A job that names a node is refused once the node's `node_limits` are used up.

   **Parallel nodes.** With `constraints.parallel.max_nodes` above 1 the controller works up to that many runnable
   nodes at once, each in its own worker session bound to its node (`FACTORY_NODE_ID`; a call for another node is
   refused), with the scheduler finalizing and revising nodes concurrently. With `constraints.parallel.worktrees`
   each node gets its own git worktree of the owned checkout: the source base plus every done ancestor's accepted
   diff, applied by digest in topological order. At a join (the node that combines predecessors, typically
   integrate or deliver) the diffs that do not combine are a `node_merge` conflict record and the join does not
   run. Otherwise, the node verifier checks the join candidate. The default is one worker.
4. **Actor → capsule checks → node verifier → done.** Each capsule checker signs off on its assigned outputs. The node verifier judges the whole candidate after all capsule checks pass. Format-2 closure cites the current passing agent judgments for both roles. A failed capsule check feeds a bounded actor fix turn under the same final. A failed node verdict or exhausted fix budget returns to the scheduler. See [Capsule checks and node acceptance](NODE-CHECKS.md).
5. **Factory → lab manager.**
   - Only the `deliver` node may compose the lab package, and the package records that node's id.
   - The deliver node's output check confirms that the lab task covers the node's arms, checks and metrics.
   - `send` posts the package to the lab manager (`$FACTORY_LAB_MANAGER_URL` in production; a local directory only in development). With a release it first uploads the blobs the lab manager lacks ([DELIVERY.md](DELIVERY.md)).
6. **Lab manager → lab agent → back.** The lab agent:
   - fetches the package and the shipped engine (an image, or a source bundle that it builds);
   - runs the tests;
   - reports.

   `report` checks the report against the package and records it as `lab_report` evidence.

## Planner → scheduler (`scheduler_handoff.py`)

| Planner (theirs) delivers | The hand-off (ours) checks | The scheduler (ours) does |
|---|---|---|
| A planning run: `graph.json` with static checks and the TLC proof, `contract.json`, `plan.json`, `task.json` | All four files are present; the graph is verified; the node contracts pass `node_contract.problems` and `preliminary_problems`; the target is a known profile; a live run has a pinned source commit. Any problem refuses the run, every problem named. | Writes each preliminary node’s final before dispatch (`scheduler_agent.py`), binds capsules, fills slots and preserves or strengthens admitted obligations |

The hand-off requires preliminary node contracts. Start a live task from a
stored planning run with `jiuwenswarm-factory --home <factory-home> init --planner-run <plan-run>/graph.json`
or the scheduler's `init` route with a stored `plan_id` and `mode: live`.
Intake checks the four delivered files against `plan-record.json`, retains the
operative task contract, and links its receipt from the scheduler final and run record.
A pasted four-file bundle is re-proven for rehearsal. A bare graph needs the
companion contract, plan, and task files.

Planner selection and capability requests inform the preliminary contracts.
Plan IR steps can use `cc_hints` to suggest installed capsules. The compiler
carries these into the node's advisory `work.helpful_ccs`. After dispatch,
`scheduler.admit_extra_capsules` can add actor capabilities from installed
capsules within the task grants and node authority ceiling. The store records
the reason, pinned release and permitted capabilities for the current dispatch.
The next actor session receives the supplemental kit. Output responsibility
and acceptance still follow the dispatched final contract.

The scheduler resolves the eligible releases when it admits a final and pins
their content at dispatch. The capsule checkers and independent node verifier
decide acceptance from execution evidence. Scheduler capsule recovery uses a
qualified release for its exact request and sends the node through finalization
again. An operator can author a final through the same admission as the
scheduler agent. Its receipt records `by='operator'`. The web routes
(`/api/factory/scheduler/*`) take a same-origin request or a client on the same machine.

## Declarative matrix waves

A structured Intent can set `execution_constraints.dimension_shape` to
`"1x2x8"` or `{"C": 1, "D": 2, "R": 8}` and set
`execution_constraints.parent_winner` to the previous winning combo's
`choices` map. The Planner carries these fields into the Factory task's
`constraints`. The Scheduler's matrix batch entry point uses the task and
the sealed slot options to build the wave.

Each width caps the number of legal selections for that dimension. A width
of one pins the dimension to its winner choices, with stock filling any
omitted slots. Keep the original source base and the winner's sealed
options available so composition can reproduce its source patches and
runtime flags. Trait conflicts and negative tactics can reduce the final
count. A winner-only declaration defaults to a 16-combo limit.

## What the stand-ins are for

The planner stand-in and the lab stand-ins exist so that the whole path runs today:
- on the DGX Spark;
- between machines over Tailscale;
- offline in the tests (`tests/factory/test_node_contracts.py` runs contract → plan → checked nodes → lab manager → command lab agent → recorded report).

They are not meant to be clever. Replace them through the interfaces above.
