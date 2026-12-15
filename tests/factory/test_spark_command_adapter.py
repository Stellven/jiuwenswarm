from dataclasses import replace
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import lab_build, lab_source_models, release
from jiuwenswarm.factory.contract_v2 import schema_errors
from jiuwenswarm.factory.lab_manager import report_problems


@pytest.fixture
def source_package(tmp_path, monkeypatch):
    for key in ("FACTORY_LAB_MIMO_MODEL", "FACTORY_LAB_MODELS_MANIFEST", "FACTORY_LAB_RELEASE",
                "FACTORY_LAB_PROFILE", "FACTORY_LAB_RECIPES"):
        monkeypatch.delenv(key, raising=False)
    document = {
        "contract": {"document": {"target": {"profile": "cpu-local"}}},
        "subjects": {"mimo": {"payload": {"format": "source-bundle", "recipe": "llama-server-cpu"}}},
        "lab_task": {
            "arms": {"candidate": {"subject": "mimo"}},
            "tests": [
                {"id": "smoke", "arms": ["candidate"], "check": "smoke"},
                {"id": "measure", "arms": ["candidate"], "measure": ["decode_tokens_per_second"]},
            ],
        },
    }
    path = tmp_path / "package.json"
    path.write_text(json.dumps(document))
    return document, path


def _run(source_package, tmp_path, monkeypatch, *, source=True):
    _, package_path = source_package
    payloads = tmp_path / "payloads.json"
    payloads.write_text(json.dumps({"mimo": {"format": "source-bundle", "path": "candidate.tar"}} if source else {}))
    output = tmp_path / "out"
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(package_path), str(output), str(payloads)])
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    assert adapter.main() == 0
    return (json.loads((output / "report.json").read_text()),
            json.loads((output / "files/spark-telemetry.json").read_text()),
            json.loads((output / "files/measurement-record.json").read_text()))


def test_disappearing_model_reports_configuration_failure_without_running_checks(source_package, tmp_path, monkeypatch, capsys):
    _, package_path = source_package
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF")
    monkeypatch.setenv("FACTORY_LAB_MIMO_MODEL", str(model))
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), "--preflight", str(package_path)])
    assert adapter.main() == 0
    model.unlink()
    assert adapter.main() == 3
    assert capsys.readouterr().out.startswith("model_unreadable:")

    build = Mock()
    launch = Mock()
    monkeypatch.setattr(lab_build, "assemble", build)
    monkeypatch.setattr(adapter, "run_local_llama_server", launch)
    report, telemetry, measurement = _run(source_package, tmp_path, monkeypatch)
    build.assert_not_called()
    launch.assert_not_called()
    assert report["outcome"] == "failed"
    assert report["checks"] == [{"test_id": "smoke", "check": "smoke", "arm": "candidate", "verdict": "not_run"}]
    assert report["results"] == []
    assert "builds" not in report
    assert "qwen" not in json.dumps((report, telemetry, measurement))
    assert telemetry["execution"]["failure_kind"] == "configuration"
    assert telemetry["execution"]["failure_stage"] == "model_resolution"
    assert telemetry["execution"]["failure_reason"] == "model_unreadable"
    assert measurement["run_context"]["requested_model"] == "mimo"
    assert measurement["run_context"]["model"] is None
    row, = measurement["measurements"]
    assert row["measurement_status"] == "missing"
    assert row["value"] is None
    skip = report["not_run"][int(row["report_pointer"].rsplit("/", 1)[1])]
    assert skip["test_id"] == row["test_id"]
    assert schema_errors(dict(report, schema="factory.lab-report/1", request_id="request", package_id="package",
                              lab_task_id="task", contract={"id": "contract", "sha256": "a" * 64},
                              lab={"name": "lab", "kind": "command"}, files=[]), "lab-report-1.schema.json") == []


def test_p99_tail_latency_and_bit_exact_parity_honest_null_and_real_p99(tmp_path, monkeypatch):
    """Issue #173: spark_command_adapter computes real nearest-rank P99 and leaves uncollected parity honestly null."""
    for key in ("FACTORY_LAB_MIMO_MODEL", "FACTORY_LAB_MODELS_MANIFEST", "FACTORY_LAB_RELEASE",
                "FACTORY_LAB_PROFILE", "FACTORY_LAB_RECIPES"):
        monkeypatch.delenv(key, raising=False)
    model = tmp_path / "model.gguf"
    model.write_bytes(b"GGUF")
    monkeypatch.setenv("FACTORY_LAB_MIMO_MODEL", str(model))

    document = {
        "contract": {"document": {"target": {"profile": "cpu-local"}}},
        "lab_task": {
            "arms": {"candidate": {"subject": "mimo"}},
            "tests": [
                {"id": "smoke", "arms": ["candidate"], "check": "smoke"},
                {
                    "id": "roofline",
                    "arms": ["candidate"],
                    "measure": ["p99_tail_latency_ms", "bit_exact_parity"],
                },
            ],
        },
    }
    pkg_path = tmp_path / "package.json"
    pkg_path.write_text(json.dumps(document))
    payloads = tmp_path / "payloads.json"
    payloads.write_text("{}")
    output = tmp_path / "out"

    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(pkg_path), str(output), str(payloads)])
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    monkeypatch.setattr(
        adapter,
        "run_local_llama_server",
        lambda *_a, **_kw: {
            "decode_tokens_per_second": [120.0, 122.0],
            "prefill_tokens_per_second": [900.0, 910.0],
            "ttft_ms": [12.0, 14.0, 15.0, 16.0, 22.0],
            "ttft_sources": ["server_timings.prompt_ms"] * 5,
            "completions": [{"content": "ok"}],
        },
    )
    assert adapter.main() == 0
    measurement = json.loads((output / "files/measurement-record.json").read_text())
    by_metric = {row["original_metric"]: row for row in measurement["measurements"]}

    assert by_metric["p99_tail_latency_ms"]["measurement_status"] == "measured"
    assert by_metric["p99_tail_latency_ms"]["aggregation"] == "p99"
    assert by_metric["p99_tail_latency_ms"]["unified_metric"] == "p99_tail_latency"
    assert by_metric["p99_tail_latency_ms"]["value"] == 22.0

    # bit_exact_parity was not emitted in live_data -> MUST remain honestly missing & null (never 0)
    assert by_metric["bit_exact_parity"]["measurement_status"] == "missing"
    assert by_metric["bit_exact_parity"]["value"] is None
    assert by_metric["bit_exact_parity"]["unified_metric"] == "bit_exact_parity"


