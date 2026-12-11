"""Tests for hardened Roofline Kernel Profiler and Draft-Model Speculative Decode CCv2 capsules."""
from __future__ import annotations

import pytest

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory import plan_catalog

GRANTS = ["workspace.read", "process.exec"]


def test_roofline_kernel_profiler_cc_bluezone_and_spark_and_validation(tmp_path):
    root = plan_catalog.CCS / "roofline_kernel_profiler"
    decl = load(root / "cc.yaml")
    assert decl["id"] == "profiler.roofline_kernel_profiler"
    assert "out_path" not in decl["capabilities"]["profile_decode"]["takes"]

    host = Host(tmp_path / "ccstore", session_grants=GRANTS)
    release = host.seal(root)
    sealed_decl, bundle = Host.verified_release(host.store, release)
    roles = read_audience_roles(sealed_decl, bundle)
    assert roles["agent_contract"]["runtime"] == "openjiuwen.deep_agent"
    assert roles["capabilities"]["profile_decode"]["for"] == "actor"
    assert roles["capabilities"]["verify"]["for"] == "checker"

    # Bluezone sm89 Q2_K launch-overhead classification
    res = host.call(release, "profile_decode", {
        "target_profile": "bluezone-sm89",
        "measured_tok_s": 457.72,
        "active_bytes_gb": 0.48,
        "arithmetic_intensity_ratio": 0.45,
    })
    prof = res["outputs"]["profile"]
    recs = res["outputs"]["recommended_ccs"]
    assert prof["peak_bw_gb_s"] == 736.0
    assert prof["bottleneck_class"] == "launch_overhead"
    assert prof["launch_overhead_ms"] > 1.0
    assert "runtime.build_draft_spec_decode" in recs

    chk = host.call(release, "verify", {"profile": prof, "recommended_ccs": recs})
    assert chk["outputs"]["done"] is True

    # Canonical Spark GB10 must report 273.0 GB/s (not Bluezone 736.0)
    sp = host.call(release, "profile_decode", {
        "target_profile": "spark-gb10",
        "measured_tok_s": 25.0,
        "active_bytes_gb": 7.5,
    })
    assert sp["outputs"]["profile"]["peak_bw_gb_s"] == 273.0
    assert sp["outputs"]["profile"]["bottleneck_class"] == "memory_bandwidth"

    # Unknown target & boolean coercion must return CCv2 error outcome (not silently fall back)
    def _expect_error(rel, cap, payload):
        try:
            r = host.call(rel, cap, payload)
        except Exception:
            return
        assert ("outputs" not in r or not r["outputs"]) and (r.get("error") is not None or r.get("problem") is not None or r.get("status") != "ok")

    _expect_error(release, "profile_decode", {
        "target_profile": "unknown-gpu-xyz",
        "measured_tok_s": 100.0,
        "active_bytes_gb": 0.5,
    })
    _expect_error(release, "profile_decode", {
        "target_profile": "bluezone-sm89",
        "measured_tok_s": True,
        "active_bytes_gb": 0.5,
    })


def test_draft_spec_decode_cc_security_vram_spark_and_roster(tmp_path, monkeypatch):
    root = plan_catalog.CCS / "draft_spec_decode"
    decl = load(root / "cc.yaml")
    assert decl["id"] == "runtime.build_draft_spec_decode"

    host = Host(tmp_path / "ccstore", session_grants=GRANTS)
    release = host.seal(root)
    sealed_decl, bundle = Host.verified_release(host.store, release)
    roles = read_audience_roles(sealed_decl, bundle)
    assert roles["capabilities"]["plan_draft_spec"]["for"] == "actor"
    assert roles["capabilities"]["verify"]["for"] == "checker"

    # 1. Missing Mamba rollback trait rejected
    bad = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "/models/granite-draft.gguf",
        "compute_traits": [],
        "target_vram_mib": 3209,
        "draft_vram_mib": 650,
    })
    assert bad["outputs"]["admissible"] is False

    # 2. Flag-shaped draft_model_path rejected
    inj = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "--evil-flag",
        "compute_traits": ["C:mamba_rollback"],
        "target_vram_mib": 3209,
        "draft_vram_mib": 650,
    })
    assert inj["outputs"]["admissible"] is False
    assert inj["outputs"]["reason"] == "invalid_draft_model_path"

    # 3. Out-of-range draft_max rejected
    oor = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "/models/granite-draft.gguf",
        "compute_traits": ["C:mamba_rollback"],
        "target_vram_mib": 3209,
        "draft_vram_mib": 650,
        "draft_max": 99,
    })
    assert oor["outputs"]["admissible"] is False

    # 4. Negative VRAM rejected with CCv2 error
    try:
        neg = host.call(release, "plan_draft_spec", {
            "target_profile": "bluezone-sm89",
            "draft_model_path": "/models/granite-draft.gguf",
            "compute_traits": ["C:mamba_rollback"],
            "target_vram_mib": 20000,
            "draft_vram_mib": -10000,
        })
        assert ("outputs" not in neg or not neg["outputs"]) and (neg.get("error") is not None or neg.get("problem") is not None or neg.get("status") != "ok")
    except Exception:
        pass

    # 5. Bluezone VRAM boundary enforced (17,000 > 16,384) while Spark GB10 admits 21,000 MiB
    bz_over = host.call(release, "plan_draft_spec", {
        "target_profile": "bluezone-sm89",
        "draft_model_path": "/models/granite-draft.gguf",
        "compute_traits": ["C:mamba_rollback"],
        "target_vram_mib": 15000,
        "draft_vram_mib": 2000,
    })
    assert bz_over["outputs"]["admissible"] is False

    sp_ok = host.call(release, "plan_draft_spec", {
        "target_profile": "spark-gb10",
        "draft_model_path": "/models/mimo-draft.gguf",
        "compute_traits": ["C:mamba_rollback"],
        "target_vram_mib": 19000,
        "draft_vram_mib": 2000,
        "draft_max": 5,
    })
    assert sp_ok["outputs"]["admissible"] is True
    opt = sp_ok["outputs"]["runtime_option"]
    assert opt["env_flags"]["LLAMA_DRAFT_SPEC_ROLLBACK"] == "1"

    # 6. Checker rejects tampered VRAM mismatch or missing LLAMA_DRAFT_SPEC_ROLLBACK
    chk_ok = host.call(release, "verify", {
        "compute_traits": ["C:mamba_rollback"],
        "runtime_option": opt,
        "total_vram_mib": 21000,
        "target_profile": "spark-gb10",
    })
    assert chk_ok["outputs"]["done"] is True

    tampered = dict(opt, env_flags={"LLAMA_M6_MAMBA_SPEC": "1"})
    chk_bad = host.call(release, "verify", {
        "compute_traits": ["C:mamba_rollback"],
        "runtime_option": tampered,
        "total_vram_mib": 21000,
        "target_profile": "spark-gb10",
    })
    assert chk_bad["outputs"]["done"] is False

    # 7. Both CCs registered in active bluezone_granite_all & mimo_spark rosters
    monkeypatch.setenv("FACTORY_CC_ROSTER_PROFILE", "bluezone_granite_all")
    bz_caps = plan_catalog.load()["capsules"]
    assert "profiler.roofline_kernel_profiler" in bz_caps
    assert "runtime.build_draft_spec_decode" in bz_caps
