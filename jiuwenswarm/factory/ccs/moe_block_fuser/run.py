#!/usr/bin/env python3
"""Native source tools for the Whole-block MoE FFN builder."""

from jiuwenswarm.factory.cc_mimo_tools import run_opt_in_builder

HOOKS = (
    'build_moe_ffn',
    'ggml_cuda_can_fuse',
    'GGML_OP_RMS_NORM',
    'GGML_OP_ARGSORT',
    'GGML_OP_MUL_MAT_ID',
    'GGML_GLU_OP_SWIGLU',
    'ggml_cuda_match_moe_weighted_reduction',
)

if __name__ == '__main__':
    run_opt_in_builder(HOOKS, 'LLAMA_MOE_BLOCK_FUSE', 'moe_block_fuse')
