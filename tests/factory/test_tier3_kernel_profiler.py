"""Tier 3 evidence flows from an opt-in Lab run to bounded Scheduler ranking."""

import json

import pytest

from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import kernel_profiler as kp
from jiuwenswarm.factory.scheduler_direct import plan_matrix_batch
from jiuwenswarm.factory.variant_matrix import (
    SlotOption, SlotSpec, VariantCombo, export_sealed_wave_bundle,
)


NSYS = '''Generating CUDA GPU Kernel Summary...
"Time (%)","Total Time (ns)","Instances","Avg (ns)","Name"
80,8000000,40,200000,"void mul_mat_id<float, int>(float *, int *)"
20,2000000,20,100000,"ssm_scan_f32_group(float *)"
'''
NCU = '''==PROF== Connected to process 123
"ID","Process ID","Kernel Name","Metric Name","Metric Unit","Metric Value"
"0","123","ssm_scan_f32_group","gpu__time_duration.sum","usecond","12.5"
"0","123","ssm_scan_f32_group","dram__bytes_read.sum","Kbyte","16"
"0","123","ssm_scan_f32_group","dram__bytes_write.sum","byte","512"
"1","123","ssm_scan_f32_group","gpu__time_duration.sum","nsecond","1000"
"1","123","ssm_scan_f32_group","dram__bytes_read.sum","byte","32"
"1","123","ssm_scan_f32_group","dram__bytes_write.sum","byte","16"
'''


def test_tool_choice_is_fail_closed_for_restricted_counters(tmp_path):
    params = tmp_path / "params"
    params.write_text("EnableGpuFirmware: 1\nRmProfilingAdminOnly: 1\n")
    available = {"ncu": "/bin/ncu", "nsys": "/bin/nsys"}.get
    assert kp.profiling_admin_only(params) is True
    assert kp.profiler_tools("auto", params=params, which=available) == [("nsys", "/bin/nsys")]
    assert kp.profiler_tools("auto", params=params, which=lambda _: None) == []
    params.write_text("RmProfilingAdminOnly: 0\n")
    assert kp.profiler_tools("tier3b", params=params, which=available)[0] == ("ncu", "/bin/ncu")
    assert kp.profiler_tools("tier3a", params=params, which=available) == [("nsys", "/bin/nsys")]
    assert kp.profiler_tools("none", params=params, which=available) == []


def test_nsys_and_ncu_csv():
    moe, ssm = kp.parse_nsys(NSYS)
    assert (moe.op_type, moe.calls, moe.total_us) == ("MUL_MAT_ID", 40, 8000)
    assert ssm.op_type == "SSM_SCAN"
    row, = kp.parse_ncu(NCU)
    assert (row.op_type, row.calls, row.total_us, row.dram_bytes) == ("SSM_SCAN", 2, 13.5, 16560)


def test_ncu_raw_csv_columns():
    row, = kp.parse_ncu(
        '"ID","Kernel Name","gpu__time_duration.sum","dram__bytes_read.sum","dram__bytes_write.sum"\n'
        '"","","nsecond","byte","byte"\n'
        '"0","rope_neox","3500","512","128"\n'
    )
    assert (row.op_type, row.total_us, row.dram_bytes) == ("ROPE", 3.5, 640)


def _live():
    return {"completions": [{"tokens_predicted": 21, "timings": {"predicted_ms": 80, "prompt_n": 32}}],
            "decode_tokens_per_second": [262.5]}


def _model_header():
    return {
        "metadata": {"general.architecture": "granitemoehybrid", "granitemoehybrid.expert_used_count": 2,
                     "granitemoehybrid.expert_count": 8},
        "tensors": [
            {"name": "blk.0.ffn_up_exps.weight", "gguf_shape": [2048, 1024, 8], "bytes": 8_000_000},
            {"name": "blk.0.ssm_a", "gguf_shape": [16, 2048], "bytes": 131_072},
            {"name": "blk.0.ssm_conv1d.weight", "gguf_shape": [4, 2048], "bytes": 32_768},
        ],
    }


