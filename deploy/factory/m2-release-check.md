# Bluezone M2 release check

One outbound poller observes public `refs/heads/M2` every 30 seconds, keeps the
newest pending observation and invokes a fixed local browser adapter. Both
checks of M2 use credential-free Git HTTPS against the canonical repository.
The observed SHA stays data. [M2-RELEASE-IF-001 r1](../../docs/code/Missions/M2-RELEASE-CHECK/M2-299/TASK.md#m2-release-if-001-r1)
defines the zero-argument invocation and terminal receipt.
The `bluezone-release-offline` job in [Factory CI](../../.github/workflows/factory-ci.yml)
builds the SPA and runs fixture tests on a GitHub-hosted runner. The local
outbound poller is the sole proposed persistent live trigger.

## Commissioning

The current GPU slot remains under active recovery-operator custody. The
existing Cockpit checkout was observed at
`13783865a7615f3493e1421b5fbf17a944fa3970`. It differs from this candidate,
and the running executor and served assets lack matching sealed proof.
Commissioning requires both RTX 4080 SUPER UUIDs and the live processes and
VRAM occupancy for each to be accounted for, release of the current campaign's
custody and a same-SHA approved window with the shared GPU leases. The operator
must also match the deployed commit, tree, lockfile and asset digest to the
approved build and the installed adapter pin. An occupied slot or unverifiable
deployment leaves #299 open.

#303 through `b9fe23152` supplies bounded candidate batches, retained admitted
work and isolated build proof with executable-digest custody. The release
journey uses that managed wave for its paired measurements and artifact lineage.

1. Provision the dedicated Linux system account `ai4r-m2-release`, its private
   state directory `/var/lib/ai4r-m2-release-check` (0700), and the root-owned
   installation `/opt/ai4r/m2-release-check`. Stage the approved source under
   `source/`, a working Python 3.12 venv with the browser worker dependencies
   under `venv/`, and the matching Playwright Chromium under `chromium/`.
   Dependencies and real interpreter paths must be outside home directories
   and writable only by root. Verify Chromium can start as the dedicated
   account under systemd with unprivileged Chromium sandboxing and the
   approved trust store. Install the tracked files as root.

   ```sh
   install -d -o root -g root -m 0755 /opt/ai4r/m2-release-check/bin
   install -o root -g root -m 0644 deploy/factory/m2_release_poller.py /opt/ai4r/m2-release-check/
   install -o root -g root -m 0755 deploy/factory/browser-release-check /opt/ai4r/m2-release-check/bin/
   install -o root -g root -m 0644 deploy/factory/ai4r-m2-release-check.service /etc/systemd/system/
   ```

2. From the clean approved Cockpit checkout, build into a new directory outside
   the checkout using the staged npm cache. The builder runs offline `npm ci`
   and `npm run build` in a fresh detached checkout, then seals the source,
   package lock, Node/npm versions and built files.

   ```sh
   python -m jiuwenswarm.factory.release_gate.deployment --sha "$M2_SHA" \
     --output "$RELEASE_DIR" --npm-cache "$NPM_CACHE"
   export FACTORY_BLUEZONE_RELEASE_MANIFEST="$RELEASE_DIR/manifest.json"
   ```

   Configure an isolated durable `FACTORY_CONTINUOUS_RUN_ROOT`,
   the managed executor and measured model (`FACTORY_BLUEZONE_RELEASE_MODEL`),
   the same-SHA authorization file (`FACTORY_BLUEZONE_RELEASE_WINDOW` with
   `m2_sha`, `starts_at`, `expires_at` in Unix seconds for the timestamps,
   covering the managed wave timeout plus 60 seconds),
   and the RSI operations directory. Start the dedicated release listener
   under its own service identity with the scoped `COCKPIT_RELEASE_TOKEN`
   supplied by its service secret store. Use the commissioning port
   `127.0.0.1:19444` for this release listener. The real llama-server occupies
   `127.0.0.1:5175`, which the release install rejects.

   ```sh
   python -m deploy.factory.cockpit_tailnet_server --release-gate --allow-writes \
     --host 127.0.0.1 --port 19444 --dist "$RELEASE_DIR/dist" --rsi-ops-dir "$RSI_OPS_DIR"
   ```

   Keep the loopback listener dedicated to this service and inaccessible
   through public forwarding. For remote access, terminate verified TLS at
   a dedicated HTTPS origin using a certificate trusted by Chromium and
   Playwright on the poller host. Forward that exact origin to the dedicated
   listener without redirects and without logging credential headers. Use
   the configured canonical origin without a trailing slash or URL path.
   Preserve the public Host and HTTPS scheme through the trusted loopback
   proxy so Cockpit's same-origin POST check sees the browser's exact origin.

3. In root-owned `/opt/ai4r/m2-release-check/config` (0750, group
   `ai4r-m2-release`), provision `cockpit.json` (0640) as
   `{"origin":"http://127.0.0.1:19444","identity":{...}}`. Copy the full seal's
   `identity` object with `executor_sha`, `source_tree` and
   `frontend_sha256` plus the `frontend_build` receipt from
   `$RELEASE_DIR/manifest.json`. Provision `cockpit-credential.json` (0640, same group)
   with `origin` and `token` fields. Use the same exact origin and dedicated
   randomly generated URL-safe credential supplied to the listener. Update
   the files atomically for an approved rollout. Keep the same listener
   origin and durable campaign store available until a dispatched check
   settles. Browser traces, HARs and credential headers are excluded from
   retained evidence. The browser forwards the credential only to the exact
   configured origin's SPA assets, Cockpit status and release routes. It
   blocks redirects and limits writes to the fenced submit and owned graceful stop.

4. Initialize state once as the service account with
   `/usr/bin/python3 -I /opt/ai4r/m2-release-check/m2_release_poller.py init`.
   Preserve the database, lock and campaign directories across restarts.
   Provisioning leaves the poller inactive. Activation is separate from
   provisioning and requires the commissioned inputs and operator authority.

## Inspect and recover

Run `/usr/bin/python3 -I /opt/ai4r/m2-release-check/m2_release_poller.py status`
as the poller account. Its database records superseded observations, current
custody and any validated receipt digest. Each attempt's private directory
holds `progress.json` while pending. After settlement, `receipt.json` uses the
poller attempt ID in `campaign_id` and the real Cockpit ID in
`cockpit_campaign_id` when a campaign was confirmed.

The adapter has a 15-minute readiness deadline before the first POST. A newer
canonical SHA cancels an unsubmitted attempt. If readiness is still unverified
at the deadline and Cockpit has no known active campaign, the result is
`missing_evidence`. After submission, a
new SHA leaves the active campaign alone. A settled flat result with a paired
parity-qualified candidate waits up to 15 minutes for an authorized RSI
review in the configured journal. A deadline with settled but unverified
evidence produces `missing_evidence`. See the [RSI decision path](release_gate/README.md).

Create `stop.request` in the active private attempt directory to request
Cockpit's **Stop After Current Run**. Wait for settlement before planned
maintenance. A lost response, interruption or 8.5-hour observation deadline
without established settlement leaves the poller's dispatch fence in place.
For authorized recovery, confirm the old browser process is gone and invoke
the same installed executable as the service account with the original
seven environment variables and exact private working directory from the
interface. A durably attempted POST is never repeated on resume. Keep the
existing browser attempt file and any terminal receipt. If Cockpit is still
uncertain, retain the fence until it can be reconciled.
