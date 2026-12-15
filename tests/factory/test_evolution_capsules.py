import json

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory import cc_roster, plan_catalog
from jiuwenswarm.factory.capability_capsules.cuda_op_timer.run import parse
from jiuwenswarm.factory.capability_capsules.profile_tools import analyze_profile, verify_op_delta
from jiuwenswarm.factory.capability_capsules.moe_router_fusion_methods.run import verify_router_equivalence
from jiuwenswarm.factory.capability_capsules.rmsnorm_epilogue_fusion_methods.run import audit_unfused_norms
from jiuwenswarm.factory.capability_capsules.speculative_decode_suite.run import (
    configuration, debug_batch_parity, tune, verify,
)

CAPSULES = [
    "cuda_op_timer", "kernel_variant_evolver", "mamba_moe_fusion_methods",
    "speculative_decode_suite", "moe_router_fusion_methods", "rmsnorm_epilogue_fusion_methods",
]
NORM = {"op": "RMS_NORM+MUL", "shape": [1536, 1, 1, 1], "calls": 405, "gpu_us_per_token": 162.6}
ROUTER = {"op": "MUL_MAT", "shape": [64, 1, 1, 1], "calls": 360, "gpu_us_per_token": 175.8}
PROFILE = {"decode_steps": 9, "top_ops": [NORM, ROUTER]}


@pytest.mark.parametrize("folder", CAPSULES)
def test_registered_bundle(folder):
    package = (plan_catalog.CCS / folder).resolve()
    assert package.parent == plan_catalog.CCS
    contract = load(package / "cc.yaml")
    manifest = yaml.safe_load((package / "manifest.yaml").read_text())
    assert manifest["id"] == contract["id"]
    assert manifest["version"] == "1.0.0"
    assert set(manifest["capabilities"]) == set(contract["capabilities"])
    assert read_audience_roles(contract, package)["agent_contract"]["max_output_bytes"] == 8192
    for profile in ("mimo_spark", "bluezone_granite_all"):
        assert cc_roster.is_default_allowed(contract["id"], profile)
    assert contract["id"] in plan_catalog.load()["capsules"]


def test_capsules_are_methodology_and_diagnostics():
    paths = [path for folder in CAPSULES for path in (plan_catalog.CCS / folder).rglob("*")]
    assert not [path for path in paths if path.suffix.lower() in {".patch", ".diff"}]
    for path in (path for path in paths if path.suffix == ".py"):
        source = path.read_text()
        assert "_set_int" not in source
        assert "unified_diff" not in source


def test_cuda_event_parser_excludes_batched_prefill():
    rows = [
        {"batch": 1, "graphs": 9}, {"batch": 17, "graphs": 1},
        {"batch": 17, "op": "MUL_MAT", "shape": [64, 17, 1, 1], "calls": 1, "gpu_us": 10109},
        {"batch": 1, "op": "RMS_NORM+MUL", "shape": [1536, 1, 1, 1], "calls": 9, "gpu_us": 99},
        {"batch": 1, "op": "SSM_SCAN", "shape": [128, 1, 1, 1], "calls": 9, "gpu_us": 200},
    ]
    log = "\n".join("LLAMA_CUDA_OP_PROFILE " + json.dumps(row) for row in rows)
    profile = parse(log, 1, full=True)
    assert profile["top_ops"][0]["op"] == "SSM_SCAN"
    assert profile["operations"][1]["gpu_us_per_token"] == 11
    with pytest.raises(ValueError, match="graph count"):
        parse("no CUDA event trace")


def test_op_delta_accounts_for_replacement_and_unrelated_regression(tmp_path):
    combined = {"op": "RMS_NORM+MUL+MUL_MAT", "shape": NORM["shape"], "gpu_us_per_token": 105}
    before = dict(PROFILE, operations=[NORM, ROUTER])
    capture = tmp_path / "op_profile_sm89.json"
    capture.write_text(json.dumps(before))
    assert [row["state"] for row in analyze_profile(str(capture))] == ["untouched", "partially_fused"]
    after = dict(PROFILE, operations=[combined, ROUTER])
    assert verify_op_delta(str(capture), after, [NORM], [combined])["passed"]
    assert not verify_op_delta(PROFILE, dict(PROFILE, top_ops=[combined, ROUTER]), [NORM], [combined])["passed"]
    after["operations"][1] = dict(ROUTER, gpu_us_per_token=180)
    result = verify_op_delta(str(capture), after, [NORM], [combined])
    assert not result["passed"] and result["regressions"][0]["op"] == "MUL_MAT"


def test_router_rejects_top_k_reordering_and_weight_drift():
    sample = {"indices": [0, 3, 1, 63, 6, 5], "weights": [0.3, 0.2, 0.2, 0.1, 0.1, 0.1]}
    reference = {"prompt/l6/t19": sample}
    assert verify_router_equivalence(reference, reference)["passed"]
    for data in (dict(sample, indices=[3, 0, 1, 63, 6, 5]),
                 dict(sample, weights=[0.4, 0.1, 0.2, 0.1, 0.1, 0.1])):
        assert not verify_router_equivalence(reference, {"prompt/l6/t19": data})["passed"]


