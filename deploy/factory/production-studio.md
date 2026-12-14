# One production Studio on a Linux Factory host

Run the Studio ASGI app as a single worker in the systemd unit
`factory-production-studio.service`. Keep its existing Factory checkout, model
configuration and run roots when moving an installation. Use the [M2 operator runbook](operator-runbook.md) to check the Studio service and role adapters. Set
`FACTORY_PLANNER_RELEASES` to the registry belonging to that checkout.

Install the following JSON at `/etc/jiuwenswarm/production-studio.json` for a
machine-wide policy, or at `~/.config/jiuwenswarm/production-studio.json` for
the Factory account. The system file takes precedence. Use the actual absolute
paths for the deployment.

```json
{"socket":"/run/user/1001/factory-production-studio/studio.sock","registry":"/var/lib/factory/planner-releases"}
```

The service must bind the configured Unix socket and have a private
`XDG_RUNTIME_DIR`. Its route registration checks the unit, takes an exclusive
lock and verifies the active compiler in the initialized registry. Studio uses
the built-in compiler before the first admission and after a rollback to
`builtin`. Each new plan reads the registry and picks up an admitted compiler
without a Studio restart. A missing or incompatible registry or corrupt admitted
compiler produces an error. A new scheduler handoff requires a stored plan whose graph and acceptance
record name the current compiler. Existing runs keep their handoffs.

The supplied systemd user unit uses `%t/factory-production-studio/studio.sock`.
Use the Factory account's numeric UID in the corresponding JSON socket path.
Install the unit under `~/.config/systemd/user/`. In
`~/.config/jiuwenswarm/production-studio.env`, set `STUDIO_PYTHON` to the
virtual environment's Python, `STUDIO_APP` to the existing ASGI entry point,
and `STUDIO_APP_DIR` to its directory. Carry over the original Factory roots,
model bridge configuration and `PYTHONPATH`. Protect the environment file with
mode 0600. Run `systemctl --user daemon-reload` and
`systemctl --user enable --now factory-production-studio.service`.

`GET /api/factory/runs` reports legacy template availability in
`launch_enabled`. Managed Studio returns `false` and an empty
`launch_templates` list because its Scheduler requires a Planner handoff.
`FACTORY_LAUNCH_ENABLED` has no effect on either route. The legacy template
roots, `FACTORY_LAUNCH_ROOT` and `FACTORY_LAUNCH_HOME_ROOT`, apply to
unmanaged installations. For Studio's native run catalog, set
`FACTORY_RUN_ROOTS` to the absolute directories containing Factory run
homes. Use colon separators for multiple roots. Live demos have separate
read-only registrations in `FACTORY_LIVE_DEMOS`.

Submit a managed campaign from the Factory Python environment:

```sh
python deploy/factory/submit_campaign.py --task-input campaign.yaml
```

The client prints the plan ID and compiler pin, waits for planning to finish,
and creates a live scheduler handoff. Pass `--start` to start the controller
as well. A campaign with a completed intent can pass `--intent-run-id ID`.

`jiuwenswarm-factory init --planner-run /path/to/plan/graph.json` submits
the saved graph to this same Studio. The equivalent `init /path/to/plan/task.json`
form follows the same route. Studio looks up the plan in its own planner root,
checks its active compiler and allocates the scheduler home. The CLI prints
the task ID on stdout and the Studio run ID and home on stderr. To resume that
run, use the runbook launch command with `--home STUDIO_RUN_HOME resume TASK_ID`
and its usual grants. Resume uses the existing handoff and compiler pin.

Roll out the CLI and Studio together. The registry binds an admission to the
Factory host revision, which includes `jiuwenswarm/factory/cli.py`. Initialize
the registry for the release being promoted and admit its intended compiler
there. Keep the previous release and its registry together for rollback.

During migration, direct new submissions to the managed socket. Keep older
processes that own active runs until those runs finish. Older checkouts that
predate the startup guard can still serve their own workspaces. Where operators
can launch arbitrary checkouts, reserve the production workspace and service
credentials for a dedicated OS account and give clients access through the API.

When retiring a listener that RSI still polls, run `history_endpoint:app` from
`deploy/factory` on a private Unix socket with the original scheduler root.
Register that socket in RSI's Studio inventory and retain its observer records.
The historical endpoint serves only `GET /api/factory/scheduler/environment`.
The supplied `factory-history@.service` reads `history-INSTANCE.env` in the
same configuration directory. Set `STUDIO_PYTHON`, `FACTORY_DEPLOY_DIR`
(the release's `deploy/factory` directory), `PYTHONPATH`, and the original
workspace's scheduler, planner, source mirror and mailbox paths.
In legacy ASGI launch scripts, call `require_production_service()` from the
deployed policy module before loading the historical checkout.
