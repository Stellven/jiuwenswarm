"""Compiler availability must survive the native verifier boundary of each sealed capsule."""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

CCS = Path(__file__).resolve().parents[2] / "jiuwenswarm/factory/ccs"
CAPSULES = (
    "batch_layout_mapper", "checkpoint_reader", "cpu_weight_repack", "expert_demand_predictor",
    "expert_precision_bank", "expert_weight_cache", "host_expert_store", "observability_event_recorder",
    "prefix_state_cache", "quantized_matmul_kernel", "sequence_kv_cache", "speculative_decoder",
    "weight_placement_planner", "workspace_allocator",
)


@pytest.fixture
def verify(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    # Two good diffs edit existing files. The remaining fixtures add their units.
    for name, base in (("common/arg.cpp", "// stock arguments"), ("tools/server/server-context.cpp", "// stock server")):
        path = checkout / name
        path.parent.mkdir(parents=True)
        path.write_text(base + "\n")
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    subprocess.run(["git", "-C", str(checkout), "add", "."], check=True)
    subprocess.run(["git", "-C", str(checkout), "-c", "user.name=Fixture", "-c", "user.email=test@invalid",
                    "commit", "-qm", "stock"], check=True)

    def call(name):
        capsule = CCS / name
        packet = {"capability": "verify", "inputs": {"checkout": str(checkout),
                  "diff_path": str(capsule / "tests/fixtures/good.diff")}}
        proc = subprocess.run([sys.executable, "-B", str(capsule / "run.py")], input=json.dumps(packet),
                              text=True, capture_output=True, check=True)
        response = json.loads(proc.stdout)
        assert response["outcome"] == "ok", response
        return response["outputs"]

    return call


@pytest.mark.parametrize("capsule", CAPSULES)
def test_driver_present_frontend_absent(capsule, verify, tmp_path, monkeypatch):
    monkeypatch.setenv("GCC_EXEC_PREFIX", str(tmp_path / "missing") + "/")
    out = verify(capsule)
    missing = [row for row in out["checks"] if row.get("missing_tool") == "cc1plus"]
    assert missing and all(row["status"] == "skipped" for row in missing), out
    assert not out["done"]


@pytest.mark.parametrize(("message", "tool"), [
    ("g++: fatal error: cannot execute 'as': execvp: No such file or directory", "as"),
    ("collect2: fatal error: cannot find 'ld'", "ld"),
    ("cc1plus: fatal error: missing-input.cpp: No such file or directory", None),
    ("g++: fatal error: cannot execute 'as': Permission denied", None),
])
def test_failed_driver_diagnostic(verify, tmp_path, monkeypatch, message, tool):
    compiler = tmp_path / "g++"
    compiler.write_text(f"#!{sys.executable}\nimport sys\nsys.stderr.write({message!r})\nsys.exit(1)\n")
    compiler.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ["PATH"])
    out = verify("checkpoint_reader")
    row = next(row for row in out["checks"] if row["name"] == "new_files_syntax")
    assert not out["done"], row
    assert row["status"] == ("skipped" if tool else "fail")
    assert row.get("missing_tool") == tool