@pytest.mark.parametrize("route", ["ifbench", "oci", "default", "stage1-cpu"])
def test_preflight_leaves_other_routes_alone(source_package, monkeypatch, capsys, route):
    document, package_path = source_package
    if route == "ifbench":
        document["contract"]["document"]["extensions"] = {"factory.ifbench": {"config": "fixture.toml"}}
    elif route == "oci":
        document["release"] = {"document": {"engine": {"manifest": {"sha256": "a" * 64}}}}
    elif route == "stage1-cpu":
        document["contract"]["document"]["extensions"] = {adapter.PAIRED_VERIFICATION_EXTENSION: {}}
    else:
        document["subjects"]["mimo"]["payload"]["format"] = "file"
    package_path.write_text(json.dumps(document))
    resolve = Mock()
    monkeypatch.setattr(lab_source_models, "resolve_source_model", resolve)
    gpu_probe = Mock()
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", gpu_probe)
    assert adapter.preflight(package_path) == 0
    assert capsys.readouterr().out == ""
    resolve.assert_not_called()
    gpu_probe.assert_not_called()


@pytest.mark.parametrize(("mode", "observed", "expected"), [
    ("native_x86_64", "13.2", ""),
    ("native_x86_64", "12.8", "requires CUDA 13.2; worker loaded 12.8"),
    (None, "13.2", "requires an explicitly configured native_x86_64 GPU worker"),
    ("native_x86_64", None, "CUDA library is missing"),
])
def test_bluezone_stage1_preflight_checks_worker_without_preparing_payloads(
    source_package, tmp_path, monkeypatch, capsys, mode, observed, expected,
):
    package, path = source_package
    package["contract"]["document"]["extensions"] = {adapter.PAIRED_VERIFICATION_EXTENSION: {}}
    package["release"] = {"document": {"engine": {"requires": {"native_cuda_series": "13.2"}}}}
    path.write_text(json.dumps(package))
    monkeypatch.setenv("FACTORY_LAB_PROFILE", "bluezone-sm89")
    if mode:
        monkeypatch.setenv("FACTORY_LAB_EXECUTION_MODE", mode)
    else:
        monkeypatch.delenv("FACTORY_LAB_EXECUTION_MODE", raising=False)
    device = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    (tmp_path / f"{device}.lock").touch()
    probe = Mock(return_value={"cuda_series": observed, "device_uuid": device})
    if observed is None:
        probe.side_effect = FileNotFoundError("CUDA library is missing")
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", probe)
    initialize = Mock()
    monkeypatch.setattr(adapter, "_check_cuda_initialization", initialize)
    prepare = Mock()
    monkeypatch.setattr(adapter, "_native_candidate", prepare)

    assert adapter.preflight(path) == (3 if expected else 0)
    output = capsys.readouterr().out
    if expected:
        assert output.startswith("native_gpu_not_ready:")
        assert expected in output
    else:
        assert output == ""
    assert probe.call_count == int(mode is not None)
    assert initialize.call_count == int(not expected)
    prepare.assert_not_called()


@pytest.mark.parametrize("context", [2048.5, True, False, 127, 32769])
def test_native_preflight_rejects_invalid_context_before_resolving_model(source_package, monkeypatch, capsys, context):
    document, package_path = source_package
    document["contract"]["document"]["extensions"] = {"factory.lab-loop": {"context": context}}
    package_path.write_text(json.dumps(document))
    resolve = Mock()
    monkeypatch.setattr(lab_source_models, "resolve_source_model", resolve)
    assert adapter.preflight(package_path) == 3
    assert capsys.readouterr().out.startswith("invalid_native_source_request:")
    resolve.assert_not_called()


@pytest.mark.parametrize("context", [128, "2048", 2048.0, 32768])
def test_native_context_preserves_integer_values(source_package, context):
    document, _ = source_package
    document["contract"]["document"]["extensions"] = {"factory.lab-loop": {"context": context}}
    value = adapter.native_source_context(document)
    assert type(value) is int and value == int(context)


@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("threshold, outcome", [(7.0, "completed"), (7.01, "failed")])
def test_decode_threshold_has_same_verdict_for_native_and_local_engines(source_package, tmp_path, monkeypatch,
                                                                      native, threshold, outcome):
    document, package_path = source_package
    document["contract"]["document"]["extensions"] = {"factory.lab-loop": {"min_decode_tps": threshold}}
    if native:
        model = tmp_path / "model.gguf"
        model.write_bytes(b"GGUF")
        monkeypatch.setenv("FACTORY_LAB_MIMO_MODEL", str(model))
        build = Mock(return_value={"app": str(tmp_path), "head_tree": "a" * 40,
                                   "executable_sha256": "c" * 64, "warm": False})
        monkeypatch.setattr(lab_build, "assemble", build)
    else:
        document["subjects"] = {}
    package_path.write_text(json.dumps(document))
    launch = Mock(return_value={"completions": [{"content": "answer"}], "decode_tokens_per_second": [6.0, 7.0, 9.0]})
    monkeypatch.setattr(adapter, "run_local_llama_server", launch)

    report, telemetry, _ = _run(source_package, tmp_path, monkeypatch, source=native)
    assert report["outcome"] == outcome
    assert report["results"][0]["value"] == 7
    assert report["checks"][0]["verdict"] == ("pass" if outcome == "completed" else "fail")
    if outcome == "failed":
        assert "7.00 < threshold 7.01" in report["summary"]
        if native:
            assert telemetry["execution"]["failure_reason"] == "decode_below_threshold"


