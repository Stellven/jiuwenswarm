"""Unit checks for bounded SOL admission and truthful evaluator result handling."""
import copy
import json
from pathlib import Path
import sys

import pytest

from deploy.lab_agent import sol_execbench as sol


def request():
    return {
        "definition": {
            "name": "small_add", "reference": "def run(x):\n    return x + 1\n",
            "axes": {"n": {"type": "var"}},
            "inputs": {"x": {"shape": ["n"], "dtype": "float32"}},
            "outputs": {"y": {"shape": ["n"], "dtype": "float32"}},
        },
        "workloads": [{"uuid": "w1", "axes": {"n": 8}, "inputs": {"x": {"type": "random"}}},
                      {"uuid": "w2", "axes": {"n": 16}, "inputs": {"x": {"type": "random"}}}],
        "solution": {
            "name": "candidate", "definition": "small_add", "author": "unit-test",
            "spec": {"languages": ["pytorch"], "target_hardware": ["LOCAL"],
                     "entry_point": "kernel.py::run", "destination_passing_style": False},
            "sources": [{"path": "kernel.py", "content": "def run(x):\n    return x + 1\n"}],
        },
    }


def trace(workload, *, status="PASSED", latency=0.02):
    return {
        "definition": "small_add", "solution": "candidate", "workload": workload,
        "evaluation": {
            "status": status, "environment": {"hardware": "NVIDIA GB10", "libs": {"torch": "test"}},
            "correctness": {"max_absolute_error": 0.0, "max_relative_error": 0.0,
                            "has_nan": False, "has_inf": False} if status in {"PASSED", "INCORRECT_NUMERICAL"} else None,
            "performance": {"latency_ms": latency, "reference_latency_ms": 0.04,
                            "speedup_factor": 2.0} if status == "PASSED" else None,
        },
    }


