"""Tests for the full Bluezone Granite CC roster profile (#253)."""
from __future__ import annotations

from pathlib import Path
import yaml

from jiuwenswarm.factory import cc_roster

CCS_DIR = Path(__file__).resolve().parents[2] / "jiuwenswarm" / "factory" / "ccs"


def test_bluezone_granite_all_profile_admits_all_bigjump_and_active_ccs():
    assert "bluezone_granite_all" in cc_roster.list_profiles()
    ids = set(cc_roster.profile_cc_ids("bluezone_granite_all"))
    required = {
        "backend.build_moe_block_fuser",
        "backend.build_mamba_block_fuser",
        "runtime.build_mamba_spec_rollback",
        "backend.build_between_kernel_fuser",
        "backend.build_quantized_matmul_kernel",
        "backend.build_cuda_graph_pipeline",
        "decode.build_speculative_decoder",
        "engine.build_speculative_verify",
        "memory.build_sequence_kv_cache",
        "memory.build_prefix_state_cache",
        "memory.build_workspace_allocator",
        "serving.pd_disaggregated_parallelism",
        "weights.build_weight_pack_compiler",
        "factory.node_check",
    }
    assert required <= ids
    assert len(ids) >= 50


def test_every_bluezone_roster_cc_resolves_to_real_cc_yaml():
    on_disk = {
        str(yaml.safe_load(p.read_text(encoding="utf-8")).get("id"))
        for p in CCS_DIR.glob("*/cc.yaml")
    }
    ids = set(cc_roster.profile_cc_ids("bluezone_granite_all"))
    missing = ids - on_disk
    assert not missing, f"Roster references non-existent CCs: {sorted(missing)}"
    assert not cc_roster.is_default_allowed("factory.methodology_ab", profile="bluezone_granite_all")
