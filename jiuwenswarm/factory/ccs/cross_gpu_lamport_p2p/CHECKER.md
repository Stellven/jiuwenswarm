# Cross-GPU Lamport P2P checks

Each capability takes a CC v2 stdin packet `{"capability":"…","inputs":{…}}`. Require `outputs.done` and inspect the named findings. These tools check submitted configuration, patch scope and trace consistency. Use actual device/link and correctness receipts for deployment and performance acceptance.

- `preflight` takes `config`. Example:

  ```json
  {"nodes":["waterloo","toronto"],"arch":"sm_121","nic":"ConnectX-7","transport":"roce_host_staged","capacity":2,"mode":"spsc","pdl":true}
  ```

- `check_patch` takes `checkout`, `diff_path`, exact task-pinned `allowed_paths` and `max_changed_lines`. Run it against the patch base using the task's approved scope. The runner checks applicability, text changes, path limits and the diff digest.
- `verify` takes `config`, `gate`, `launch`, `trace` and, for `mode=all_reduce`, `reductions`. The gate is `{"env":"AI4R_CROSS_GPU_LAMPORT_P2P","unset":"stock","0":"stock","1":"lamport","invalid":"stock"}` with values derived from observed dispatch.
- Use `launch: null` when PDL is disabled. For an enabled trial supply `attribute: "cudaLaunchAttributeProgrammaticStreamSerialization"`, `serialization_allowed: true`, and `producer` and `consumer` records with matching string `device` and `stream` IDs. The producer records `signal: "cudaTriggerProgrammaticLaunchCompletion"`. The consumer records `wait: "cudaGridDependencySynchronize"` and ordered integer `wait_seq` and `dependent_read_seq`.
- Every event has `lane` (producer rank), `rank`, `step`, `epoch`, `slot = epoch % capacity` and `order`. Use an ordered trace starting at epoch zero for both lanes. Interleave events from the two lanes and from different slots freely while preserving these dependencies.

  | Step | Rank | Order | Additional evidence |
  | --- | --- | --- | --- |
  | reserve | producer | acquire | `flag_epoch` is null on first use or the reclaimed epoch |
  | write | producer | none | |
  | publish | producer | release | `transport_complete: true` |
  | observe | consumer | acquire | `flag_epoch` equals the published epoch |
  | read | consumer | none | |
  | reclaim | consumer | release | |

- Drain both lanes after each has wrapped. For all-reduce supply an ordered `{epoch,inputs,outputs}` row per completed epoch with two equal-sized integer vectors in each of `inputs` and `outputs`, in rank order.

Independently review atomics for lock-free support and scope, release/acquire pairing, DMA completion and CUDA stream synchronization. Inspect the launch configuration in source and confirm timeout and stock-path behavior during peer failure. Keep these source and hardware checks with the corresponding candidate digest.