@pytest.mark.parametrize("outcome", ["completed", "build_failed", "model_changed"])
def test_native_runtime_uses_resolved_model_and_preserves_inherited_libraries(source_package, tmp_path, monkeypatch, outcome):
    document, package_path = source_package
    document["contract"]["document"]["subject"] = {"model": {"name": "requested-model"}}
    package_path.write_text(json.dumps(document))
    model = lab_source_models.SourceModel("verified-model", tmp_path / "verified.gguf", ("--no-warmup",),
                                          ("/runtime/lib",), "b" * 64)
    current_model = replace(model, model_id="another-model") if outcome == "model_changed" else model
    monkeypatch.setattr(lab_source_models, "resolve_source_model", Mock(side_effect=[model, current_model]))
    monkeypatch.setenv("LD_LIBRARY_PATH", "/inherited/lib")
    monkeypatch.setenv("LLAMA_ARG_HF_REPO", "other-model")
    build = Mock(return_value={"app": str(tmp_path), "head_tree": "a" * 40, "executable_sha256": "c" * 64, "warm": False})
    if outcome == "build_failed":
        build.side_effect = lab_build.BuildError("compiler failed")
    launch = Mock(return_value={"completions": [{"content": "answer"}], "decode_tokens_per_second": [7.0]})
    monkeypatch.setattr(lab_build, "assemble", build)
    monkeypatch.setattr(adapter, "run_local_llama_server", launch)

    report, telemetry, measurement = _run(source_package, tmp_path, monkeypatch)
    assert report["setup"]["profile"] == "cpu-local"
    assert "profile=cpu-local" in report["sections"]["setup"]
    assert telemetry["execution"]["resolved_model"] == "verified-model"
    assert telemetry["execution"]["model_pack_sha256"] == model.sha256
    assert measurement["run_context"]["requested_model"] == "requested-model"
    if outcome == "build_failed":
        assert report["outcome"] == "failed"
        assert report["checks"][0]["verdict"] == "not_run"
        assert telemetry["execution"]["failure_kind"] == "build"
        assert telemetry["execution"]["failure_stage"] == "build"
        assert measurement["run_context"]["model"] is None
        launch.assert_not_called()
    elif outcome == "model_changed":
        assert report["outcome"] == "failed"
        assert report["builds"]["mimo"]["head_tree"] == "a" * 40
        assert telemetry["execution"]["failure_kind"] == "configuration"
        assert telemetry["execution"]["failure_reason"] == "native_model_changed"
        assert measurement["run_context"]["model"] is None
        launch.assert_not_called()
    else:
        assert report["outcome"] == "completed"
        assert report["builds"]["mimo"]["head_tree"] == "a" * 40
        assert report["checks"][0]["verdict"] == "pass"
        assert measurement["run_context"]["model"] == "verified-model"
        assert launch.call_args.args[:2] == (model.path, tmp_path / "llama-server")
        assert launch.call_args.kwargs["extra"] == model.launch_args
        assert launch.call_args.kwargs["env"]["LD_LIBRARY_PATH"] == f"{tmp_path}:/runtime/lib:/inherited/lib"
        assert "LLAMA_ARG_HF_REPO" not in launch.call_args.kwargs["env"]


def test_native_smoke_with_missing_measurement_returns_a_valid_partial_report(source_package, tmp_path, monkeypatch):
    document, package_path = source_package
    contract = {"id": "contract", "sha256": "a" * 64}
    document["contract"].update(contract)
    document["package_id"] = "package"
    document["lab_task"]["lab_task_id"] = "task"
    head_tree = "a" * 40
    document["subjects"]["mimo"]["payload"]["head_tree"] = head_tree
    package_path.write_text(json.dumps(document))

    model = tmp_path / "mimo.gguf"
    model.write_bytes(b"GGUF")
    monkeypatch.setenv("FACTORY_LAB_MIMO_MODEL", str(model))
    monkeypatch.setattr(lab_build, "assemble", Mock(return_value={
        "app": str(tmp_path), "head_tree": head_tree, "executable_sha256": "c" * 64, "warm": False,
    }))
    monkeypatch.setattr(adapter, "run_local_llama_server", Mock(return_value={
        "completions": [{"content": "answer"}], "decode_tokens_per_second": [],
    }))

    report, _, measurement = _run(source_package, tmp_path, monkeypatch)
    assert report["outcome"] == measurement["run_context"]["outcome"] == "partial"
    assert report["checks"][0]["verdict"] == "pass"
    assert report["not_run"] == [{"test_id": "measure", "reason": "No samples captured for decode_tokens_per_second"}]
    assert "decode=unavailable" in report["summary"]
    assert "partially completed" in report["summary"]
    report.update(schema="factory.lab-report/1", request_id="request", package_id="package",
                  lab_task_id="task", contract=contract, lab={"name": "lab", "kind": "command"}, files=[])
    assert report_problems(report, document) == []


@pytest.fixture
def admitted_oci_pack(tmp_path, monkeypatch):
    view = tmp_path / "pack"
    first = view / "nested" / "z-first.gguf"
    second = view / "a-second.gguf"
    first.parent.mkdir(parents=True)
    first.write_bytes(b"GGUFfirst")
    second.write_bytes(b"GGUFsecond")
    pack, _ = release.pack_section(files=[first, second], root=view)
    document = {"pack": pack}
    receipt = tmp_path / "admitted.json"

    def admit():
        receipt.write_text(json.dumps({"decision": "admitted", "release_digest": release.digest_of(document),
                                       "pack": dict(release.pack_identity(pack), view=str(view))}))

    admit()
    monkeypatch.setenv("FACTORY_LAB_PACK_DIR", str(view))
    monkeypatch.setenv("FACTORY_LAB_ADMISSION", str(receipt))
    return document, first, second, admit


def test_oci_uses_the_first_sealed_model_not_sorted_local_files(admitted_oci_pack, tmp_path):
    document, first, second, _ = admitted_oci_pack
    mounts, _, argv, meta = adapter._resolve_launch_spec(document, tmp_path / "fallback.gguf", 99, 8179)
    assert mounts == ["-v", f"{second.parent}:/pack:ro"]
    assert argv[:2] == ["-m", f"/pack/{first.relative_to(second.parent).as_posix()}"]
    assert meta["pack_dir_mounted"] == str(second.parent)


