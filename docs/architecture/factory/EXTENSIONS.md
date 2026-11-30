# Factory extensions

The factory core (`jiuwenswarm/factory`) is generic. Checks that belong to a single run or
experiment live in separate modules, such as `jiuwenswarm/factory/demo/`. The core never
imports those modules. It calls them through a small registry,
`jiuwenswarm/factory/extensions.py`.

## Activation

A module registers its hooks when it is imported. The core imports modules from two
sources:

- the operator environment: `FACTORY_EXTENSIONS=pkg.mod_a,pkg.mod_b`;
- a task's `constraints.extension_modules` list.

Only modules inside `jiuwenswarm` are imported. If a listed module cannot be imported, the
call that needed it fails, so the task does not run without its extension.

A hook applies to a task when its key appears in the mapping the core passes. For most
hooks that mapping is the task's `constraints`, for example `seeding_checkpoint`. For
`lab_host_path` it is the contract's `extensions`, for example `muse.r11-seeding`. When no
hook is registered for a key, the behaviour is unchanged.

## API

```python
from jiuwenswarm.factory import extensions

extensions.register(point, key, fn)                                   # a hook at one point, for tasks carrying `key`
extensions.register_capped_recipe(name, admit, execute, model_load=True)  # a capped_runner recipe
extensions.register_contract_dir(path)                                # checked-in contracts outside factory/contracts
extensions.task_hooks(point, task)   # the core's lookup: [(fn, constraints[key]), ...]
extensions.NOT_HANDLED               # sentinel returned by check_inputs / host_check hooks that pass
```

| Point | Called from | Signature | Effect |
|---|---|---|---|
| `decision` | `api` evidence.publish (decision) | `fn(host, task, config, record)` | Raise to refuse a terminal decision. |
| `build_request` | `builder.Builder.submit` | `fn(host, task, config, request, node_id)` | Raise to refuse a build. |
| `controller_wait` | `controller` before each agent turn | `fn(host, task, config) -> None \| (reason, deadline_reached)` | Wait for external evidence without spending turns. |
| `node_guard` | `scheduler.next_work` and `taskgraph.dispatch_precondition` | `fn(host, task_id, config, nodes, node_id)` | Raise `ValueError` to hold a node. Both entry points apply the same guards. |
| `lab_draft` | `lab_manager.draft_task` | `fn(task, config, contract, draft) -> draft` | Adjust a drafted lab task. |
| `lab_compose` | `lab_manager.compose` | `fn(host, task, config, node_id, lab_task)` | Raise to refuse a lab package. |
| `lab_host_path` | `lab_manager.task_problems` | `fn(contract, config, lab_task, path) -> bool` | Allow one absolute path inside the delivered runtime. Keyed by contract extension. |
| `check_inputs` | `node_check.NodeChecks.start` | `fn(checks, host, task, config, node, entry, checkout, diff_path, verifier_inputs, refs)` | Return the host-bound verifier inputs, or `NOT_HANDLED`. |
| `verifier_call` | `node_check._call_verifier` | `fn(host, task, config, request)` | Re-check inputs before a capsule verifier runs. |
| `host_check` | `node_check.host_check` | `fn(store, task, config, node, entry, refs)` | Return the found record for a host-checked output, or `NOT_HANDLED`. |
| `host_artifacts` | `node_check.host_check` | `fn(store, task, config, entry, refs) -> list` | Extra artifacts for a host check. |
| `source_guard` | `source_workbench.dispatch` (not yet wired) | `fn(host, task, config, operation, inputs)` | Raise to refuse a write, edit or localcommit. |

Capped-run recipes registered with `register_capped_recipe` are admitted by their own
`admit(host, task_id, args, node_id)`. They run as `execute(run)` inside the capped job.
When `model_load` is true they also need `constraints.model_runs` and get the memory cap.

## Related generic behaviour (no hook)

- **Post-load runtime checker.** A staged contract revision may add a `runtime_checker`
  policy with `mode: post-load` under one contract extension, whatever its name.
  `taskgraph._contract_repin` then applies the post-load repin rules. A contract may
  declare at most one such extension.
- **Host-scoped capsule verifiers.** `node_check.HOST_SCOPED_VERIFIERS` maps a capsule to
  a module that runs its verifier once, inside a host-owned capped scope, after the
  operator approves it. The module exposes `approved(home, request)` and
  `submit(store, request, work)`. The only entry is `weights.build_expert_scale_wiring`,
  handled by `jiuwenswarm/factory/wiring_fixture.py`, with its approval in
  `FACTORY_HOME/wiring-fixture-approval.json`. The approval names the task and node.
- **Host workload names.** `lab_host_probe` recognises generic build, test and helper
  processes. `FACTORY_HOST_PROBE_EXTRA="helper:name,test:name"` adds site-specific
  launchers.

The current consumers are listed in `jiuwenswarm/factory/demo/README.md`.