def test_rmsnorm_audit_aggregates_unfused_calls_only():
    second = dict(NORM, shape=[3072, 1, 1, 1], calls=324)
    fused = dict(NORM, op="RMS_NORM+MUL+MUL_MAT")
    result = audit_unfused_norms(dict(PROFILE, top_ops=[NORM, second, fused]))
    assert result["calls_per_token"] == 81
    assert [row["calls_per_token"] for row in result["counts"]] == [45, 36]


def test_spec_debug_reports_first_matched_prefix_op_with_numeric_drift():
    first = {"workload": "rag", "position": 7, "layer": 0, "op": "norm", "probe": "out",
             "values": [1, 2], "prefix_sha256": "agreed"}
    second = dict(first, layer=1, op="ssm_scan")
    reference = {"batch": 1, "tokens": [10, 3], "events": [first, second]}
    candidate = dict(reference, batch=3, observed_batch=3, mode="ngram-simple",
                     env={"LLAMA_M6_MAMBA_SPEC": "1"}, events=[first, dict(second, values=[1, 2.1])])
    report = debug_batch_parity(reference, [candidate])
    assert not report["passed"]
    assert report["batches"][0]["first_divergence"]["probe"] == ("rag", 7, 1, "ssm_scan", "out")
    assert debug_batch_parity(reference, [dict(candidate, events=reference["events"])])["passed"]


def test_spec_tuner_requires_accepted_and_rejected_real_proposals():
    sample = {"tokens": [1, 2], "text": "OK", "stop_type": "eos",
              "server_timings": {"draft_n": 8, "draft_n_accepted": 4}}
    recorded = {"rag": [sample]}
    proof = verify(recorded, recorded)
    assert proof["parity"] and proof["rollback_observed"]
    bad = verify(recorded, {"rag": [{**sample, "tokens": [1, 3]}]})
    controls = [
        {"id": "wrong", "gpu_ids": ["gpu0", "gpu1"], "verification": [proof, bad], "tok_s": [200, 200]},
        {"id": "verified", "gpu_ids": ["gpu0", "gpu1"], "verification": [proof, proof], "tok_s": [100, 90]},
    ]
    assert tune(controls) == [{"id": "verified", "tok_s": 95, "acceptance": 0.5}]
    with pytest.raises(ValueError, match="distinct GPUs"):
        tune([dict(controls[1], gpu_ids=["gpu0", "gpu0"])])
    draft = configuration("draft-model", 8, draft_model="draft.gguf", exact=True)
    assert draft["argv"][-2:] == ["--spec-draft-n-max", "7"]
    assert draft["env"]["LLAMA_M6_MAMBA_SPEC_BATCH"] == "8"


@pytest.mark.parametrize(("folder", "capability", "inputs", "result"), [
    ("cuda_op_timer", "parse_profile", {
        "log": 'LLAMA_CUDA_OP_PROFILE {"batch":1,"graphs":9}\n'
               'LLAMA_CUDA_OP_PROFILE {"batch":1,"op":"SSM_SCAN","shape":[1,2,3,4],"calls":9,"gpu_us":99}'
    }, "profile"),
    ("kernel_variant_evolver", "analyze_profile", {"profile": PROFILE}, "ranking"),
    ("speculative_decode_suite", "generate_configs", {"settings": [{"mode": "ngram-simple", "batch": 2}, {"mode": "ngram-simple", "batch": 4}]}, "configs"),
    ("mamba_moe_fusion_methods", "locate_hooks", {"repository": "."}, "hooks"),
    ("moe_router_fusion_methods", "locate_router_hooks", {"repository": "."}, "hooks"),
    ("rmsnorm_epilogue_fusion_methods", "audit_unfused_norms", {"profile": PROFILE}, "audit"),
])
def test_sealed_native_cc_entrypoint(tmp_path, folder, capability, inputs, result):
    cuda = tmp_path / "checkout/ggml/src/ggml-cuda"
    cuda.mkdir(parents=True)
    (cuda / "ggml-cuda.cu").write_text("void ggml_cuda_op_topk_moe() {}\n")
    grants = ["process.exec"]
    resources = {}
    if "repository" in inputs:
        resources["checkout"] = {"kind": "workspace", "path": str(cuda.parents[2])}
        inputs = dict(inputs, repository="checkout")
    if capability != "generate_configs" and capability != "parse_profile":
        grants.append("workspace.read")
    host = Host(tmp_path / "ccstore", resources=resources)
    receipt = host.run(plan_catalog.CCS / folder, capability, inputs, grants=grants)
    assert receipt["state"] == "succeeded", receipt
    if "repository" in inputs:
        assert receipt["outputs"][result]["ggml_cuda_op_topk_moe"]["count"] == 1
    assert result in receipt["outputs"]


def test_native_profile_capsule_rejects_host_paths(tmp_path):
    profile = tmp_path / 'private-profile.json'
    profile.write_text(json.dumps(PROFILE))
    host = Host(tmp_path / 'ccstore')
    receipt = host.run(plan_catalog.CCS / 'kernel_variant_evolver', 'analyze_profile',
                       {'profile': str(profile)}, grants=['process.exec', 'workspace.read'])
    assert receipt['state'] != 'succeeded'
    assert 'must be a profile JSON object' in json.dumps(receipt)