def test_oci_loader_failure_names_the_missing_dependency(source_package, tmp_path, monkeypatch):
    release_file = tmp_path / "release.json"
    release_file.write_text(json.dumps({"document": {"engine": {"manifest": {"digest": "fixture"}}}}))
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(release_file))

    def fail_oci(_release, _request, _model, _prompts, _n_predict, _ngl, log_path, **_kwargs):
        log_path.write_text("llama-server: error while loading shared libraries: libfoo.so: "
                            "cannot open shared object file: No such file or directory\n")
        raise RuntimeError("Container exited early")

    monkeypatch.setattr(adapter, "run_docker_oci_engine", fail_oci)
    report, telemetry, _ = _run(source_package, tmp_path, monkeypatch, source=False)
    assert report["outcome"] == "failed"
    assert "missing runtime library libfoo.so" in report["summary"]
    assert telemetry["execution"]["failure_reason"] == "missing_runtime_dependency"
    assert telemetry["execution"]["missing_library"] == "libfoo.so"


@pytest.mark.parametrize("problem", ["missing_view", "missing_entrypoint", "wrong_size", "wrong_release"])
def test_oci_pack_failure_stops_before_loading_the_image(admitted_oci_pack, tmp_path, monkeypatch, problem):
    document, first, _, _ = admitted_oci_pack
    if problem == "missing_view":
        monkeypatch.delenv("FACTORY_LAB_PACK_DIR")
    elif problem == "missing_entrypoint":
        first.unlink()
    elif problem == "wrong_size":
        first.write_bytes(b"GGUFpartial file")
    else:
        document["pack"]["first"] = "other.gguf"
    load_image = Mock()
    monkeypatch.setattr(adapter, "ensure_oci_image_loaded", load_image)
    with pytest.raises(ValueError, match="admitted pack"):
        adapter.run_docker_oci_engine(document, "request", tmp_path / "stock.gguf", ["prompt"], 8, 99,
                                      tmp_path / "server.log")
    load_image.assert_not_called()


def test_oci_keeps_the_explicit_model_argument_with_a_custom_pack_mount(admitted_oci_pack, tmp_path):
    document, _, second, admit = admitted_oci_pack
    document["launch"] = release.launch_section({"candidate": {
        "argv": ["/usr/bin/llama-server", "--model={pack}/" + second.name, "--host", "ignored", "--port=8178"],
        "mounts": [{"role": "pack", "target": "/weights", "readonly": True}],
        "env": {"TEST_OPTION": "enabled"},
    }})
    admit()
    mounts, env, argv, _ = adapter._resolve_launch_spec(document, tmp_path / "fallback.gguf", 99, 8179)
    assert mounts == ["-v", f"{second.parent}:/weights:ro"]
    assert env == ["-e", "TEST_OPTION=enabled"]
    assert argv == [f"--model=/weights/{second.name}", "--host", "127.0.0.1", "--port", "8179"]


def test_packless_oci_ignores_staged_files_from_another_release(admitted_oci_pack, tmp_path):
    stock = tmp_path / "stock" / "local.gguf"
    mounts, _, argv, meta = adapter._resolve_launch_spec({}, stock, 99, 8179)
    assert mounts == ["-v", f"{stock.parent}:/models:ro"]
    assert argv[:2] == ["-m", "/models/local.gguf"]
    assert meta["pack_dir_mounted"] is None


@pytest.mark.parametrize("explicit", [False, True])
def test_legacy_local_stock_model_and_binary_can_be_set_by_operator(source_package, tmp_path, monkeypatch, explicit):
    document, package_path = source_package
    document["subjects"] = {}
    model, binary = tmp_path / "local-stock.gguf", tmp_path / "local-server"
    monkeypatch.setenv("FACTORY_LAB_STOCK_MODEL", str(model))
    monkeypatch.setenv("FACTORY_LAB_STOCK_LLAMA_SERVER", str(binary))
    if explicit:
        model, binary = tmp_path / "sealed-model.gguf", tmp_path / "sealed-server"
        document["contract"]["document"]["extensions"] = {
            "factory.lab-loop": {"model_path": str(model), "llama_server": str(binary)},
        }
    package_path.write_text(json.dumps(document))
    launch = Mock(return_value={"completions": [{"content": "answer"}], "decode_tokens_per_second": [7.0]})
    monkeypatch.setattr(adapter, "run_local_llama_server", launch)
    report, _, _ = _run(source_package, tmp_path, monkeypatch, source=False)
    assert report["outcome"] == "completed"
    assert launch.call_args.args[:2] == (model, binary)


@pytest.fixture
def compiled_oci_requests(source_package, tmp_path, monkeypatch):
    document, package_path = source_package
    input_dir = tmp_path / "inputs" / "workload"
    input_dir.mkdir(parents=True)
    monkeypatch.setenv("FACTORY_LAB_INPUTS", str(input_dir.parent))
    benchmark = {"ref": "llama-server", "sha256": hashlib.sha256(Path(adapter.__file__).read_bytes()).hexdigest()}
    contract = {
        "contract_id": "compiled-fixture", "schema": "factory.contract/2", "target": {"profile": "spark-gb10"},
        "measurement": {"metrics": {"decode_rate": {"unit": "tokens/s"}}}, "inputs": {},
        "workload": {"tool": "llama-server", "requests": []},
    }
    document["contract"] = {"id": "compiled-fixture", "document": contract, "sha256": "a" * 64}
    document["package_id"] = "execution-package"
    identity = {"v2_request_id": "compiled-intake", "v2_package_id": "compiled-package"}
    document["origin"] = identity
    document["subjects"] = {}
    plan = document["lab_task"]
    plan["lab_task_id"] = "compiled-run"
    plan["tests"] = []
    pinned_tests = []
    assets = []
    for key, prompt, tokens, repeats, profiled in (
        ("short", "First fixed prompt", 4, 2, False),
        ("long", "Second distinct fixed prompt", 9, 3, False),
        ("profile", "Profile workload", 7, 7, True),
    ):
        ref = f"input-{key}"
        asset = input_dir / ref
        asset.write_text(prompt, encoding="utf-8")
        digest = hashlib.sha256(asset.read_bytes()).hexdigest()
        contract["inputs"][ref] = {"sha256": digest, "size": asset.stat().st_size, "media_type": "text/plain"}
        assets.append({"name": ref, "sha256": digest, "size": asset.stat().st_size})
        contract["workload"]["requests"].append({
            "id": key, "input": ref, "params": {"n_predict": tokens, "seed": 7, "temperature": 0},
        })
        plan["tests"].append({"id": key, "arms": ["candidate"], "measure": ["decode_rate"], "requests": [key],
                              "repeats": repeats})
        pinned_tests.append({"id": key, "profiled": profiled, "workload": {"ref": ref, "sha256": digest},
                             "benchmark": dict(benchmark), "repeats": repeats})
    plan["extensions"] = {"factory.lab-package-v2": {**identity, "tests": pinned_tests}}
    release_doc = {"engine": {"manifest": {"digest": "sha256:" + "f" * 64}}, "workload": {"assets": assets},
                   "pack": {"first": "verified.gguf"}}
    release_path = tmp_path / "release.json"
    release_path.write_text(json.dumps({"document": release_doc, "digest": release.digest_of(release_doc)}))
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(release_path))
    package_path.write_text(json.dumps(document))
    return source_package, input_dir


