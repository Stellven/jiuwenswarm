# CPU weight repack

Build a repacked CPU layout for IQ2_XXS expert tensors in the owned llama.cpp checkout at
`9048bad8d6e3a0f9f1726e238e451181c7e02613`. The CPU backend repacks Q4_0, Q4_K, Q5_K, Q6_K, Q2_K, IQ4_NL, MXFP4 and Q8_0
weights into kernel-specific interleaved blocks that its gemv and gemm kernels read with wide loads. IQ2_XXS, the format of a
DeepSeek V4.1 Flash pack, has no such path, so a CPU expert lane runs the plain per-row dot. The component adds a gated
four-row layout, its kernels and a scalar reference, and leaves every other format and the plain dot untouched. A
repacked tensor is a heap copy, not a mapping, so the component carries a byte cap and falls back to the plain layout
tensor by tensor.

## Gate-unset behavior

When `LLAMA_CPU_REPACK_IQ2_XXS` is unset, use the stock path after one cached `getenv` check. Do zero component work beyond that
check: no allocation, no lock, no counter read or write, no extra log call. Emit zero lines with the `cpu_weight_repack:`
prefix, including at teardown. The `active`, `inactive (<reason>)` and `stats` markers are emitted only when the
gate is set. Keep the cached presence bit distinct from eligibility so a set but invalid value can still report a
reason. Any value other than the literal `1` leaves the feature off.

```cpp
static const char * gate = std::getenv("LLAMA_CPU_REPACK_IQ2_XXS");
static const bool enabled = gate != nullptr && std::strcmp(gate, "1") == 0;
if (!enabled) return;  // stock path: nothing else runs
```

## Scope

Allowed and protected paths are listed in [SOURCE-MAP.md](SOURCE-MAP.md) and enforced by the verifier. Prefer
additive, local hooks, a new file and an overload over editing a stock signature. The verifier reports likely
signature replacements in the stock files this capsule may edit as informational findings.

## Inputs

Read the task's source pin, owned checkout, `component_cc`, `constraints.engine_slice`, `contract_id`, target, grants and
budget. From the contract use the model and its tensor-type list, which tensors run on the CPU lane (`-cmoe`, tensor
overrides), the greedy stdout baseline and the shared capacity ledger with remaining host bytes. Preserve explicit
contract settings.

## Defaults

| Field | chosen_by_cc | Reason |
| --- | --- | --- |
| Format and layout | IQ2_XXS only. Begin with four rows and 4-byte chunks. Test 8-byte chunks as a different layout with a matching kernel | Stock has several row-group widths. Row divisibility alone cannot select a valid load width. |
| Eligibility | 2D or 3D tensor, `ne[1] % 4 == 0`, host buffer, F32 activations (`supports_op`), CPU feature present for the kernel | Same rules as the stock repack instances; anything else keeps the plain layout. |
| Requested cap when `LLAMA_CPU_REPACK_IQ2_XXS_MIB` is unset | 4096 MiB | Repacked tensors are heap copies; bound the experiment. |
| Effective cap | Minimum of the requested cap and ledger-admitted host bytes; bound capacity using MemAvailable and remaining cgroup bytes, with headroom as described in METHOD | The cap comes from admission, not from the request. A tensor that would exceed the remaining cap keeps the plain layout and counts in `fallback_tensors`. |
| Mapping | A repacked tensor is never mapped from the file | The repack buffer is allocated with `ggml_backend_buft_alloc_buffer` on the plain CPU buffer type; the loader maps only default buffer types. Charge the full tensor bytes to the ledger. |
| Self-check | On upload, unpack one sampled group of blocks per tensor and compare it with the plain bytes; count mismatches in `selfcheck_fail` | Catches a layout bug at load without reading the rest of the tensor twice. |
| Kernel parity | The scalar reference kernel must equal the plain `ggml_vec_dot_iq2_xxs_q8_K` result bit for bit on the same activations | Same arithmetic order per block, only a different memory layout. |

## Markers and counters

| Marker | Meaning |
| --- | --- |
| `cpu_weight_repack: active formats=<list> interleave=<n> cap_mib=<n>` | Once, at the first repacked tensor. `cap_mib` is the admitted cap. |
| `cpu_weight_repack: inactive (<reason>)` | Gate set but no tensor was repacked: no CPU feature, no eligible tensor, no capacity, buffer type absent. |
| `cpu_weight_repack: stats tensors=<n> bytes_in=<n> bytes_out=<n> fallback_tensors=<n> selfcheck_fail=<n>` | Once when the last repack buffer is released. `bytes_out` equals `bytes_in`, since the layout is a permutation of the same bytes. `selfcheck_fail` must be zero. |

