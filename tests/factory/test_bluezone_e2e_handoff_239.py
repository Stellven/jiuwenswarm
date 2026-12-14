"""Exercise the sealed Bluezone delivery and its RSI comparison cells."""

import hashlib
import json
from pathlib import Path
import sys

import pytest

from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import lab_packaging, release
from jiuwenswarm.factory.lab_mailbox import canonical
from jiuwenswarm.factory.lab_manager import report_problems
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, export_sealed_wave_bundle, plan_dimensional_wave


def sha(data):
    return hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(("policy", "candidate_tokens", "outcome"), [
    ("bit_exact", [1, 2], "completed"),
    ("bit_exact", [1, 3], "failed"),
    ("quality_non_inferiority", [1, 3], "completed"),
])
@pytest.mark.parametrize("named_worker", [False, True])
def test_compiled_bluezone_launches_distinct_arms(policy, candidate_tokens, outcome, tmp_path, monkeypatch,
                                                 named_worker):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    stock, candidate = (tmp_path / name for name in ("stock-server", "llama-server"))
    for binary in (stock, candidate):
        binary.write_bytes(binary.name.encode())
        binary.chmod(0o700)
    stock_sha = sha(stock.read_bytes())
    lib = tmp_path / "cuda" / "lib64"
    lib.mkdir(parents=True)
    monkeypatch.setattr(adapter, "BLUEZONE_CUDA_LIB", lib)
    monkeypatch.setenv("FACTORY_LAB_NATIVE_BINARY", str(candidate))
    monkeypatch.setenv("FACTORY_LAB_STOCK_BINARY", str(stock))
    first_gpu = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    second_gpu = "GPU-8541770f-4028-4dfb-ae75-2bfa84526470"
    for gpu in (first_gpu, second_gpu):
        (tmp_path / f"{gpu}.lock").touch()
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    monkeypatch.delenv("FACTORY_LAB_NATIVE_GPU_DEVICE", raising=False)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1")
    monkeypatch.setenv("LD_LIBRARY_PATH", "/inherited")
    if named_worker:
        monkeypatch.setenv("FACTORY_LAB_NATIVE_GPU_DEVICE", first_gpu)
        monkeypatch.setattr(adapter, "_native_bluezone_gpu",
                            lambda: {"device_uuid": first_gpu, "library_dir": str(lib)})
    else:
        monkeypatch.setattr(adapter.subprocess, "check_output", lambda *_a, **_kw:
                            f"{first_gpu}, 00000000:10:00.0, 8.9\n{second_gpu}, 00000000:20:00.0, 8.9\n")
    monkeypatch.delenv("FACTORY_LAB_PROFILE", raising=False)
    monkeypatch.delenv("FACTORY_LAB_ADMISSION", raising=False)

    pack_dir = tmp_path / "pack"
    pack_dir.mkdir()
    (pack_dir / "granite.gguf").write_bytes(b"GGUF")
    monkeypatch.setenv("FACTORY_LAB_PACK_DIR", str(pack_dir))
    inputs = tmp_path / "inputs"
    (inputs / "workload").mkdir(parents=True)
    prompt = b"Use the shared pinned prompt"
    (inputs / "workload/prompt").write_bytes(prompt)
    monkeypatch.setenv("FACTORY_LAB_INPUTS", str(inputs))
    view = {
        "schema": "factory.contract/2", "target": {"profile": "bluezone-sm89"},
        "arms": [{"id": name, "role": name} for name in ("baseline", "candidate")],
        "inputs": {"prompt": {"sha256": sha(prompt)}},
        "workload": {"requests": [{"id": "decode", "input": "prompt",
                                   "params": {"temperature": 0, "seed": 7, "n_predict": 2}}]},
        "measurement": {"metrics": {"decode_tokens_per_second": {"unit": "tokens/s"}}},
    }
    baseline = {"id": "baseline", "args": [], "env": {}, "executable_sha256": stock_sha}
    rec = {
        "task_id": "wave", "request_id": "wave-request", "package_id": "compiled-package",
        "contract": {"id": "contract", "sha256": "a" * 64, "document": view},
        "target_profile": "bluezone-sm89", "engine_id": "b" * 64, "role": "candidate",
        "arm": {"id": "candidate", "args": ["-ngl=4", "-ctk", "q8_0", "--tensor-split", "1,1"],
                "env": {"CUDA_VISIBLE_DEVICES": "0", "CANDIDATE_ENABLED": "1"}},
        "extensions": {lab_packaging.WAVE_COMPARISON_EXTENSION: {"baseline": baseline, "gate_policy": policy}},
        "tests": [{"id": "measure", "profiled": False, "repeats": 2,
                   "workload": {"ref": "prompt", "sha256": sha(prompt)},
                   "benchmark": {"ref": "llama-server", "sha256": sha(Path(adapter.__file__).read_bytes())}}],
    }
    mounts = [{"role": "pack", "target": "/pack"}]
    release_doc = {
        "engine": {"platform": {"os": "linux", "architecture": "amd64"}, "requires": {"cuda": "12.8"},
                   "manifest": {"digest": "sha256:" + "f" * 64},
                   "executable": {"path": "/opt/llamacpp/llama-server", "sha256": sha(candidate.read_bytes())}},
        "pack": {"first": "granite.gguf", "members": [{"name": "granite.gguf", "size": 4}]},
        "workload": {"assets": [{"name": "prompt", "sha256": sha(prompt), "size": len(prompt)}]},
        "launch": release.launch_section({
            row["id"]: {"argv": row["args"], "env": row["env"], "mounts": mounts}
            for row in (baseline, rec["arm"])
        }),
    }
    package = lab_packaging.build_v2_execution_package(
        rec=rec, release_doc=release_doc, release_digest=release.digest_of(release_doc),
        container_entrypoint="/opt/llamacpp/llama-server", image_digest="sha256:" + "f" * 64,
    )
    package_path, release_path, output = (tmp_path / name for name in ("package.json", "release.json", "out"))
    package_path.write_text(json.dumps(package))
    release_path.write_text(json.dumps(package["release"]))
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(release_path))
    monkeypatch.setattr(sys, "argv", [adapter.__file__, str(package_path), str(output)])
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(adapter, "_wait_for_server", lambda *_: None)
    monkeypatch.setattr(adapter, "await_server", lambda *_: None)

    calls = []
    payloads = []

    def run_process(argv, port, log, env, benchmark, *, cuda):
        selected = first_gpu if named_worker else second_gpu
        assert cuda and env["CUDA_VISIBLE_DEVICES"] == selected
        with pytest.raises(RuntimeError, match="already reserved"), gpu_locks([selected]):
            pytest.fail("The paired evaluation lost its GPU lease")
        expected_libraries = [str(lib), str(tmp_path)] if named_worker else [str(tmp_path), str(lib), "/inherited"]
        assert env["LD_LIBRARY_PATH"].split(":") == expected_libraries
        assert argv.count("-ngl") == 1 and argv[argv.index("-ngl") + 1] == "99"
        assert not any(arg.startswith("-ngl=") for arg in argv)
        assert argv[argv.index("-m") + 1] == str(pack_dir / "granite.gguf")
        calls.append((argv, env, log))
        return benchmark(port, lambda: None, lambda: ("offloaded 18/23 layers to GPU",), None), 23, 7 * 2**20

    def complete(_port, payload):
        payloads.append(dict(payload))
        treatment = calls[-1][0][0] == str(candidate)
        speed = 11.11119 if treatment else 8.12341
        tokens = candidate_tokens if treatment else [1, 2]
        return {"content": "text", "token_ids": tokens, "tokens_predicted": 2,
                "timings": {"predicted_per_second": speed}}, None, 1.0

    monkeypatch.setattr(adapter, "_run_llama_process", run_process)
    monkeypatch.setattr(adapter, "_pinned_completion", complete)
    assert adapter.main() == 0
    assert [argv[0] for argv, _, _ in calls] == [str(stock), str(candidate)]
    assert calls[0][2] != calls[1][2]
    assert calls[1][1]["CANDIDATE_ENABLED"] == "1"
    assert "--tensor-split" in calls[1][0] and "-ctk" in calls[1][0]
    assert payloads == [payloads[0]] * 4
    assert payloads[0]["prompt"] == prompt.decode()
    assert payloads[0].get("return_tokens", False) == (policy == "bit_exact")
    report = json.loads((output / "report.json").read_text())
    assert report["outcome"] == outcome
    assert report["not_run"] == []
    assert [(row["test_id"], row["arm"], row["request"], row["value"]) for row in report["results"]] == [
        ("measure", "baseline", "decode", 8.1234), ("measure", "candidate", "decode", 11.1112),
    ]
    assert all(row["statistic"] == "median" for row in report["results"])
    report_body = dict(report, schema="factory.lab-report/1", request_id="test-request",
                       package_id=package["package_id"], lab_task_id=package["lab_task"]["lab_task_id"],
                       contract={"id": "contract", "sha256": "a" * 64},
                       lab={"name": "bluezone-test", "kind": "command"}, files=[])
    assert report_problems(report_body, package) == []
    comparison, = package["lab_task"]["tests"]
    assert comparison["compare"] == {"base": "baseline", "candidate": "candidate"}
    telemetry = json.loads((output / "files/spark-telemetry.json").read_text())
    observed = telemetry["execution"]["compiled_tests"]["measure"]
    assert observed["gate_policy"] == policy
    assert {row["peak_memory_boundary"] for row in observed["arms"].values()} == {"nvidia_smi_sampled_process_vram"}


