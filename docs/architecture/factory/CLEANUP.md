# Cleaning up after factory work

Factory runs share machines: the DGX Spark lab host and the factory hosts. A run leaves worktrees, build slots,
Docker images and containers, lab requests, cached blobs and pack views, job records and temporary files.
`jiuwenswarm-factory cleanup` removes them. It is safe by default:

- it **lists only** (dry run) unless you pass `--apply`;
- it removes only things the factory made: Docker objects with the factory label, paths under the factory's own
  directories, paths in the cleanup registry, jobs named `factory:<attempt>` of this home;
- it never removes anything of a task that is running, paused or otherwise unfinished, a running container, an
  image a container uses, a pinned blob or view, or a lab request that is not finished;
- it refuses a home whose controller lock is held, and holds the lock while it deletes, so no controller starts
  in the middle.

Code: `jiuwenswarm/factory/cleanup.py`. Tests: `tests/factory/test_cleanup.py`.

## What the factory creates, and where

| Target | What | Where | How cleanup knows it is ours |
|---|---|---|---|
| `worktrees` | Per-node git worktrees (parallel nodes) | `<home>/node-worktrees/<task>/<node>-<stamp>` | Under the home, and in `<home>/cleanup/registry.jsonl`. Removed through `parallel.remove_node_worktrees` (git owns the worktree metadata); skipped with a note when a build does not have it |
| `build-slots` | Lab build slots and ccache | `<build cache>/slots/<key>`, `<build cache>/ccache`; build cache = `FACTORY_LAB_BUILD_CACHE` or `<home>/lab-build` | Under the build cache. Shared by every task: by age only (`--older-than`) |
| `images` | Engine images (`lab_build`, `spark_engine`, `runtime_job`) | Docker | Label `org.jiuwenswarm.factory=1`, plus `.home` and `.task`. Images loaded with `docker load` (`release.load_oci`) cannot carry labels: they are in the registry. **Opt-in**: needs `--target images` |
| `containers` | Image checks, native builds, lab runs (`OwnedContainerGuard`), config-image scratch containers | Docker | Same labels, plus `.created`. Running ones are always kept |
| `volumes` | Volumes the factory labels | Docker | Same labels. Docker refuses to remove a volume in use |
| `buildx-cache` | BuildKit cache | A dedicated builder named `jiuwenswarm-factory` (`FACTORY_BUILDX_BUILDER`) | Only that builder is pruned, by age. The default builder is shared and never pruned |
| `blobs` | Verified blob caches (packs are hundreds of GB) | `<mailbox>/blobs`, `<home>/lab-blobs`, `FACTORY_LAB_BLOB_CACHE`, `FACTORY_LAB_CACHE/blobs`, `--blob-store DIR` | Inside a blob cache. Least recently used first, down to `--keep-bytes`; pins and blobs that unfinished requests link are kept. **Opt-in**: needs `--target blobs` |
| `pack-views` | Read-only pack directories (hard links into the cache) | `<blob cache>/views/<name>` | Inside a blob cache. By age; pinned views kept. The blobs stay |
| `mailbox` | Lab requests (package, messages, linked files) | `<home>/lab-mailbox/requests/<id>`, `FACTORY_LAB_MAILBOX`, `--mailbox DIR` | Inside a mailbox. Only finished requests (reported, rejected, failed, cancelled), of a selected task or idle for `--older-than` |
| `jobs` | Job queue records and logs | `JOBQ_DIR` (the shared host queue): `job-*.json`, `job-*.log`, `env/job-*.json` | Name `factory:<attempt>` and the attempt is in this home's store. Other users' jobs and queued/running jobs are never touched |
| `tmp` | Crash leftovers (normally removed by the code that made them) | `$TMPDIR/factory-scratch-*` (and the other `factory-*` prefixes in `TMP_PREFIXES`), `<home>/tmp*`, `<build cache>/tmp/*`, `<blob cache>/partial/*`, `<blob cache>/views/.staging-*`, registered scratch | Prefix or place, and untouched for at least 24 h |

Not cleaned by this command (by design):

- **The home itself** (`factory.sqlite`, evidence, artifacts, `sessions/`). It is the run's record. A scratch home you
  made for a test is yours to `rm -rf` once `cleanup` has removed what lives outside it.
