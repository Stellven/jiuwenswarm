"""A real CPU process for identity checks; the Manager export subprocess boundary is mocked."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import time
from unittest import mock

import pytest

from jiuwenswarm.lab_agent import docker_backend, profile_binding


def sealed():
    image = "fixture/engine@sha256:" + "2" * 64
    binding = dict(case="profile", engine_image=image, profile_image=image,
                   client_image="fixture/client@sha256:" + "3" * 64, executable_sha256="1" * 64, nsys_version="2025.3.2")
    case = dict(id="profile", adapter="nsys", version="1", required=True, artifacts=["response.json", "trace.nsys-rep"])
    request = dict(arms=[dict(id="candidate", engine_image=image)], cases=[case],
                   required_features=["separate-diagnostics/1"],
                   budgets=dict(transfer_s=10, diagnostic_s=3, total_s=10, evidence_bytes=4096, scratch_bytes=4096))
    task = dict(extensions={profile_binding.EXTENSION: binding}, constraints=dict(max_gpu_launches=1))
    docker = dict(engine_image=image, profile_image=image, client_image=binding["client_image"],
                  profile_engine_sha256=binding["executable_sha256"], nsight_version=binding["nsys_version"])
    return task, request, docker


@pytest.mark.parametrize("bad", [None, 0, -1, True, "10"])
def test_capture_binding_requires_positive_receiver_transfer_budget(bad):
    task, request, docker = sealed()
    profile_binding.validate(task, request, docker)
    if bad is None:
        del request["budgets"]["transfer_s"]
    else:
        request["budgets"]["transfer_s"] = bad
    with pytest.raises(ValueError, match="budget"):
        profile_binding.validate(task, request, docker)


@pytest.mark.skipif(sys.platform != "linux", reason="Spark verifies executable identity through Linux procfs")
def test_hash_the_running_target_pid_start_time_and_arguments(tmp_path):
    marker = tmp_path / "target.pid"
    sleep = str(Path(shutil.which("sleep")).resolve())
    args = [sleep, "30"]
    launch = ["/bin/sh", "-ec", docker_backend._PROFILE_TARGET, "lab-profile-target", str(marker), *args]
    with subprocess.Popen(launch) as process:
        try:
            deadline = time.monotonic() + 3
            while (not marker.exists() or Path(f"/proc/{process.pid}/exe").resolve() != Path(sleep)):
                assert time.monotonic() < deadline and process.poll() is None
                time.sleep(0.01)
            reader = [sys.executable, "-c", docker_backend._READ_PROFILE_TARGET, str(marker)]
            observed = json.loads(subprocess.check_output([*reader, *args], timeout=3))
            assert observed == dict(profiled_engine_pid=process.pid,
                                    engine_executable_sha256=hashlib.sha256(Path(sleep).read_bytes()).hexdigest())
            assert subprocess.run([*reader, sleep, "29"], timeout=3, capture_output=True).returncode != 0
            marker.write_text(f"{process.pid} 0")
            assert subprocess.run([*reader, *args], timeout=3, capture_output=True).returncode != 0
        finally:
            process.terminate()


@pytest.mark.skipif(sys.platform != "linux", reason="The receiver requires a Linux exporter sandbox")
def test_manager_export_only_runs_inside_read_only_offline_sandbox(tmp_path, monkeypatch):
    trace = tmp_path / "managed-blob"
    trace.write_bytes(b"synthetic")
    # A stand-in system executable lets this test inspect the launch spec on hosts without Nsight.
    monkeypatch.setattr(profile_binding.shutil, "which", lambda name: "/usr/bin/true")
    runner = mock.Mock(return_value=b"7\n")
    monkeypatch.setattr(docker_backend, "_command", runner)
    assert profile_binding.export_kernel_count(trace, tmp_path, 1048576, 5) == 7
    command, = runner.call_args.args
    assert command[0] == "/usr/bin/prlimit" and "--fsize=1048576" in command and "--cpu=5" in command
    assert "/usr/bin/bwrap" in command and "--unshare-net" in command and "--unshare-user" in command
    assert "--clearenv" in command and "--disable-userns" in command and "--cap-drop" in command
    assert command[command.index("--size") + 1:command.index("--size") + 4] == ["1048576", "--tmpfs", "/tmp"]
    assert command[command.index(str(trace))-1:command.index(str(trace))+2] == ["--ro-bind", str(trace), "/input/trace.nsys-rep"]
    assert "--bind" not in command and "--dev-bind" not in command and "--share-net" not in command
    assert str(tmp_path) not in command and str(Path.home()) not in command
    assert runner.call_args.kwargs == dict(timeout=5, limit=4096)
    assert not list(tmp_path.glob("*.sqlite"))
    for result in (b"0\n", b"invalid", b"3\n4\n"):
        runner.return_value = result
        with pytest.raises(ValueError, match="no verified CUDA kernels"):
            profile_binding.export_kernel_count(trace, tmp_path, 1048576, 5)
    runner.reset_mock()
    runner.side_effect = docker_backend.CommandError("namespace unavailable")
    with pytest.raises(ValueError, match="Isolated Manager Nsight export unavailable"):
        profile_binding.export_kernel_count(trace, tmp_path, 1048576, 5)
    runner.assert_called_once()  # No direct host fallback.


def test_manager_checks_live_target_evidence_then_received_trace(tmp_path, monkeypatch):
    task, request, docker = sealed()
    binding = task["extensions"][profile_binding.EXTENSION]
    trace = tmp_path / ("5" * 64)
    trace.write_bytes(b"synthetic")
    side = dict(engine_image=docker["engine_image"], engine_executable_sha256=binding["executable_sha256"],
                profiler_version=binding["nsys_version"], profiled_object="a"*64, cuda_kernels=7)
    exporter = mock.Mock(return_value=7)
    monkeypatch.setattr(profile_binding, "export_kernel_count", exporter)

    def verify(**changes):
        content = json.dumps(dict(side, **changes)).encode()
        digest = hashlib.sha256(content).hexdigest()
        (tmp_path / digest).write_bytes(content)
        manifest = dict(artifacts=[
            dict(name="candidate/profile/capture.json", size=len(content), sha256=digest),
            dict(name="candidate/profile/trace.nsys-rep", size=trace.stat().st_size, sha256=trace.name)])
        return profile_binding.verify_capture(binding, request, manifest, tmp_path, tmp_path)

    with pytest.raises(ValueError, match="target differs"):
        verify()
    with pytest.raises(ValueError, match="target differs"):
        verify(profiled_engine_pid=17, engine_executable_sha256="6" * 64)
    exporter.assert_not_called()
    assert verify(profiled_engine_pid=17)["cuda_kernels"] == 7
    exporter.assert_called_once_with(trace, tmp_path, 4096, 10)
    with pytest.raises(ValueError, match="kernel count differs"):
        verify(profiled_engine_pid=17, cuda_kernels=8)
