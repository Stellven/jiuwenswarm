#!/usr/bin/env python3
"""Native source tools for the Mamba2 speculative rollback builder."""

from jiuwenswarm.factory.cc_mimo_tools import run_opt_in_builder

HOOKS = (
    'COMMON_SPECULATIVE_TYPE_NGRAM_CACHE',
    'n_rs_seq',
    'llama_n_rs_seq',
    'build_conv_state_store',
    'llama_memory_seq_rm',
    'n_rollback',
)

if __name__ == '__main__':
    run_opt_in_builder(HOOKS, 'LLAMA_M6_MAMBA_SPEC', 'm6_mamba_spec')