- **Capped-run scopes** (`systemd-run --scope`): they end with their process; nothing persists.
- **Images without the label**, such as earlier hand-built `factory/*` images. Remove those by hand.

## Scopes

One scope is required:

- `--task ID` (repeatable): that task's things. An unfinished task is reported and left alone.
- `--all-finished`: every finished task of the home (outcome `accept`, `reject`, `report_inconclusive`,
  `stop_missing_prerequisite`, `partial`, `cancelled`, and no queued or running attempt).
- `--older-than AGE` (`90m`, `12h`, `7d`, `2w`): finished tasks that ended that long ago, and the not task-scoped
  things (build slots, views, blobs, finished requests, buildx cache, unlabelled-by-task images) unused that long.

Targets: `--target T` (repeatable). The default is every target except `blobs` and `images`.

## Examples

On a factory host:

```bash
# What would go for one finished task (dry run, the default)
jiuwenswarm-factory cleanup --task muse-r8

# Delete it
jiuwenswarm-factory cleanup --task muse-r8 --apply

# Every finished task, including its engine images
jiuwenswarm-factory cleanup --all-finished --target images --target containers --target worktrees --apply

# Weekly sweep, as JSON for a log
jiuwenswarm-factory --home /srv/factory cleanup --older-than 7d --json

# Another home
jiuwenswarm-factory --home ~/scratch-home cleanup --all-finished
python -m jiuwenswarm.factory.cleanup --home ~/scratch-home --all-finished   # the same
```

On the lab host (the Spark), where the lab manager keeps the mailbox and the blob cache:

```bash
# Finished requests idle for 3 days, their views, and leftovers
jiuwenswarm-factory cleanup --mailbox /var/lib/lab/mailbox --older-than 3d

# Shrink the blob cache to 400 GB, least recently used first; pinned and in-use blobs stay
jiuwenswarm-factory cleanup --mailbox /var/lib/lab/mailbox --target blobs --keep-bytes 400G --older-than 1d
jiuwenswarm-factory cleanup --mailbox /var/lib/lab/mailbox --target blobs --keep-bytes 400G --older-than 1d --apply

# Pin a release (its pack and engine blobs) or a view so no cleanup removes them
jiuwenswarm-factory cleanup pin --store /var/lib/lab/mailbox/blobs muse-q2-demo --release release.json
jiuwenswarm-factory cleanup pin --store /var/lib/lab/mailbox/blobs muse-pack --view <view name>
jiuwenswarm-factory cleanup pins --store /var/lib/lab/mailbox/blobs
jiuwenswarm-factory cleanup unpin --store /var/lib/lab/mailbox/blobs muse-q2-demo
```

The lab host has no task records, so lab cleanup goes by request state and age (`--older-than`) and pins.
A request's own `origin.task_id` is honoured when the same home holds that task.

## Output

The dry run prints one row per item (`TARGET ITEM SIZE REASON`), the total bytes, what was kept and why, and
notes (for example "no dedicated builder", "remove_node_worktrees not available"). `--json` prints the same as
`{home, dry_run, tasks, items[], skipped[], notes[], total_bytes}`. `--apply` prints the rows with `removed` or
`FAILED (...)`; one failure does not stop the rest, and the exit code is 1 when any failed. Exit 3: the home
lock is held. Exit 2: bad arguments.

Sizes are apparent sizes. Blobs, views and request files are hard links to the same bytes: the disk space comes
back when the last link goes (remove the finished requests and views first, then collect blobs).

## For code that creates things

- A Docker object: add `cleanup.label_argv()` (or `docker_labels()`) to `docker build/run/create`. For images pass
  `created=False`, so a rebuild keeps the same image ID. `FACTORY_TASK_ID` and `FACTORY_HOME` fill the task and
  home labels.
- A path outside the home's own directories, or an image loaded without labels: `cleanup.register(target, path,
  task_id=..., image=...)` appends to `<home>/cleanup/registry.jsonl`.
- A temporary directory in the system temp dir: use a `factory-` prefix listed in `cleanup.TMP_PREFIXES`
  (e.g. `tempfile.TemporaryDirectory(prefix='factory-scratch-')`).
- A blob or view that must survive: `BlobStore.pin(name, digests, views)`.
