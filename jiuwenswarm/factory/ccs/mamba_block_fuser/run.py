#!/usr/bin/env python3
"""Native source tools for the Whole-block Mamba2 SSM builder."""

from jiuwenswarm.factory.cc_mimo_tools import run_opt_in_builder

HOOKS = (
    'build_mamba2_layer',
    'build_conv_state_store',
    'GGML_OP_SSM_CONV',
    'GGML_OP_SSM_SCAN',
    'ggml_cuda_try_ssm_scan_cache_fusion',
    'GGML_GLU_OP_SWIGLU',
)

if __name__ == '__main__':
    run_opt_in_builder(HOOKS, 'LLAMA_MAMBA_BLOCK_FUSE', 'mamba_block_fuse')