## Build or revise

1. Confirm the checkout pin and inspect its current diff. Use [SOURCE-MAP.md](SOURCE-MAP.md) to trace `ggml_repack_get_optimal_repack_type`, the IQ4_NL repack loop and `make_block_iq4_nlx4`, and the `tensor_traits` template that binds a layout to its kernels. If an IQ2_XXS repack already exists in the owned tree, revise it in place.
2. Define `block_iq2_xxsx4` (four half scales, then the four rows' quantized bytes interleaved) and the pack and unpack functions in `ggml/src/ggml-cpu/repack-iq2-xxs.{h,cpp}`. Use the 4-byte IQ4_NL helper as a starting point. Verify every supported permutation against the independent unpacker.
3. Add the scalar reference gemv, gemm and the expert (`mul_mat_id`) entry in the same unit, reading the interleaved layout with Q8_K activations. The reference decodes with the same code as the plain dot. An architecture-specific kernel comes after the reference matches.
4. Register one `tensor_traits` instance and one branch in `ggml_repack_get_optimal_repack_type`, guarded by the cached gate, the CPU feature test and a previously admitted placement. With the gate unset the function returns null for IQ2_XXS exactly as stock.
5. Count tensors, bytes and fallbacks in `init_tensor` and `set_tensor`, run the sampled self-check there, and print the stats line when the live repack buffer count drops to zero. Never log per tensor.
6. Reserve at placement before allocating the backing buffer, and release the charge when its buffer is freed.

## Integration rules

- Freeze tensor placement and register the new unit in the configured target. CUDA_Host can outrank ordinary host RAM. Use matched --no-host where needed and check the actual buffer type. Recognize the shared zero-size support probe without relaxing live host and stride checks. Keep supports_op pure. Build with repack on and off, and execute the packed CPU lane.

- Acquire the shared grant before selecting and allocating the repack backing buffer. Include the whole allocation and padding and preserve plain mmap placement for rejected weights. Returning null from a late allocator can abort the load. If stock exposes no pre-placement grant, report the missing integration and use plain selection. Release lifetime charges after the final user.

- For ordinary 3D MUL_MAT derive the weight matrix from the broadcast batch indices and byte strides. For MUL_MAT_ID use the selected expert and preserve skipped IDs. Compare distinct nonzero matrices and multiple batch ratios with the stock dot, including ragged groups and multiple workers. Toy round trips establish only byte layout.

- On upload self-check failure restore the original bytes and plain traits as one transaction, release the debit and report the reason. Exercise an injected mismatch and failed tracking allocation. Check that fallback executes the plain operator before any packed interpretation.

Put optional, fallible work behind a no-throw boundary at its engine entry, including construction, helper calls, container growth and cleanup. Check null and status returns. Roll back partial state and charges, report the reason once and resume the stock path. Keep stock input errors observable. Inject failures at the component operation and verify continued stock output and usable state.

## Runtime pitfalls

- A repacked tensor cannot be mmapped. For a checkpoint larger than memory, repack only the experts the contract places on the CPU lane and budget their bytes; every other tensor stays mapped and plain.
- `ggml_repack_get_optimal_repack_type` is also called from `supports_op` for every operator while scheduling. It must stay cheap and must not log.
- The interleave is not a free choice: it fixes the kernel's load width. Keep one value per format and record it in the active line.
- A kernel that matches on aligned shapes can fail at a ragged expert group (`ne[1]` not a multiple of the row group). Test group boundaries, not only the full tile.
- Library INFO lines appear at `-lv 4`. Capture stderr at that verbosity and require the `cpu_weight_repack: active` line from the same run.
- Compare outputs within one configuration. Stock changes tokens between CPU and GPU placement.

[Samples](samples/) illustrate the gate, the INFO lines and the component's core arithmetic.
[Helpers](helpers/README.md) cover log checks, output comparison and a replay of the core logic.

## Done

Keep the candidate diff and the ordered checks in [METHOD.md](METHOD.md). The native `verify` result covers
static checks. Builder completion also requires a configured compile of every touched translation unit, runtime
marker evidence including the gate-unset silence arm, output parity, and the replay named in METHOD stage 1.
Kernel parity with the plain dot is established by a replay on real tensors, not by this verifier. A speed or benefit claim requires measurements on the target hardware under the same frozen workload.
If an obligation cannot be checked, report the evidence available and leave builder completion open.
