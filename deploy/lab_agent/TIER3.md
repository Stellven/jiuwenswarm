# Bluezone finalist profiling

Tier 3 is optional. Scored deliveries run with their existing benchmark pins. The Manager sends a
separate diagnostic request after the comparison settles. A diagnostic measures one previously tested
GPU, uses the same launch, workload and model, and contributes no throughput row or baseline.
The integrated GUI path also saves the winner source and leaderboard before taking a fresh GPU lease.

## Request a profile

In Cockpit, enable continuous mode on Bluezone and choose **GPU diagnostics after scoring**.
For the formal path, set the following inputs on `scheduler.dispatch_cdr_matrix.prepare_dispatch`.

| Input | Meaning |
| --- | --- |
| `kernel_profile: true` | Shorthand for `profile_tier: auto` |
| `profile_tier` | `off` by default, `tier3a` for timing, `auto` to try counters when supported, `tier3b` to require winner counters |
| `finalists` | 1 or 3 eligible candidates, with counters restricted to the winner |
| `strict` | Fail the diagnostic when its requested evidence is incomplete. The scored delivery and leaderboard are immutable. |

The exporter seals the normalized `profiling` object inside the comparison plan. Disabled plans keep
their original bytes. Supply one v2 delivery request ID for every non-stock combo. With Factory
authentication, call `LabManager.profile_wave(handoff, requests)` or POST the following JSON to
`/v1/kernel-profiles` on the multi-target Manager. Use the entire original handoff in the first field.

```python
handoff = json.loads((bundle / "wave-handoff.json").read_bytes())
body = {"wave_handoff": handoff, "requests": delivery_ids_by_combo}
```

Register after submitting all deliveries. The Manager persists the bindings while waiting, re-evaluates
the whole set on report collection and orders admitted candidates by the original decode rate.
A repeated call returns the same requests and, once reported, the attachment references and summaries.
Use the original Manager transport to read the returned file. Keep the independent `context` for
`profiler.roofline_kernel_profiler.profile_decode` as `profile_context` and the verified document
as `kernel_profile`. The existing `measured_tok_s` always comes from the uninstrumented pass.

Formal support is limited to compiled native Bluezone candidates with matching candidate IDs, one
deterministic pinned `decode` request, a resolved single-GPU UUID and a verified runtime receipt.
Quality-gated candidates require affirmative quality evidence. A missing or incompatible pin blocks the
diagnostic. Republish a new package for a changed benchmark digest. Never rewrite an existing package.
Stage 1 and the legacy `nsys_profile` API keep their existing restrictions.

## Worker setup

Set the paths for the Agent and GUI worker in their own service environments. Use trusted absolute
executable paths for `FACTORY_LAB_NSYS_BIN` and, optionally, `FACTORY_LAB_NCU_BIN`. With no override,
the worker searches its PATH. Keep `FACTORY_GPU_LOCK_DIR` shared by workers on the host. The GUI binds
only the versioned Nsight distribution read-only and uses the existing isolated GPU devices and temporary
filesystem. No extra capabilities are granted. The authenticated health endpoint advertises tool presence
and an access hint when the worker is configured for Bluezone. Health checks never submit GPU work.

Tested with Nsight Systems 2026.5.2 and Nsight Compute 2026.4.1. The principal must already have GPU
performance counter access. Keep the host's existing policy. Ask its administrator for a scoped test
allocation if the probe returns [ERR_NVGPUCTRPERM](https://developer.nvidia.com/ERR_NVGPUCTRPERM).

- Timing uses CUDA and NVTX tracing with graph node expansion, then reads an immutable SQLite export.
  The first-to-last streamed token interval excludes prefill and estimates the decode window. The
  trace has a separate eight-token warmup. Diagnostic output is capped at 33 generated tokens.
  Kernel percentages use wall time and may overlap. `launches_per_tok` counts host API calls,
  `kernels_per_tok` counts GPU events. `launch_overhead_ms` counts the union of launch API intervals
  outside traced GPU activity. This is an attribution proxy. Other gaps and sync calls are reported
  separately. Without Nsight Systems, a binary supporting `LLAMA_CUDA_OP_PROFILE` can supply
  operator timings only.
- A counter-capable build needs a single, non-nested NVTX push/pop pair named `factory_decode_step`
  around every synchronized single-token generation step, including warmup. The optional
  [C++ helper](nvtx_decode_step.hpp) uses NVTX3 headers. Construct
  `factory_lab::DecodeStep marker(is_single_token_generation);` at the start of the step and
  finish the GPU work before it leaves scope. Exclude prefill, server startup and sampling.
  Build and seal the instrumentable executable before scoring. The marker activates only in
  counter diagnostics with `FACTORY_PROFILE_DECODE_MARKERS=1`.
- The timeline must show one complete marker per decode step with a representative kernel count.
  The [Nsight Compute CLI](https://docs.nvidia.com/nsight-compute/NsightComputeCli/) selects one
  interior ordinal using `--range-filter`. Application-range replay measures DRAM read/write bytes
  and duration together. A separate kernel replay collects the floating-point instruction counts
  unsupported in range replay. Both invocations reproduce the original generated tokens. The second
  must match the selected step's entire multiset of demangled symbols. An incompatible replay,
  timeout or incomplete step leaves the intensity uncalibrated. The [replay guide](https://docs.nvidia.com/nsight-compute/ProfilingGuide/)
  describes the limitations of these measurement modes.
- For FP32-only work, configure the approved card-specific `FACTORY_LAB_FP32_PEAK_TFLOPS`. The
  arithmetic convention counts adds, multiplies and twice each FMA. The bandwidth is total DRAM
  bytes divided by the same step's nanoseconds in decimal GB/s. The ridge is the configured FP32
  peak divided by 736 GB/s. Missing peaks, mixed precision or Tensor Core instructions retain
  observed traffic when available and leave `I/I*` null. A calibrated point changes only the
  matched decode coordinate. TTFT remains modeled.

The [artifact schema](../../jiuwenswarm/factory/schemas/kernel-profile-1.schema.json) is shared by
the Agent, GUI and analyzer. Raw traces and profiler logs stay in temporary storage. GUI output is
`lab/<candidate_id>/kernel-profile.json`. The next iteration verifies its winner, digest, workload,
GPU, model, launch and token prefix before passing the five most expensive kernels to the planner.