def test_compiled_oci_tests_use_their_own_pinned_requests_and_repeats(compiled_oci_requests, tmp_path, monkeypatch):
    package, _ = compiled_oci_requests
    calls = []

    def launch(_release, _request, _model, _prompts, _n_predict, _ngl, log_path, *, pinned_requests):
        one, = pinned_requests
        calls.append((one, log_path))
        count, repeats = one["payload"]["n_predict"], one["repeats"]
        return {"requests": {one["id"]: {"decode_tokens_per_second": [float(count)] * repeats,
                                         "completions": [{"content": "answer"}] * repeats}}}, {
            "execution_mode": "docker_oci",
        }

    monkeypatch.setattr(adapter, "run_docker_oci_engine", launch)
    report, _, measurement = _run(package, tmp_path, monkeypatch, source=False)
    resolved = [(row["id"], row["payload"]["prompt"], row["payload"]["n_predict"], row["repeats"]) for row, _ in calls]
    assert resolved == [("short", "First fixed prompt", 4, 2), ("long", "Second distinct fixed prompt", 9, 3)]
    assert calls[0][1] != calls[1][1]
    assert [(row["test_id"], row["request"], row["samples"]) for row in report["results"]] == [
        ("short", "short", [4.0, 4.0]), ("long", "long", [9.0, 9.0, 9.0]),
    ]
    skipped, = report["not_run"]
    assert skipped["test_id"] == "profile" and "profil" in skipped["reason"].lower()
    assert report["outcome"] == "partial"
    assert {row["test_id"]: row["sample_count"] for row in measurement["measurements"]} == {
        "short": 2, "long": 3, "profile": 0,
    }


@pytest.mark.parametrize("mismatch", ["workload", "benchmark"])
def test_compiled_oci_refuses_a_digest_mismatch_without_launching_test(compiled_oci_requests, tmp_path, monkeypatch, mismatch):
    package, input_dir = compiled_oci_requests
    document, package_path = package
    plan = document["lab_task"]
    plan["tests"] = plan["tests"][:1]
    extension = plan["extensions"]["factory.lab-package-v2"]
    extension["tests"] = extension["tests"][:1]
    if mismatch == "workload":
        (input_dir / "input-short").write_text("Tampered prompt", encoding="utf-8")
    else:
        extension["tests"][0]["benchmark"]["sha256"] = "0" * 64
    package_path.write_text(json.dumps(document))
    launch = Mock()
    monkeypatch.setattr(adapter, "run_docker_oci_engine", launch)
    report, _, _ = _run(package, tmp_path, monkeypatch, source=False)
    launch.assert_not_called()
    assert report["results"] == []
    assert report["outcome"] in ("partial", "failed")
    skipped, = report["not_run"]
    assert skipped["test_id"] == "short" and mismatch in skipped["reason"].lower()


def test_pinned_benchmark_calls_every_request_and_repeat(monkeypatch):
    seen = []
    monkeypatch.setattr(adapter, "_wait_for_server", lambda *_: None)

    def complete(port, payload):
        assert port == 8179
        seen.append(dict(payload))
        return {"content": "answer", "tokens_evaluated": 3, "timings": {"predicted_per_second": len(seen)}}, None, 5

    monkeypatch.setattr(adapter, "_pinned_completion", complete)
    short = {"prompt": "same pinned short text", "n_predict": 2, "seed": 7, "temperature": 0}
    long = {"prompt": "different sealed text", "n_predict": 3, "cache_prompt": False}
    requests = [
        {"id": "short", "payload": short, "expect": {"rendered_prompt_tokens": 3}, "repeats": 2},
        {"id": "long", "payload": long, "expect": {}, "repeats": 3},
    ]
    live = adapter._benchmark_pinned_server(8179, requests, lambda: None, adapter.time.monotonic())
    assert seen == [short, short, long, long, long]
    assert live["requests"]["short"]["decode_tokens_per_second"] == [1, 2]
    assert live["requests"]["long"]["decode_tokens_per_second"] == [3, 4, 5]
    assert "client_ttft_ms" not in live["requests"]["short"]


