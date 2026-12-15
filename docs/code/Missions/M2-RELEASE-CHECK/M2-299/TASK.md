# M2-299 · Bluezone outbound release-check poller

| Field | Value |
| --- | --- |
| Revision and executor | r1, 2026-12-14, Codex |
| Source and scope | [Issue #299](https://github.com/Stellven/Inferece-Engine-SW-Factory/issues/299), the outbound poller and the local browser adapter handoff. Durable exact-SHA observation, serial dispatch, pending coalescing, result provenance and inactive host provisioning. |
| Ownership | The browser worker owns browser, Q4_K_M, F16 KV and RSI validation. Product UI, backend adapters, proofs, batching and model internals are outside this task. |
| Checkout and integration base | `feat/299-bluezone-m2-browser-gate`, `0c587a2c76d8cf8c1f11234a17456eab49725f84` over #303 `b9fe23152` |
| Implementation and tests | `deploy/factory/m2_release_poller.py`, `deploy/factory/ai4r-m2-release-check.service`, `deploy/factory/browser-release-check`, `deploy/factory/release_gate/`, `tests/factory/test_m2_release_poller.py`, `tests/factory/test_m2_release_browser_adapter.py` |
| Native records | [Register](../TASKS.md), [spec](spec.md), [plan](plan.md), [work and evidence](tasks.md) |
| Operational instructions | [Bluezone release-check deployment](../../../../../deploy/factory/m2-release-check.md) |

## M2-RELEASE-IF-001 r1

The invocation fields also apply to r2 below.

The poller invokes the operator-installed executable
`/opt/ai4r/m2-release-check/bin/browser-release-check` with zero arguments, no stdin and a
new private campaign directory as its working directory. `PATH` is `/usr/bin:/bin`
and `HOME` is the dedicated state directory. These five variables carry input and
output data.

| Environment variable | Meaning |
| --- | --- |
| `M2_RELEASE_REPOSITORY` | Literal `Stellven/Inferece-Engine-SW-Factory` |
| `M2_RELEASE_REF` | Literal `refs/heads/M2` |
| `M2_RELEASE_SHA` | Exact sampled SHA, 40 lowercase hexadecimal digits |
| `M2_RELEASE_CAMPAIGN_ID` | Poller-generated 32 lowercase hexadecimal digits, the stable correlation ID for this dispatch |
| `M2_RELEASE_RECEIPT` | Absolute path `<state-dir>/campaigns/<campaign-id>/receipt.json` |

The worker uses the campaign ID to correlate the local dispatch. Cockpit
retains its own campaign ID, reported separately as `cockpit_campaign_id`.
It verifies the exact deployed SHA before any release-check submission and
uses operator-installed code and dependencies. The SHA is a data field.

A receipt is a JSON object of at most 65,536 bytes with these required
string fields.

| Receipt field | Value |
| --- | --- |
| `schema` | `ai4r.m2-release-check/1` |
| `repository`, `ref`, `sha`, `campaign_id` | Exact values from the corresponding inputs |
| `status` | `passed`, `failed`, `cancelled` or `missing_evidence` |

The worker publishes the receipt only after it has established that no GPU
request for this campaign remains in flight. Write the file in the same
directory, flush and fsync it, rename it to the receipt path, then fsync the
directory. Treat the published receipt as immutable. Additional fields may
reference browser, lab or RSI evidence. Keep credentials out of the receipt
and stdout/stderr. The browser owner determines the verdict against the real
release criteria. Exit zero for `passed` and nonzero otherwise. The poller
retains both the receipt verdict and any observed exit code. A `passed` receipt
paired with an observed nonzero exit produces `runner_error`.

Process exit, timeout elsewhere, or an invalid, pending or absent receipt
leaves a durable dispatch fence. The poller issues no retries or cancellation.
On restart, the browser owner or an operator can reconcile the existing
campaign by its ID and publish the same terminal receipt after confirming the
request settled. The poller records receipt-based recovery and an unknown exit
code if it did not observe the process exit. The [offline boundary verification](plan.md)
exercises a local child process and the adapter's same-attempt recovery.
Live browser, GPU and RSI verification remain with the browser owner.

## M2-RELEASE-IF-001 r2

#344 keeps the invocation and terminal states and requires `ai4r.m2-release-check/2` for a new passing receipt. The poller still accepts v1 failed, cancelled and missing-evidence receipts for terminal custody. A v1 pass or unknown schema keeps the dispatch fence. Existing files and settled database history retain their original metadata.