def write_traces(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def test_normalized_identity_survives_transport_but_rejects_modified_code():
    spec = sol.normalize_request(request())
    assert sol.normalize_request(json.loads(json.dumps(spec))) == spec
    changed = copy.deepcopy(spec)
    changed["solution"]["sources"][0]["content"] = "def run(x):\n    return x - 1\n"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        sol.normalize_request(changed)


@pytest.mark.parametrize("mutation", [
    lambda x: x.update(python="/host/python"),
    lambda x: x["solution"]["sources"][0].update(path="../outside.py"),
    lambda x: x["solution"]["sources"][0].update(path="C:/outside.py"),
    lambda x: x["solution"]["sources"][0].update(path="definition.json"),
    lambda x: x["solution"]["sources"][0].pop("content"),
    lambda x: x["workloads"][0]["inputs"].update(x={"type": "safetensors", "path": "/secret"}),
    lambda x: x.update(timeout_s=1000),
    lambda x: x.update(config={"iterations": 1000000}),
    lambda x: x.update(config={"lock_clocks": True}),
    lambda x: x["workloads"].append(copy.deepcopy(x["workloads"][0])),
    lambda x: x["workloads"][1].update(uuid=x["workloads"][0]["uuid"]),
    lambda x: x["definition"]["inputs"]["x"].update(shape=["n", 16384, 16384]),
])
def test_small_request_rejects_host_paths_and_unbounded_work(mutation):
    spec = request()
    mutation(spec)
    with pytest.raises(ValueError):
        sol.normalize_request(spec)


def test_disabled_host_writes_unavailable_inputs_without_starting_process(tmp_path, monkeypatch):
    monkeypatch.delenv("FACTORY_LAB_SOL_ENABLED", raising=False)
    monkeypatch.setattr(sol, "_invoke", lambda *args: pytest.fail("disabled host must not execute"))
    result = sol.run(request(), tmp_path / "run")
    assert result["status"] == "unavailable" and result["passed"] is False
    assert result["official_score"] is None
    assert set(result["artifacts"]) == {"request.json", "definition.json", "solution.json", "config.json", "workload.jsonl", "result.json"}
    assert json.loads((tmp_path / "run/result.json").read_text()) == result


@pytest.mark.parametrize("damage", ["missing", "duplicate", "foreign", "solution", "axes", "inputs", "nan", "no_correctness", "nonfinite_output", "zero_latency"])
def test_trace_requires_complete_matching_finite_execution_evidence(tmp_path, damage):
    spec = sol.normalize_request(request())
    rows = [trace(w) for w in spec["workloads"]]
    if damage == "missing":
        rows.pop()
    elif damage == "duplicate":
        rows[1] = copy.deepcopy(rows[0])
    elif damage == "foreign":
        rows[0]["workload"]["uuid"] = "foreign"
    elif damage == "solution":
        rows[0]["solution"] = "different-candidate"
    elif damage == "axes":
        rows[0]["workload"] = {"uuid": "w1", "axes": {"n": 9}}
    elif damage == "inputs":
        rows[0]["workload"] = {"uuid": "w1", "axes": {"n": 8}, "inputs": {"x": {"type": "scalar", "value": 7}}}
    elif damage == "nan":
        rows[0]["evaluation"]["performance"]["latency_ms"] = float("nan")
    elif damage == "no_correctness":
        rows[0]["evaluation"]["correctness"] = None
    elif damage == "nonfinite_output":
        rows[0]["evaluation"]["correctness"]["has_nan"] = True
    else:
        rows[0]["evaluation"]["performance"]["latency_ms"] = 0
    path = tmp_path / "traces.jsonl"
    write_traces(path, rows)
    # Do not let trace fixture mutation change the admitted request identity.
    with pytest.raises(ValueError):
        sol.parse_traces(path, sol.normalize_request(request()))


def test_incorrect_workload_has_no_manufactured_latency(tmp_path):
    spec = sol.normalize_request(request())
    rows = [trace(spec["workloads"][0]), trace(spec["workloads"][1], status="INCORRECT_NUMERICAL")]
    path = tmp_path / "traces.jsonl"
    write_traces(path, rows)
    got = sol.parse_traces(path, spec)
    assert got[0]["latency_ms"] == 0.02
    assert got[1]["latency_ms"] is None and got[1]["status"] == "INCORRECT_NUMERICAL"


def fake_evaluator(monkeypatch, *, code=0, failing=False, timeout=False):
    monkeypatch.setenv("FACTORY_LAB_SOL_ENABLED", "1")
    monkeypatch.setenv("FACTORY_LAB_SOL_PYTHON", sys.executable)
    monkeypatch.setenv("FACTORY_LAB_TOKEN", "unit-test-token-not-for-child")
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", "unit-test-hook-not-for-child")
    def invoke(command, out_dir, prefix, timeout_s, env):
        assert "FACTORY_LAB_TOKEN" not in env and "DISCORD_WEBHOOK_URL" not in env
        assert command[0] == sys.executable
        assert env["PATH"].split(__import__("os").pathsep)[0] == str(Path(sys.executable).parent)
        for name in ("stdout", "stderr"):
            (out_dir / f"{prefix}.{name}.log").write_text("")
        if prefix == "preflight":
            (out_dir / "preflight.stdout.log").write_text(json.dumps({"evaluator_version": "1.0.2", "hardware": "NVIDIA GB10"}))
            return 0
        assert command[1:3] == ["-m", "sol_execbench.cli.main"]
        assert "--output" in command
        if timeout:
            raise TimeoutError("unit test evaluator deadline")
        spec = json.loads((out_dir / "request.json").read_text())
        rows = [trace(w, status="INCORRECT_NUMERICAL" if failing and i == 1 else "PASSED")
                for i, w in enumerate(spec["workloads"])]
        write_traces(out_dir / "traces.jsonl", rows)
        return code
    monkeypatch.setattr(sol, "_invoke", invoke)


def test_runner_retains_raw_trace_and_local_only_score(tmp_path, monkeypatch):
    fake_evaluator(monkeypatch)
    result = sol.run(request(), tmp_path / "run")
    assert result["status"] == "completed" and result["passed_count"] == 2
    assert result["official_score"] is None and result["score_scope"] == "local_hardware_only"
    assert "traces.jsonl" in result["artifacts"] and "environment.json" in result["artifacts"]
    assert len(result["results"]) == 2


@pytest.mark.parametrize("options", [{"code": 1}, {"code": 1, "failing": True}, {"timeout": True}])
def test_runner_does_not_turn_exit_failure_wrong_answer_or_timeout_into_pass(tmp_path, monkeypatch, options):
    fake_evaluator(monkeypatch, **options)
    result = sol.run(request(), tmp_path / "run")
    assert result["status"] == "failed" and result["passed"] is False
    assert "reason" in result


def test_old_output_is_not_accepted_as_fresh_execution(tmp_path, monkeypatch):
    (tmp_path / "traces.jsonl").write_text("stale")
    monkeypatch.setattr(sol, "_invoke", lambda *args: pytest.fail("stale directory must not execute"))
    with pytest.raises(ValueError, match="must be empty"):
        sol.run(request(), tmp_path)


def test_host_header_search_paths_reach_evaluator_without_factory_secrets(tmp_path, monkeypatch):
    for key in ("CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH"):
        monkeypatch.setenv(key, str(tmp_path / "isolated-python-headers"))
    monkeypatch.setenv("FACTORY_LAB_TOKEN", "private")
    env = sol._environment(tmp_path)
    for key in ("CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH"):
        assert env[key] == str(tmp_path / "isolated-python-headers")
    assert "FACTORY_LAB_TOKEN" not in env


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux Lab process lifecycle")
@pytest.mark.parametrize("outer_timeout", [False, True])
def test_real_timeout_stops_evaluator_and_grandchild(tmp_path, outer_timeout):
    import os
    import signal
    import subprocess
    import time
    from jiuwenswarm.factory.lab_agent import CommandAdapter

    pid_file = tmp_path / "pids.json"
    child = (
        "import os, subprocess, sys, time, json; from pathlib import Path; "
        "p=subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"Path({str(pid_file)!r}).write_text(json.dumps([os.getpid(), p.pid])); "
        "print('bounded timeout evidence', flush=True); time.sleep(60)"
    )
    def alive(pid):
        try:
            return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            return False
    pids = []
    try:
        if outer_timeout:
            wrapper = (
                "from pathlib import Path; import os, sys; "
                "from deploy.lab_agent.sol_execbench import _invoke; "
                f"_invoke([sys.executable, '-c', {child!r}], Path({str(tmp_path)!r}), 'chain', 60, dict(os.environ))"
            )
            with pytest.raises(subprocess.TimeoutExpired):
                CommandAdapter._run([sys.executable, "-c", wrapper], 2, dict(os.environ))
        else:
            with pytest.raises(TimeoutError):
                sol._invoke([sys.executable, "-c", child], tmp_path, "chain", 1, dict(os.environ))
        assert pid_file.is_file(), "real evaluator and grandchild must have started"
        pids = json.loads(pid_file.read_text())
        deadline = time.monotonic() + 2
        while any(alive(pid) for pid in pids) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not any(alive(pid) for pid in pids)
        assert (tmp_path / "chain.stdout.log").stat().st_size <= sol.MAX_TRACE_BYTES
    finally:
        if pid_file.is_file():
            pids = json.loads(pid_file.read_text())
        for pid in pids:
            if alive(pid):
                os.kill(pid, signal.SIGKILL)


def test_real_noisy_process_is_stopped_at_log_limit(tmp_path, monkeypatch):
    import os
    import time
    monkeypatch.setattr(sol, "MAX_TRACE_BYTES", 1024)
    program = "import os, time\nwhile True:\n os.write(1, b'x'*4096); os.write(2, b'y'*4096); time.sleep(.001)"
    started = time.monotonic()
    with pytest.raises(ValueError, match="output exceeded"):
        sol._invoke([sys.executable, "-c", program], tmp_path, "noisy", 5, dict(os.environ))
    assert time.monotonic() - started < 4
    for stream in ("stdout", "stderr"):
        assert (tmp_path / f"noisy.{stream}.log").stat().st_size <= 1024
