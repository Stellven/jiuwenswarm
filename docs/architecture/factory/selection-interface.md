# Scheduler capsule selection

The CCv2 Host prepares and verifies immutable releases in
`FACTORY_HOME/ccstore/releases/<release-digest>/`. The pool can hold multiple
releases of a capsule. The scheduler names the capsule in a host-recorded
`cc_request` and uses the qualified release returned for that task and node
when finalizing. The host freezes the release digest in the dispatch binding.

The scheduler sends the request as JSON on stdin to the configured
`FACTORY_CC_FACTORY` command. Without that command, the request goes to
`FACTORY_HOME/CC_REQUESTS.md` for the operator. The trusted CC Factory can
register an already sealed release using the frozen task qualification policy
and verification observation IDs. It checks eligibility under that policy.
This command takes the dispatch JSON with
`task_id` and `request_id` on stdin.

```bash
python -m jiuwenswarm.factory.cc_selection "$FACTORY_HOME" POLICY_ID VERIFICATION_ID < dispatch.json
```

Registration checks the request's target capsule, qualification evidence and
role kits. A fix or revision requires a new version and release. The command
writes the task-scoped `cc_request_registration` observation
`cc-registration:<request_id>`. The scheduler polls that receipt, rechecks
qualification and records `cc_request_resolved` with the selected release
and registration ID. The held node can then be finalized again with the
selected release.

```bash
jiuwenswarm-factory show TASK_ID REQUEST_ID
jiuwenswarm-factory show TASK_ID "cc-registration:REQUEST_ID"
```

Use the resolution entry under `record.actions` in the
[run record](CONTROLLER.md#read-the-run-record) to trace the selection back to
its registration. The receipt is scoped to that request in that task.
