# Bluezone browser release worker

The [outbound poller and commissioning guide](../m2-release-check.md) owns
installation, canonical M2 observation and serial dispatch. The browser drives
the existing Cockpit with one 8/1/8 wave of 64 requested Granite-4.0-H-Tiny Q4_K_M
cells and F16 KV. Preflight, submit and terminal evidence bind the prompt hash, matrix and
installed SHA, source tree, frontend lock and sealed SPA digest. The managed
wave uses the same cooperative `FACTORY_GPU_LOCK_DIR` as the recovery operator
and Lab.

Receipt coverage records the cells actually planned, admitted, represented by
distinct sources, and measured with eligible GPU pairs. All 64 cells must
reach admission before the release can pass. Evidence and RSI
handoffs use v2. The poller reads v1 non-passing terminal receipts for custody,
and a v1 pass leaves its dispatch fence in place.

A flat result with a paired parity-qualified candidate writes
`release-rsi-handoff.json` in the retained wave. With an
approved RSI workspace and Node 24, set `RSI_BLUEZONE_RELEASE_PYTHON` to the
Factory Python and `RSI_OPERATIONS_DIR` to the workspace. The RSI operator
uses the existing authorized path to verify the handoff and record a decision.

```sh
node packages/software-factory-rsi/operations/bluezone-release.mjs <wave-directory> <full-M2-SHA> accept_flat
```

Use `reject` for a rejected result. The command retains the verified decision
and its linked receipt in the RSI journal. The release listener reads that
journal, and the browser checks the decision within the poller's evidence
deadline.

The [UX-299 verification record](../../../docs/code/Missions/M2-COCKPIT-UX/UX-299/tasks.md)
covers the locally built SPA and offline fixtures.