@pytest.mark.parametrize("failure", [None, "short_output", "truncated", "cache", "token_timing", "model"])
def test_bluezone_screening_benchmarks_and_retains_a_complete_panel(
    compiled_oci_requests, tmp_path, monkeypatch, failure,
):
    from jiuwenswarm.factory.lab_screening import PERFORMANCE_METRICS

    (package, path), _ = compiled_oci_requests
    contract = package["contract"]["document"]
    contract["measurement"]["metrics"] = {metric: {"unit": unit} for metric, unit in PERFORMANCE_METRICS.items()}
    contract["target"]["profile"] = "bluezone-sm89"
    plan = package["lab_task"]
    prompts = ["First held-out prompt", "Second held-out prompt", "Third held-out prompt"]
    lengths = dict(zip(prompts, (512, 2048, 8192), strict=True))
    pin = {"ref": "held-out", "sha256": release.digest_of(prompts)}
    contract["inputs"] = {"held-out": {"sha256": pin["sha256"]}}
    requests = contract["workload"]["requests"] = [
        {"id": f"prompt-{n}", "input": pin["ref"], "expect": {"rendered_prompt_tokens": size},
         "params": {"prompt": prompt, "n_predict": 256, "temperature": 0, "stream": True,
                    "cache_prompt": False, "ignore_eos": True}}
        for n, (prompt, size) in enumerate(lengths.items(), 1)
    ]
    plan["tests"] = [{
        "id": "held-out", "arms": ["stock", "candidate"], "compare": {"base": "stock", "candidate": "candidate"},
        "measure": list(PERFORMANCE_METRICS), "requests": [request["id"] for request in requests], "repeats": 5,
    }]
    test = plan["extensions"]["factory.lab-package-v2"]["tests"][0]
    test.update(id="held-out", workload=pin, repeats=5)
    plan["extensions"]["factory.lab-package-v2"]["tests"] = [test]
    plan["extensions"]["factory.wave-comparison"] = {
        "gate_policy": "bit_exact", "baseline": {"id": "stock"}, "screening_stage": "stage2b",
    }
    release_path = tmp_path / "release.json"
    wrapper = json.loads(release_path.read_text())
    wrapper["document"]["engine"]["requires"] = {"native_cuda_series": "13.2"}
    wrapper["document"]["launch"] = {"arms": {"stock": {}, "candidate": {}}}
    wrapper["digest"] = release.digest_of(wrapper["document"])
    release_path.write_text(json.dumps(wrapper))
    package["release"] = wrapper
    launches = []
    completions = []
    device = "GPU-fixture"

    def complete(_port, payload):
        assert payload["stream"] is True and payload["cache_prompt"] is False
        completions.append(payload)
        size, output = lengths[payload["prompt"]], payload["n_predict"]
        measured = output > 1
        return {
            "content": "answer",
            "tokens_evaluated": size,
            "tokens_predicted": output - int(measured and failure == "short_output"),
            "token_ids": [1] * output,
            "truncated": measured and failure == "truncated",
            "stop_type": "limit",
            "first_token_id_ms": 10,
            "last_token_id_ms": 10 if measured and failure == "token_timing" else 510,
            "timings": {"prompt_n": size, "cache_n": int(measured and failure == "cache"),
                        "predicted_per_second": 999},
        }, 10, 520

    def launch(*_args, pinned_requests, arm_name, screening_stage, screening_context, **_kwargs):
        launches.append(arm_name)
        assert screening_stage == "stage2b" and screening_context == 8192 + 256 + 32
        live = adapter._benchmark_pinned_server(8179, pinned_requests, lambda: None, adapter.time.monotonic(),
                                                screening_stage=screening_stage)
        live.update(peak_memory=[4_000_000_000], peak_memory_boundary="nvidia_smi_sampled_process_vram")
        return live, {
            "model_member": "different.gguf" if failure == "model" and arm_name == "candidate" else "verified.gguf",
            "native_gpu": {"device_uuid": device, "offloaded_layers": 40},
            "peak_memory_bytes": 4_000_000_000, "peak_memory_boundary": live["peak_memory_boundary"],
        }

    monkeypatch.setattr(adapter, "_wait_for_server", lambda *_: None)
    monkeypatch.setattr(adapter, "_pinned_completion", complete)
    monkeypatch.setattr(adapter, "_native_candidate", lambda *_args, **_kwargs: (None, None))
    monkeypatch.setattr(adapter, "run_native_x86_engine", launch)
    monkeypatch.setattr(adapter, "gpu_telemetry", lambda: {})
    output = tmp_path / "out"
    assert adapter._run_package(package, path, output, None, "bluezone-sm89", gpu={"device_uuid": device}) == 0
    report = json.loads((output / "report.json").read_text())
    if failure is not None:
        assert report["outcome"] == "failed"
        assert report["results"] == []
        assert report["not_run"][0]["reason"].startswith("compiled_test_execution_failed")
        return
    assert report["outcome"] == "completed"
    assert launches == ["stock", "candidate"]
    assert len(completions) == 2 * (1 + 3 * 5)
    raw = json.loads((output / "files/summary.json").read_text())
    arms = raw["live"]["compiled_tests"]["held-out"]["arms"]
    for arm in arms.values():
        assert arm["peak_memory"] == [4_000_000_000]
        longest = arm["requests"]["prompt-3"]["completions"]
        assert [sample["repeat"] for sample in longest] == [1, 2, 3, 4, 5]
        assert all(sample["tokens_evaluated"] == 8192 and sample["tokens_predicted"] == 256
                   and sample["client_ttft_ms"] == 10 and sample["decode_tokens_per_second"] == 510
                   for sample in longest)
    assert {row["value"] for row in report["results"] if row["metric"] == "decode_tokens_per_second"} == {510}


def test_compiled_oci_does_not_report_an_incomplete_sample_set(compiled_oci_requests, tmp_path, monkeypatch):
    package, _ = compiled_oci_requests
    launch = Mock(side_effect=[
        ({"requests": {"short": {"decode_tokens_per_second": [4.0], "completions": [{"content": "ok"}] * 2}}}, {}),
        ({"requests": {"long": {"decode_tokens_per_second": [9.0] * 3, "completions": [{"content": "ok"}] * 3}}}, {}),
    ])
    monkeypatch.setattr(adapter, "run_docker_oci_engine", launch)
    report, _, _ = _run(package, tmp_path, monkeypatch, source=False)
    assert report["outcome"] == "partial"
    assert [row["test_id"] for row in report["results"]] == ["long"]
    skipped = {row["test_id"]: row["reason"] for row in report["not_run"]}
    assert skipped["short"].startswith("incomplete_pinned_measurement:")
    raw = json.loads((tmp_path / "out" / "files" / "summary.json").read_text())
    assert raw["live"]["compiled_tests"]["short"]["requests"]["short"]["decode_tokens_per_second"] == [4.0]


@pytest.fixture
def bluezone_native_binary(tmp_path, monkeypatch):
    binary = tmp_path / "llama-server"
    binary.write_bytes(b"sealed test binary")
    binary.chmod(0o700)
    digest = hashlib.sha256(binary.read_bytes()).hexdigest()
    monkeypatch.setenv("FACTORY_LAB_NATIVE_BINARY", str(binary))
    monkeypatch.delenv("FACTORY_LAB_STOCK_BINARY", raising=False)
    document = {
        "engine": {
            "platform": {"os": "linux", "architecture": "amd64"},
            "requires": {"cuda": "13.2", "sm": "89"},
            "executable": {"sha256": digest},
        },
    }
    return binary, digest, document