def test_sampled_vram_sums_only_the_requested_process(monkeypatch):
    monkeypatch.setattr(adapter.subprocess, "check_output", lambda *_, **__: "23, 1024\n12, 640\n23, 2048\n")
    assert adapter._gpu_process_memory(23) == 3072 * 2**20
    assert adapter._gpu_process_memory(42) is None


def test_sealed_wave_bundle_keeps_paired_workloads_and_gate_policies(tmp_path):
    shape = {"C": 1, "D": 3, "R": 1}
    slots = (SlotSpec("D_quant", (), (
        SlotOption("stock"), SlotOption("Q4_K_M", prediction_inputs={"pack": {"id": "Q4_K_M"}}),
        SlotOption("Q2_K", prediction_inputs={"pack": {"id": "Q2_K"}},
                   cdr_traits=("D:D5.quantization",), gate_policy="quality_non_inferiority",
                   env_flags={"LLAMA_TEST": "1"}, launch_flags={"-ctk": "q8_0"}),
    )),)
    kwargs = {
        "campaign_id": "granite-wave", "target_profile": "bluezone-sm89", "dimension_shape": shape,
        "parent_winner": None, "combos": plan_dimensional_wave(slots, dimension_shape=shape),
        "model_packs": {name: {"sha256": sha(name.encode())} for name in ("stock", "Q2_K", "Q4_K_M")},
        "compiled_receipts": {"Q2_K": {"sha256": "f" * 64}},
    }
    bundle = export_sealed_wave_bundle(tmp_path / "first", **kwargs)
    export_sealed_wave_bundle(tmp_path / "second", **{**kwargs, "combos": list(reversed(kwargs["combos"]))})
    for filename in ("wave-handoff.json", "comparison-plan.json"):
        assert (tmp_path / "first" / filename).read_bytes() == (tmp_path / "second" / filename).read_bytes()
    unsigned = {key: value for key, value in bundle.items() if key != "sha256"}
    assert bundle["sha256"] == sha(canonical(unsigned).encode())
    plan_bytes = (tmp_path / "first/comparison-plan.json").read_bytes()
    assert bundle["comparison_plan_sha256"] == sha(plan_bytes)
    assert bundle["schema"] == "factory.wave-handoff/1"
    plan = json.loads(plan_bytes)
    assert plan == bundle["comparison_plan"]
    roles = {arm["id"]: arm["role"] for arm in plan["arms"]}
    assert len(plan["tests"]) == 2
    for test in plan["tests"]:
        base, candidate = test["arms"]
        assert test["compare"] == {"base": base, "candidate": candidate}
        assert (base, roles[base], roles[candidate], test["requests"]) == ("stock", "baseline", "candidate", ["decode"])
    rows = {row["combo_id"]: dict(row) for row in bundle["deliveries"]}
    for row in rows.values():
        digest = row.pop("sha256")
        assert digest == sha(canonical(row).encode())
    assert rows["Q2_K"]["gate_policy"] == "quality_non_inferiority"
    assert rows["Q4_K_M"]["gate_policy"] == "bit_exact"
    assert rows["Q2_K"]["cdr_traits"] == ["D:D5.quantization"]
    assert rows["Q2_K"]["env_flags"] == {"LLAMA_TEST": "1"}
    assert rows["Q2_K"]["launch_flags"] == {"-ctk": "q8_0"}
    assert rows["Q2_K"]["compiled_receipt"] == {"sha256": "f" * 64}
    assert rows["Q2_K"]["model_pack"] == kwargs["model_packs"]["Q2_K"]

    parent = {"D_quant": "Q4_K_M"}
    followup = export_sealed_wave_bundle(tmp_path / "followup", **{
        **kwargs, "parent_winner": parent,
        "combos": plan_dimensional_wave(slots, dimension_shape=shape, parent_winner=parent),
    })
    assert followup["parent_winner"] == parent
    control = followup["deliveries"][0]
    assert (control["combo_id"], control["choices"]) == ("stock", parent)
    assert control["model_pack"] == kwargs["model_packs"]["Q4_K_M"]
