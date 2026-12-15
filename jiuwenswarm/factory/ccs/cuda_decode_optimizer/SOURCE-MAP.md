# Bluezone CUDA decode source map

Start in ggml/src/ggml-cuda/ggml-cuda.cu for operation and fusion dispatch. Find MMVF and MMVQ in mmvf.cu and mmvq.cu, Q8_1 activation packing in quantize.cu, normalization in norm.cu, and Granite grouped expert work in granite-moe-fuse.cu. Use common/speculative.cpp and src/llama-context.cpp for proposal and verification state. Resolve exact symbols in the owned checkout before editing.