def test_bluezone_candidate_only_preparation_checks_the_sealed_binary(
    bluezone_native_binary, tmp_path, monkeypatch,
):
    binary, digest, document = bluezone_native_binary
    gpu = {"device_uuid": "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"}
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", lambda: gpu)

    launch = adapter.prepare_native_pair(document, directory=tmp_path, native_gpu=True)
    assert launch.keywords == {"binaries": {None: (binary, digest)}, "gpu": gpu, "sealed_gpu_launch": True}
    with pytest.raises(ValueError, match="FACTORY_LAB_STOCK_BINARY"):
        adapter.prepare_native_pair(document, "sha256:" + "a" * 64, directory=tmp_path, native_gpu=True)
    with pytest.raises(ValueError, match="requires a CPU engine"):
        adapter.prepare_native_pair(document, directory=tmp_path)
    document["engine"]["executable"]["sha256"] = "a" * 64
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        adapter.prepare_native_pair(document, directory=tmp_path, native_gpu=True)


def test_bluezone_preparation_matches_the_sealed_cuda_series(bluezone_native_binary, tmp_path, monkeypatch):
    _, _, document = bluezone_native_binary
    document["engine"]["requires"]["native_cuda_series"] = "13.2"
    probe = Mock(return_value={"cuda_series": "12.8"})
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", probe)
    monkeypatch.delenv("FACTORY_LAB_EXECUTION_MODE", raising=False)
    with pytest.raises(ValueError, match="explicitly configured native_x86_64 GPU worker"):
        adapter.prepare_native_pair(document, directory=tmp_path, native_gpu=True)
    probe.assert_not_called()

    monkeypatch.setenv("FACTORY_LAB_EXECUTION_MODE", "native_x86_64")
    with pytest.raises(ValueError, match=r"requires CUDA 13\.2; worker loaded 12\.8"):
        adapter.prepare_native_pair(document, directory=tmp_path, native_gpu=True)
    probe.return_value["cuda_series"] = "13.2"
    runner = adapter.prepare_native_pair(document, directory=tmp_path, native_gpu=True)
    assert runner.keywords["gpu"]["cuda_series"] == "13.2"


def test_bluezone_gpu_preparation_reads_the_worker_device_and_runtime(tmp_path, monkeypatch):
    import ctypes

    device = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    libcudart = tmp_path / "libcudart.so.13.2.51"
    libcudart.touch()
    (tmp_path / "libcudart.so").symlink_to(libcudart.name)
    monkeypatch.setenv("FACTORY_LAB_NATIVE_GPU_DEVICE", device)
    monkeypatch.setenv("FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH", str(tmp_path))
    inspect = Mock(return_value=f"{device}, 8.9, 595.10.1\n")
    monkeypatch.setattr(adapter.subprocess, "check_output", inspect)
    runtime = Mock()

    def get_version(pointer):
        pointer._obj.value = 13020
        return 0

    runtime.cudaRuntimeGetVersion.side_effect = get_version
    load = Mock(return_value=runtime)
    monkeypatch.setattr(ctypes, "CDLL", load)

    observed = adapter._native_bluezone_gpu()
    assert observed["device_uuid"] == device
    assert observed["compute_capability"] == "8.9"
    assert observed["runtime_version_code"] == 13020
    assert observed["cuda_series"] == "13.2"
    assert observed["runtime_library"] == libcudart.name
    assert device in inspect.call_args.args[0]
    load.assert_called_once_with(str(libcudart))

    inspect.return_value = f"{device}, 12.1, 595.10.1\n"
    with pytest.raises(ValueError, match="SM89"):
        adapter._native_bluezone_gpu()


@pytest.mark.parametrize("layers", [18, 0])
def test_bluezone_native_gpu_launch_requires_real_offload(
    bluezone_native_binary, tmp_path, monkeypatch, layers,
):
    binary, digest, document = bluezone_native_binary
    device = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    libraries = tmp_path / "cuda"
    gpu = {"device_uuid": device, "library_dir": str(libraries)}
    document["launch"] = {"arms": {"candidate": {"argv": ["-ngl", "18"]}}}
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    monkeypatch.setenv("LD_PRELOAD", "/different/library.so")
    monkeypatch.setattr(adapter, "free_port", lambda: 8179)
    monkeypatch.setattr(adapter, "await_server", lambda *_: None)
    measure = Mock(return_value={})

    def run_process(argv, port, log_path, env, run, *, cuda):
        assert cuda
        assert argv[argv.index("-ngl") + 1] == "18"
        # Stage 1 also needs the trace-level layer count before serving the first request.
        assert argv[argv.index("-lv") + 1] == "4"
        assert env["CUDA_VISIBLE_DEVICES"] == device
        assert env["LD_LIBRARY_PATH"] == f"{libraries}:{binary.parent}"
        assert "LD_PRELOAD" not in env
        logs = lambda: (f"load_tensors: offloaded {layers}/23 layers to GPU",)
        return run(port, lambda: None, logs, lambda: None), 100, 200

    monkeypatch.setattr(adapter, "_run_llama_process", run_process)
    args = (document, "test-request", tmp_path / "model.gguf", [], 0, 0, tmp_path / "server.log")
    options = dict(binaries={None: (binary, digest)}, gpu=gpu, benchmark=measure, sealed_gpu_launch=True)
    if not layers:
        with pytest.raises(ValueError, match="did not confirm positive CUDA layer offload"):
            adapter.run_native_x86_engine(*args, **options)
        measure.assert_not_called()
        return
    _, launch = adapter.run_native_x86_engine(*args, **options)
    measure.assert_called_once()
    assert launch["native_gpu"]["offloaded_layers"] == layers
    assert launch["native_gpu"]["device_uuid"] == device
    assert launch["executable_sha256"] == digest
    assert launch["peak_memory_boundary"] == "nvidia_smi_sampled_process_vram"



