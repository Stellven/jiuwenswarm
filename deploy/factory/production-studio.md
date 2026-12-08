# One production Studio on a Linux Factory host

Run the Studio ASGI app as a single worker in the systemd unit
`factory-production-studio.service`. Keep its existing Factory checkout, model
configuration and run roots when moving an installation. Set
`FACTORY_PLANNER_RELEASES` to the registry belonging to that checkout.

Install the following JSON at `/etc/jiuwenswarm/production-studio.json` for a
machine-wide policy, or at `~/.config/jiuwenswarm/production-studio.json` for
the Factory account. The system file takes precedence. Use the actual absolute
paths for the deployment.

```json
{"socket":"/run/factory-studio/production.sock","registry":"/var/lib/factory/planner-releases"}
```

The service must bind the configured Unix socket and have a private
`XDG_RUNTIME_DIR`. Its route registration checks the unit, takes an exclusive
lock and verifies the current admission. Each new plan reads the registry
again. A new scheduler handoff requires a stored plan whose graph and acceptance
record name the current compiler. Existing runs keep their handoffs.

Submit a campaign from the Factory Python environment:

```sh
python deploy/factory/submit_campaign.py --task-input campaign.yaml
```

The client prints the plan ID and compiler pin, waits for planning to finish,
and creates a live scheduler handoff. Pass `--start` to start the controller
as well. A campaign with a completed intent can pass `--intent-run-id ID`.

During migration, direct new submissions to the managed socket. Keep older
processes that own active runs until those runs finish. Older checkouts that
predate the startup guard can still serve their own workspaces. Where operators
can launch arbitrary checkouts, reserve the production workspace and service
credentials for a dedicated OS account and give clients access through the API.

When retiring a listener that RSI still polls, run `history_endpoint:app` from
`deploy/factory` on a private Unix socket with the original scheduler root.
Register that socket in RSI's Studio inventory and retain its observer records.
The historical endpoint serves only `GET /api/factory/scheduler/environment`.
In legacy ASGI launch scripts, call `require_production_service()` from the
deployed policy module before loading the historical checkout.
