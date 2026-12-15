#!/usr/bin/env python3
"""Source discovery and static checks for Bluezone CUDA decode changes."""
from jiuwenswarm.factory.cc_mimo_tools import run_opt_in_builder

HOOKS = (
    'ggml_cuda_op_mul_mat_vec_q', 'mul_mat_vec_q', 'mul_mat_vec_f',
    'ggml_cuda_mul_mat_id', 'quantize_q8_1', 'rms_norm_f32', 'topk_moe_cuda',
    'granite_moe', 'GGML_OP_SSM_SCAN', 'cudaGraphLaunch', 'LLAMA_M6_MAMBA_SPEC',
)
SOURCE_PATHS = (
    'ggml/src/ggml-cuda/*', 'ggml/include/ggml.h', 'ggml/src/ggml.c',
    'src/llama-context.cpp', 'src/llama-cparams.h', 'src/llama-model.cpp',
    'src/models/granite*', 'common/speculative*', 'tools/server/server-context.cpp',
    'factory-bluezone-runtime.json',
)

if __name__ == '__main__':
    run_opt_in_builder(HOOKS, 'LLAMA_BLUEZONE_CUDA_DECODE', 'bluezone_cuda_decode',
                       allowed_paths=SOURCE_PATHS)