@pytest.mark.parametrize("stage1", [False, True])
def test_bluezone_command_holds_one_physical_lease_for_the_complete_run(
    tmp_path, monkeypatch, stage1,
):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    device = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    other = "GPU-8541770f-4028-4dfb-ae75-2bfa84526470"
    for uuid in (device, other):
        (tmp_path / f"{uuid}.lock").touch()
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("FACTORY_LAB_PROFILE", "bluezone-sm89")
    monkeypatch.setenv("FACTORY_LAB_NATIVE_GPU_DEVICE", device)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "0,1")
    gpu = {"device_uuid": device}
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", lambda: gpu)
    package = tmp_path / "package.json"
    extensions = ({adapter.PAIRED_VERIFICATION_EXTENSION: {}} if stage1 else {})
    package.write_text(json.dumps({"contract": {"document": {"extensions": extensions}}}))
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(package), str(tmp_path / "output")])

    def run_package(*args, gpu):
        assert gpu["device_uuid"] == device
        with pytest.raises(RuntimeError, match="already reserved"), gpu_locks([device]):
            pytest.fail("The worker lost its lease")
        with gpu_locks([other]):
            return 0

    monkeypatch.setattr(adapter, "_run_package", run_package)
    assert adapter.main() == 0
    with gpu_locks([device]):
        pass


def test_bluezone_preflight_does_not_initialize_a_busy_gpu(tmp_path, monkeypatch, capsys):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    device = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    (tmp_path / f"{device}.lock").touch()
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("FACTORY_LAB_PROFILE", "bluezone-sm89")
    monkeypatch.setenv("FACTORY_LAB_NATIVE_GPU_DEVICE", device)
    monkeypatch.setattr(adapter, "_native_bluezone_gpu", lambda: {"device_uuid": device})
    initialize = Mock()
    monkeypatch.setattr(adapter, "_check_cuda_initialization", initialize)
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"contract": {"document": {}}, "lab_task": {}}))

    with gpu_locks([device]):
        assert adapter.preflight(package) == 3
    assert "native_gpu_not_ready:" in capsys.readouterr().out
    initialize.assert_not_called()


def test_bluezone_compiled_preflight_initializes_each_selected_legacy_gpu(tmp_path, monkeypatch, capsys):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    first = "GPU-8541770f-4028-4dfb-ae75-2bfa8452646f"
    second = "GPU-8541770f-4028-4dfb-ae75-2bfa84526470"
    for uuid in (first, second):
        (tmp_path / f"{uuid}.lock").touch()
    monkeypatch.setenv("FACTORY_GPU_LOCK_DIR", str(tmp_path))
    monkeypatch.setenv("FACTORY_LAB_PROFILE", "bluezone-sm89")
    monkeypatch.delenv("FACTORY_LAB_NATIVE_GPU_DEVICE", raising=False)
    monkeypatch.setenv("CUDA_VISIBLE_DEVICES", "1,0")
    monkeypatch.setenv("LD_PRELOAD", "/unexpected/library.so")
    monkeypatch.setattr(adapter.subprocess, "check_output", lambda *_a, **_kw:
                        f"{second}, 00000000:20:00.0, 8.9\n{first}, 00000000:10:00.0, 8.9\n")
    package = tmp_path / "package.json"
    package.write_text(json.dumps({
        "contract": {"document": {}},
        "lab_task": {"extensions": {"factory.lab-package-v2": {}}},
    }))

    def run(argv, *, env, capture_output, text, timeout):
        assert argv[-1] == "2"
        assert env["CUDA_VISIBLE_DEVICES"] == f"{second},{first}"
        assert env["CUDA_DEVICE_ORDER"] == "PCI_BUS_ID"
        assert "LD_PRELOAD" not in env
        for gpu in (first, second):
            with pytest.raises(RuntimeError, match="already reserved"), gpu_locks([gpu]):
                pytest.fail("Preflight initialized a GPU without a lease")
        return adapter.subprocess.CompletedProcess(argv, 1, stderr="CUDA context initialization failed (46)")

    monkeypatch.setattr(adapter.subprocess, "run", run)
    assert adapter.preflight(package) == 3
    assert "native_gpu_not_ready: CUDA initialization failed" in capsys.readouterr().out
    with gpu_locks([first, second]):
        pass


@pytest.mark.parametrize("fail", [False, True])
def test_cuda_runtime_probe_initializes_the_selected_devices(monkeypatch, fail):
    import ctypes

    runtime = Mock()

    def count(pointer):
        pointer._obj.value = 2
        return 0

    runtime.cudaGetDeviceCount.side_effect = count
    runtime.cudaSetDevice.return_value = 0
    runtime.cudaFree.side_effect = [0, 46 if fail else 0]
    monkeypatch.setattr(ctypes, "CDLL", lambda _: runtime)
    monkeypatch.setattr(sys, "argv", ["-c", "libcudart.so", "2"])
    if fail:
        with pytest.raises(SystemExit, match="CUDA context initialization on device 1 returned 46"):
            exec(adapter._CUDA_INITIALIZATION_PROBE, {})
    else:
        exec(adapter._CUDA_INITIALIZATION_PROBE, {})
    assert [call.args for call in runtime.cudaSetDevice.call_args_list] == [(0,), (1,)]
    assert runtime.cudaFree.call_count == 2



@pytest.mark.parametrize(("extensions", "problem"), [
    ({"factory.ifbench": {"config": "sealed.toml"}}, "Live IFBench config"),
    ({"factory.ifbench": {"bundle": "/bundle"}, "factory.sol-execbench": {}}, "Live SOL-ExecBench"),
    ({"factory.ifbench": {"bundle": "/bundle"}}, None),
])
def test_bluezone_only_accepts_ifbench_evidence_import_without_gpu_pins(
    tmp_path, monkeypatch, capsys, extensions, problem,
):
    package = tmp_path / "package.json"
    package.write_text(json.dumps({"contract": {"document": {"extensions": extensions}}}))
    monkeypatch.setenv("FACTORY_LAB_PROFILE", "bluezone-sm89")
    monkeypatch.setattr(sys, "argv", [str(adapter.__file__), str(package), str(tmp_path / "out")])
    lease = Mock()
    monkeypatch.setattr(adapter, "_bluezone_execution", lease)
    run_package = Mock(return_value=0)
    monkeypatch.setattr(adapter, "_run_package", run_package)

    if problem:
        assert adapter.preflight(package) == 3
        assert problem in capsys.readouterr().out
        with pytest.raises(ValueError, match=problem):
            adapter.main()
        run_package.assert_not_called()
    else:
        assert adapter.preflight(package) == 0
        assert adapter.main() == 0
        run_package.assert_called_once()
    lease.assert_not_called()
