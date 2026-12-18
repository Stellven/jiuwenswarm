# Bluezone CUDA decode source map

Start in ggml/src/ggml-cuda/ggml-cuda.cu for operation and fusion dispatch. Find MMVF and MMVQ in mmvf.cu and mmvq.cu, Q8_1 activation packing in quantize.cu, normalization in norm.cu, and Granite grouped expert work in granite-moe-fuse.cu. Use common/speculative.cpp and src/llama-context.cpp for proposal and verification state. Resolve exact symbols in the owned checkout before editing.

For speculative decode, trace the generation guard and draft preparation in `tools/server/server-context.cpp` to the selected drafter in `common/speculative.cpp`. Each candidate owns only the sites assigned by its task. Preserve prompt processing, sampling order, acceptance and rollback. Cite the caller even when only the drafter changes.

The root `factory-bluezone-runtime.json` records the candidate's opt-in switch and any bounded self-speculation settings. Pair it with the guarded source delta in each independent checkout. Check the exact paths against `SOURCE_PATHS` in the bound runner and verify the delta against the pinned parent through Source Workbench. The paired Lab checks the resulting runtime and tokens.