def test_fallback_profile_uses_live_timing_and_gguf(tmp_path, monkeypatch):
    monkeypatch.setattr(kp, "read_model_headers", lambda _: [_model_header()])
    doc = kp.profile_decode(
        "tier3a", _live(), model=tmp_path / "model.gguf",
        server_log="llama_context: graph nodes  = 1091\nllama_context: graph splits = 2\n"
                   "load_tensors: offloaded 1/1 layers to GPU",
        telemetry={"status": "ok"}, target_profile="bluezone-sm89",
    )
    assert kp.load_profile(doc) == doc
    assert doc["profiler_tier"] == "tier3a_cuda_events"
    assert doc["provenance"]["timing_source"] == "gguf_model_calibrated_to_server_decode"
    assert doc["top_kernels"][0]["op_type"] == "MUL_MAT_ID"
    assert doc["dram_bytes_per_tok"] > 2_000_000
    assert doc["recommended_cc_targets"][0]["slot"] == "moe_block_fuser"
    assert doc["provenance"]["graph_nodes"] == 1091
    assert doc["launch_overhead_ms"] is None


def test_plan_and_lab_adapter_emit_opt_in_profile(tmp_path, monkeypatch):
    slot = SlotSpec("moe_block_fuser", (), (SlotOption("stock"), SlotOption("fused")))
    opts = {"kernel_profile": True, "profile_tier": "tier3a"}
    bundle = export_sealed_wave_bundle(
        tmp_path / "wave", campaign_id="wave", target_profile="bluezone-sm89",
        dimension_shape="2x1x1", parent_winner=None, model_packs={},
        combos=[VariantCombo(((slot, option),)) for option in slot.options], **opts,
    )
    assert bundle["comparison_plan"]["profile_tier"] == "tier3a"
    assert bundle["comparison_plan"]["kernel_profile"] is True
    plans = adapter._resolve_request_plans(
        {"workload": {"requests": [{"id": "decode", "params": opts}]}}, {}, {},
    )
    assert plans[0]["profile_tier"] == "tier3a"
    assert adapter._resolve_request_plans({}, {}, {})[0].get("profile_tier", "none") == "none"
    monkeypatch.setattr(kp, "read_model_headers", lambda _: [_model_header()])
    log = tmp_path / "server.log"
    log.write_text("load_tensors: offloaded 1/1 layers to GPU")
    assert adapter._write_kernel_profile(tmp_path, "tier3a", _live(), tmp_path / "model.gguf",
                                         log, {"status": "ok"}, "bluezone-sm89")["status"] == "completed"
    assert kp.load_profile(path=tmp_path / kp.FILENAME)["top_kernels"]


@pytest.mark.parametrize(("op", "bottleneck", "winner"), [
    ("MUL_MAT_ID", "memory_bw", "moe_block_fuser"),
    ("SSM_SCAN", "compute", "mamba_block_fuser"),
    ("MUL_MAT_ID", "launch_overhead", "cuda_graph_pipeline"),
])
def test_scheduler_prioritizes_exact_profile_target(tmp_path, op, bottleneck, winner):
    slots = tuple(SlotSpec(name, (), (SlotOption("stock"), SlotOption("opt")), dimension="C")
                  for name in ("mamba_block_fuser", "moe_block_fuser", "cuda_graph_pipeline"))
    profile = kp.profile_decode(
        "tier3a", _live(), target_profile="bluezone-sm89",
        capture=kp.Capture("tier3a_nsys", [kp.Kernel(op, op, 100, 40_000)],
                           20, launches=100, launch_us=40_000 if bottleneck == "launch_overhead" else 0),
    )
    profile["bottleneck_class"] = bottleneck
    path = tmp_path / kp.FILENAME
    path.write_text(json.dumps(profile))
    result = plan_matrix_batch(slots, dimension_shape="2x1x1", max_combos=2, kernel_profile_path=path)
    assert result[0].choices == dict.fromkeys((slot.name for slot in slots), "stock")
    assert result[1].choices[winner] == "opt"


def test_cuda_events_use_measured_per_op_gpu_time():
    event = 'LLAMA_CUDA_OP_PROFILE '
    log = "\n".join(event + json.dumps(row) for row in [
        {"batch": 1, "graphs": 20},
        {"batch": 1, "op": "SSM_SCAN", "gpu_us": 50_000, "calls": 200, "shape": [768, 64, 1, 1]},
        {"batch": 1, "op": "MUL_MAT_ID", "gpu_us": 16_000, "calls": 40, "shape": [768, 1, 1, 1]},
        {"batch": 4, "op": "MUL_MAT", "gpu_us": 90_000, "calls": 40, "shape": [768, 4, 1, 1]},
    ])
    profile = kp.profile_decode("auto", _live(), target_profile="bluezone-sm89",
                                capture=kp.event_capture(log, 20))
    assert profile["provenance"]["timing_source"] == "cuda_event_ops"
    assert profile["top_kernels"][0]["total_us"] == 50_000
    assert profile["top_kernels"][0]["calls_per_tok"] == 10
    assert profile["recommended_cc_targets"][0]["slot"] == "mamba_block_fuser"
    with pytest.raises(ValueError, match="step count"):
        kp.event_capture(log, 19)


