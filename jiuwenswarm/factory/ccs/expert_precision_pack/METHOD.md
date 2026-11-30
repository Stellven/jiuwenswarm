# Verification method

The tool returns a verified receipt and an artifact (the pack). It writes no engine code. The engine side that runs
the pack is the builder capsule `weights.build_expert_precision_bank`; this tool only fixes the file format that
builder reads.

| Order | Stage | Check |
| --- | --- | --- |
| 1 | fixture | Run `python -B -m unittest discover -s tests -v` from the capsule. The suite generates a tiny GGUF with gguf-py (three layers, eight experts, Q4_0 cold, Q8_0 hot, one per-expert scale tensor) and exercises the planner, the writer and the verifier: exact byte budget, tight budget, zero budget and `enabled=false` giving the stock pack byte for byte, a split output, a hot bank taken from a donor and from a stand-in quantizer, and four corruptions (a changed cold byte, a duplicated map row, a changed non-expert tensor, an overrun budget). Without numpy and gguf-py the planner tests still run and the pack tests skip. |
| 2 | native CC execution | Call `plan`, `pack` and `verify` with the CC v2 host. `plan` reads GGUF headers only. `pack` returns `done`, the checks, the plan and the files. `verify` re-reads the pack and the source and recomputes every check from bytes. |
| 3 | runtime acceptance | Load the pack with an engine that carries the builder capsule (`LLAMA_EXPERT_PRECISION_BANKS=1`), and with a stock engine and the stock pack. See the builder's METHOD. A stock engine must reject a banked pack (the loader finds no `blk.N.ffn_up_exps.weight`), which is why the metadata key `expert_precision.version` exists. |
| 4 | hardware measurement | Quality (perplexity or the contract's task score) and decode speed of the banked pack against the stock pack and against a uniform pack of the same size, same frozen workload. Report null and negative results as measured. |

## Pack format (version 1)

A layer with no hot expert keeps the stock tensor names and bytes. A banked layer replaces each expert tensor
`blk.N.ffn_<up|gate|down|gate_up>_exps.<weight|scale|input_scale|bias>` by two tensors with `_hot` or `_cold` after
`_exps`, and adds `blk.N.expert_bank_map.weight`, an `I32` tensor of ggml shape `[2, n_expert]` whose row `e` is
`(bank, slot)` with bank 0 cold and bank 1 hot. Slots ascend with the expert id inside each bank, so the map is
reproducible from the hot set alone and consecutive experts stay consecutive on disk.

- Only `weight` tensors change type. The cold bank keeps the stock type and the stock bytes. `scale`, `input_scale`
  and `bias` tensors are split with their stock type (the NVFP4 per-expert scales at `llama-model.cpp:1897` are
  `{n_expert}` tensors and must follow their experts).
- Each bank tensor carries `zero_slots` all-zero expert slabs after its real experts, so its last dimension is
  `n_bank + zero_slots`. All-zero bytes decode to zero in every type on the ladder (their scales are zero).
  The engine points the slot of a token that selects an expert of the other bank at a zero slot, because
  `GGML_OP_MUL_MAT_ID` skips an id of -1 on the CPU backend only (`ggml-cpu.c:1672`, `ggml.c:3401`) while the CUDA
  kernels index the matrix with the id (`mmvq.cu:668`, `mmvq.cu:948`); the commit that added the -1 rule excluded
  CUDA. The MoE cache already works this way: `llama-moe-cache.cpp:451` keeps `n_zero` zero slots plus one slot of
  padding because CUDA MMQ can read past the last expert, and `llama-moe-cache.cpp:185` uses a zero slot at most
  once per token. The default `zero_slots` is `expert_used_count + 1`, the same rule.
- Metadata: `expert_precision.version` (u32, 1), `expert_precision.hot_type` (string), `expert_precision.zero_slots`
  (u32), `expert_precision.banked_layers` and `expert_precision.hot_count` (u32 arrays, same order). The loader
  needs nothing else; the per-layer counts come from the map and the tensor shapes.
- A stock-format fallback: `enabled=false`, a profile that funds no hot expert, or a budget of zero all write the
  stock files unchanged under their own names, with no `expert_precision.*` key. `verify` checks that by hash.

## Planner

A pure function of the routing counts, the tensor shapes and types read from the headers, the hot type and the
extra-byte budget. Score is the count times an optional per-layer weight. Experts are taken by score, ties by
(layer, expert id), while the extra bytes fit: `hot - cold` per expert, and on the first hot expert of a layer
its map plus its zero slots (`zero_slots * (cold + hot)` bytes of one expert across the layer's tensors). Layers
that end with fewer than `min_hot_per_layer` hot experts are left stock and the plan is recomputed. A layer whose
rows do not hold a whole number of hot-type blocks is skipped (IQ4_XS, Q4_K and the other K and I types need
256 values per block, MXFP4 32, NVFP4 64).

The budget is extra bytes over the stock expert tensors, not a total. The cold bank cannot go below the stock type
(it is a byte copy), so a budget of zero cannot fund a hot expert. A routing profile says which experts are used,
not which are sensitive to quantization: the layer-level study `[2610.20826]` in the weight pack compiler brief
found no gain over random allocation near 4 bpw. Treat the score as a policy, supply `layer_weights` from a
measured sensitivity when one exists, and make the claim only from the measurement in stage 4.

## Where the hot bytes come from

IQ2_XXS weights cannot be re-encoded at higher precision: the information is gone. The tool takes the hot slabs from
one of two real sources and never from the stock pack.

1. `hot_donor`: a second GGUF of the same model whose expert tensors already have the hot type (for example another
   quantization of the same checkpoint). The slabs are copied byte for byte; the verifier recomputes the equality.
2. `hot_source` and `llama_quantize`: a higher-precision GGUF (F16, BF16 or F32). The tool writes an intermediate
   GGUF holding only the hot experts of each banked weight tensor, runs the stock
   `llama-quantize --tensor-type 'ffn_.*_exps.weight=<hot type>' intermediate out Q8_0`, and copies the result in.
   The command line is returned in the receipt. At this revision the route is exercised with a stand-in quantizer
   only; running it against a real `llama-quantize` is part of runtime acceptance. `llama-quantize` refuses IQ2_XXS
   without an importance matrix (`llama-quant.cpp:933`), none of the hot types needs one.

For Muse Spark Open no higher-precision pack is on the Spark (the checkpoint is 816B parameters), so a donor of the
same model at 4 to 5 bits is the practical source.

## Muse Spark Open, read from the GGUF headers

Read with `helpers/gguf_header.py` from the six shards of the UD-IQ2_XXS pack, headers only, nothing loaded:

| Fact | Value |
| --- | --- |
| Architecture | `muse-spark`, 62 blocks, all of them MoE (no dense or shared-expert FFN tensors) |
| Experts | `expert_count` 256, `expert_used_count` 8, gating function 2, weights normalized |
| Expert shapes | `ffn_up_exps` and `ffn_gate_exps` `[4096, 4096, 256]`, `ffn_down_exps` `[4096, 4096, 256]` (ggml order; `moe_latent_size` 4096 and `expert_feed_forward_length` 4096; `muse-spark.cpp:73` creates them with `{n_embd_moe, n_ff_exp, n_expert}`) |
| Expert types | `iq2_xxs` for all 186 expert tensors, no per-layer variation |
| Expert bytes | 4.125 MiB per matrix, 12.375 MiB per expert (three matrices), 3168 MiB per layer, 191.81 GiB over 62 layers |
| Other tensors | 1429 tensors in all: f32 (807), q8_0 (310), q6_k (125), q4_k (1); no `*_exps.scale` tensors |
| File | 6 shards, shard 1 holds metadata only (13 MB), `general.file_type` 19 |
| Quantization | `quantize.imatrix.file` set, 682 entries, 9840 chunks |

Per expert, the three matrices hold 50,331,648 weights. Bytes per expert and the extra over IQ2_XXS:

| Type | bits per weight | MiB per expert | extra MiB |
| --- | --- | --- | --- |
| iq2_xxs (cold, stock) | 2.0625 | 12.375 | 0 |
| iq3_xxs | 3.0625 | 18.375 | 6.0 |
| iq4_xs | 4.25 | 25.5 | 13.125 |
| mxfp4 | 4.25 | 25.5 | 13.125 |
| q4_k | 4.5 | 27.0 | 14.625 |
| nvfp4 | 4.5 | 27.0 | 14.625 |
| q5_k | 5.5 | 33.0 | 20.625 |
| q6_k | 6.5625 | 39.375 | 27.0 |

Zero slots are not free at this slab size. At the default nine slots, banking all 62 layers at IQ4_XS costs
62 x 9 x (12.375 + 25.5) MiB = 20.6 GiB before the first hot expert pays for itself; at two slots (one zero slot and
one pad slot) 4.6 GiB. A layer breaks even on its zero slots at about 26 hot experts, which is why the planner has
`min_hot_per_layer`. A 16 GiB extra budget at two slots funds about 890 of the 15,872 experts (5.6 percent) at
IQ4_XS. These are arithmetic from the table, not measurements. Whether MMQ tolerates one zero slot repeated within a
token (which would make two slots enough) is not established at this pin; see the builder's METHOD.

Muse does not fit in the Spark's memory at any ladder rung (the research brief's estimate, confirmed by the 191.81
GiB of expert bytes against 128 GB), so the cold bank is the mmap-streamed part and the hot bank is what the budget
can keep resident. DeepSeek V4.1 Flash is handled by the same code; read its expert tensor types with the header
reader first and do not assume them.

## FP4-family types at the pin

`GGML_TYPE_MXFP4` (39, 32 values and 17 bytes per block) and `GGML_TYPE_NVFP4` (40, 64 values and 36 bytes per
block, four UE4M3 sub-block scales) exist at b12493 (`ggml.h:258`, `ggml-common.h:218`, `ggml-common.h:226`).
`llama-quantize` can write both through `--tensor-type name=mxfp4` or `=nvfp4` (`quantize.cpp:305`, `quantize.cpp:317`
resolve the name from the type traits, `ggml.c:767`, `ggml.c:8037`); the only FP4 ftype in the quantizer is
`MXFP4_MOE` (`llama-quant.cpp:598`), and `LLAMA_FTYPE_MOSTLY_NVFP4` (`llama.h:158`) is not mapped by `llama-quant.cpp`.
CUDA `mul_mat_id` accepts both: they are in the `supports_op` list (`ggml-cuda.cu:6324`), in the MMQ list
(`mmq.cu:427`) and in the MMVQ batch table (`mmvq.cu:281`, where every NVIDIA architecture at Ada or newer returns
`MMVQ_MAX_BATCH_SIZE`, defined 8 at `mmvq.cuh:3`). On a Blackwell device compiled for it (`121a-real` in
`ggml-cuda/CMakeLists.txt:68`, `GGML_CUDA_CC_DGX_SPARK` 1210 at `common.cuh:62`) MMQ defaults to the native FP4 tensor
core path with 4-bit activations (`mmq.cu:127`, `blackwell_mma_available` at `common.cuh:397`). Two consequences: the
activations are also quantized to FP4 there, which is a numerics difference from IQ4_XS or Q4_K that the quality
measurement must include, and neither FP4 type is in the few-row MMQ list (`mmq-few.cu:29`), which on the Spark is
tuned for IQ4_XS and IQ4_NL from 8 columns and for the other listed types from 2 (`mmq-few.cu:891`). Whether the FP4
path is faster on GB10 is not measured here.

## Research folded in

Source file: the weight pack compiler brief (`weight_pack_compiler.md`, layer-level, on the Spark). Its relevant
conclusions: defer per-expert precision and runtime multi-copy selection (this capsule pair is that deferral taken
up); keep hotness as a baseline policy, not an established quality gain; routing counts need not predict sensitivity.

Pages opened for this capsule:

- Mixture Compressor for MoE LLMs (`https://arxiv.org/abs/2410.06270`): assigns each expert its own bit-width by solving
  a linear program over activation reconstruction error, routing scores and activation frequency; reports 2.54 bits
  with 3.8 percent average accuracy loss. Supports per-expert bit-widths and shows the objective includes more than
  frequency; its kernels are not llama.cpp's.
- ik_llama.cpp README (`https://github.com/ikawrakow/ik_llama.cpp/blob/main/README.md`): custom quantization mixes by
  regular expression and tensor overrides for placement; the page documents no option below the tensor, so the
  granularity stays per stacked tensor (per layer) as in stock.
- ktransformers README (`https://github.com/kvcache-ai/ktransformers/blob/main/README.md`): lists heterogeneous expert
  placement (hot experts on GPU, cold on CPU) and CPU INT4/INT8 with GPU GPTQ formats; it does not say that precision
  differs by expert, so placement by hotness is established there and per-expert precision is not.

## Gates

Pass when all of these hold:

- `pack` returns `done: true` and every check passes: `map_covers_every_expert_once`, `bank_sizes_match_map`,
  `cold_bank_matches_stock`, `hot_bank_type_and_source`, `non_expert_identical`, `budget_respected`.
- The map of every banked layer names each expert exactly once, bank slots are `0..n-1` once each, and each bank
  tensor has `n_bank + zero_slots` slabs whose last `zero_slots` are all zero bytes.
- `extra_bytes` in the receipt is at most `budget_extra_bytes`, measured from the written tensors, not from the plan.
- Every non-expert tensor, and every tensor of an unbanked layer, has the same name, shape, type and sha256 as in the
  stock pack, and the pack has no other tensor.
- With `enabled=false`, a budget that funds no hot expert, or no `expert_precision.version` key, the output files have
  the same sha256 as the stock files and carry no `expert_precision.*` key.
- Hot slabs equal the donor's slabs when a donor is given; with a quantizer the receipt carries its command line.

Fail when any of these hold:

- A map that omits or repeats an expert, a bank slot out of range or repeated, or a bank whose size differs from the map.
- A changed cold slab, a changed non-expert tensor, a missing or extra tensor, or a bank type other than the stock
  type (cold) or `hot_type` (hot weights).
- A budget exceeded by the written bytes, or a plan that counts the map and zero slots as free.
- A hot slab taken from the stock IQ2_XXS pack, or re-quantized from it, presented as a precision gain.
- A quality or speed claim from the receipt, the plan or the pack size alone.
- A stock-format fallback that differs from the stock files by one byte.
