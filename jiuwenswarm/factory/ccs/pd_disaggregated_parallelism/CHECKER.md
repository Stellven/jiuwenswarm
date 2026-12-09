# Split-serving checks

The runner accepts a CC v2 stdin packet `{"capability":"…","inputs":{…}}`. Check `outputs.done` and retain the named findings. The receipt covers configuration and protocol replay. Independently inspect connector negotiation, byte ownership, cancellation and drain behavior on the owned candidate.

- `preflight` takes `config` and `gate`. The config has `prefill` and `decode` records with `node`, `arch: "sm_121"`, `replicas: 1`, a lowercase `model_sha256` and a `kv_format` ID. Set `transport` to `roce_host_staged` or `tcp`, `fallback_node` to one worker's node ID, and supply positive integer `max_inflight`, `timeout_ms`, `ttft_slo_ms` and `itl_slo_ms`.
- The gate records observed route selections as `{"env":"AI4R_PD_DISAGGREGATION","unset":"colocated","0":"colocated","1":"disaggregated","invalid":"colocated"}`.
- `check_patch` takes `checkout`, `diff_path`, exact task-pinned `allowed_paths` and `max_changed_lines`. Use the patch base checkout. The result includes applicability, changed path and line counts, and diff SHA-256.
- `verify` takes the preflight inputs and an ordered `events` array. Each event has `request` and `step`. Use independent request identities and cover successful decode, saturated backpressure, and each of the three fallback reasons. Finish with all credits released.

  | Step | Additional fields |
  | --- | --- |
  | offer | Prefill `node`, pinned `model_sha256` and `kv_format`, `bytes` and `sha256` from the sender |
  | backpressure | `action: "retry"` for a new request while all credits are in use |
  | receive | Decode `node` and exact `payload_hex` for the offered sample, up to 1 MiB. The runner computes length and SHA-256 |
  | ack | Decode `node` and verified `sha256` |
  | decode | Decode `node`, after acknowledgement |
  | fallback | Fallback `node`, `reason` (link_down, kv_timeout, kv_integrity), `kv: "recomputed"`, `emitted_tokens: false`, `completed: true`, and `elapsed_ms` for a timeout |

Check real transfer samples under the task's admitted Lab jobs. Require separate TTFT and ITL evidence against the same colocated baseline and the pinned SLOs. Review actual aborted and completed requests for duplicate output and leaked credits.