def test_command_runner_keeps_scored_results_and_profiles_only_opted_request(tmp_path, monkeypatch):
    monkeypatch.setattr(kp, "read_model_headers", lambda _: [_model_header()])
    log = tmp_path / "server.log"
    completions = [dict(_live()["completions"][0], request_id=request) for request in ("screen", "finalist")]
    measured = {"completions": completions, "decode_tokens_per_second": [200, 262.5]}

    def run(command, port, path, env, benchmark):
        path.write_text("load_tensors: offloaded 1/1 layers to GPU")
        return measured, 123, 1024

    def capture(tier, command, env, port, payload, *, workspace):
        assert measured["decode_tokens_per_second"] == [200, 262.5]
        assert tier == "auto" and payload["prompt"] == "finalist"
        return None, ""

    monkeypatch.setattr(adapter, "_run_llama_process", run)
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda _: {"status": "ok"})
    monkeypatch.setattr(kp, "capture_native", capture)
    plans = [
        {"request_id": "screen", "prompts": ["screen"], "n_predict": 21},
        {"request_id": "finalist", "prompts": ["finalist"], "n_predict": 21, "profile_tier": "auto"},
    ]
    live = adapter.run_local_llama_server(
        tmp_path / "model.gguf", tmp_path / "llama-server", ["screen", "finalist"], 21, 99, log,
        request_plans=plans, profile_target="bluezone-sm89",
    )
    assert live["decode_tokens_per_second"] == [200, 262.5]
    assert list(live["kernel_profiles"]) == ["finalist"]
    profile = kp.load_profile(path=tmp_path / kp.FILENAME)
    assert profile["provenance"]["workload_request_id"] == "finalist"


def test_scheduler_reads_only_valid_collected_lab_profile(tmp_path):
    from jiuwenswarm.factory.scheduler_direct import latest_kernel_profile
    from jiuwenswarm.factory.store import Store

    profile = kp.profile_decode(
        "auto", _live(), target_profile="bluezone-sm89",
        capture=kp.Capture("tier3a_nsys", [kp.Kernel("ssm_scan", "SSM_SCAN", 100, 50_000)], 20),
    )
    with Store(tmp_path) as store:
        store.create_task(dict(task_id="my-task", objective="Rank the next experiment", constraints={}))
        for req, valid in (("valid", True), ("invalid", False)):
            aid = f"{req}:file:receipt:{kp.FILENAME}"
            store.put_artifact("my-task", aid, json.dumps(profile).encode(), "application/json", None)
            store.append_observation("my-task", {
                "obs_id": f"{req}:report", "kind": "lab_report", "values": {"valid": valid, "request_id": req},
                "source_artifacts": [aid],
            })
        result = latest_kernel_profile(store, ["my-task"], target="bluezone-sm89")
        assert result["profile"] == profile and result["request_id"] == "valid"
        assert latest_kernel_profile(store, ["my-task"], target="spark-gb10") is None


@pytest.mark.parametrize(("op", "launch_us", "slot_id"), [
    ("MUL_MAT_ID", 0, "C_graph_fuse"),
    ("SSM_SCAN", 0, "C_cuda_ssm"),
    ("MUL_MAT_ID", 40_000, "R_gpu_runtime"),
])
def test_production_bluezone_slots_have_profile_bindings(op, launch_us, slot_id):
    from dataclasses import replace
    from jiuwenswarm.factory.variant_matrix import DEFAULT_GRANITE_GPU_SLOTS

    slots = [replace(slot, options=(*slot.options, SlotOption("built")))
             for slot in DEFAULT_GRANITE_GPU_SLOTS if not slot.name.startswith("D_")]
    profile = kp.profile_decode(
        "auto", _live(), target_profile="bluezone-sm89",
        capture=kp.Capture("tier3a_nsys", [kp.Kernel(op, op, 100, 50_000)], 20, launch_us=launch_us),
    )
    ranked = plan_matrix_batch(slots, dimension_shape="2x1x2", max_combos=2, kernel_profile=profile)
    assert dict((name, choice) for name, choice in ranked[1].choices.items() if choice != "stock") == {slot_id: "built"}
