"""Tests for baseline Roofline Kernel Profiler and Draft-Model Speculative Decode CCv2 capsules."""
from __future__ import annotations

import json
from pathlib import Path

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory import plan_catalog

GRANTS = ["workspace.read", "process.exec"]


def test_roofline_kernel_profiler_cc_seals_and_classifies_q2k_launch_overhead(tmp_path):
    root = plan_catalog.CCS / "roofline_kernel_profiler"
    decl = load(root / "cc.yaml")
    assert decl["id"] == "profiler.roofline_kernel_profiler"
    assert decl["version"] == "1.0.0"

    host = Host(tmp_path / "ccstore", session_grants=GRANTS)
    release = host.seal(root)
    sealed_decl, bundle = Host.verified_release(host.store, release)
    roles = read_audience_roles(sealed_decl, bundle)
    assert roles["agent_contract"]["runtime"] == "openjiuwen.deep_agent"
    assert roles["capabilities"]["profile_decode"]["for"] == "actor"
    assert roles["capabilities"]["verify"]["for"] == "checker"

    out_file = tmp_path / "roofline-profile.json"
    res = host.call(release, "profile_decode", {
        "target_profile": "bluezone-sm89",
        "measured_tok_s": 457.72,
        "active_bytes_gb": 0.48,
        "arithmetic_intensity_ratio": 0.45,
        "out_path": str(out_file),
    })
    assert "outputs" in res
    prof = res["outputs"]["profile"]
    recs = res["outputs"]["recommended_ccs"]
    assert prof["peak_bw_gb_s"] == 736.0
    assert prof["bottleneck_class"] == "launch_overhead"
    assert prof["launch_overhead_ms"] > 1.0
    assert "runtime.build_draft_spec_decode" in recs
    assert out_file.exists() and json.loads(out_file.read_text())["profile"]["bottleneck_class"] == "launch_overhead"

    chk = host.call(release, "verify", {"profile": prof, "recommended_ccs": recs})
    assert "outputs" in chk
    assert chk["outputs"]["done"] is True


def test_draft_spec_decode_cc_enforces_mamba_rollback_and_vram_bounds(tmp_path):
    root = plan_catalog.CCS / "draft_spec_decode"
    decl = load(root / "cc.yaml")
    assert decl["id"] == "runtime.build_draft_spec_decode"
    assert decl["version"] == "1.0.0"

    host = Host(tmp_path / "ccstore", session_grants=GRANTS)
    release = host.seal(root)
    sealed_decl, bundle = Host.verified_release(host.store, release)
    roles = read_audience_roles(sealed_decl, bundle)
    assert roles["capabilities"]["plan_draft_spec"]["for"] == "actor"
    assert roles["capabilities"]["verify"]["for"] == "checker"

    # Must reject if C:mamba_rollback is absent
    bad = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "/models/granite-draft.gguf",
        "compute_traits": [],
        "target_vram_mib": 3209,
        "draft_vram_mib": 650,
    })
    assert "outputs" in bad
    assert bad["outputs"]["admissible"] is False
    assert "C:mamba_rollback" in bad["outputs"]["reason"]

    # Must admit when C:mamba_rollback is present and VRAM fits
    good = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "/models/granite-draft.gguf",
        "compute_traits": ["C:mamba_rollback"],
        "target_vram_mib": 3209,
        "draft_vram_mib": 650,
        "draft_max": 5,
    })
    assert "outputs" in good
    assert good["outputs"]["admissible"] is True
    opt = good["outputs"]["runtime_option"]
    assert opt["env_flags"]["LLAMA_M6_MAMBA_SPEC"] == "1"

    chk = host.call(release, "verify", {
        "compute_traits": ["C:mamba_rollback"],
        "runtime_option": opt,
        "total_vram_mib": 3859,
        "target_profile": "bluezone-sm89",
    })
    assert "outputs" in chk
    assert chk["outputs"]["done"] is True
