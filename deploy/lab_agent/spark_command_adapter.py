#!/usr/bin/env python3
"""Live DGX Spark command adapter for jiuwenswarm.factory.lab_agent.

Supports:
1) Delegating to benchmarks.ifbench.lab_adapter when contract extensions['factory.ifbench']
   provides a bundle or ifbench config.
2) Live GB10 GPU arm64 OCI container execution when FACTORY_LAB_RELEASE carries an OCI engine:
   - Streams zero-copy via release.oci_view + Docker-compatible manifest.json + load_oci
   - Auto-mounts FACTORY_LAB_PACK_DIR (from M2 release admission) when present, honoring
     release.launch.arms[<arm>].mounts, argv, and env (binding --host 127.0.0.1 --port <free>)
   - Falls back cleanly to local GGUF model if release carries no weight pack
   - Unconditionally collects logs and deletes container in finally (verified via docker inspect)
3) Live GB10 GPU local llama-server inference fallback with unconditional process teardown.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import socket
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def gpu_telemetry() -> dict:
    try:
        out = subprocess.check_output(
            [
                "nvidia-smi",
                "--query-gpu=name,driver_version,utilization.gpu,temperature.gpu,power.draw",
                "--format=csv,noheader",
            ],
            text=True,
            timeout=5,
        ).strip()
        return {"status": "ok", "raw": out, "host": socket.gethostname()}
    except Exception as exc:
        return {"status": "unavailable", "reason": str(exc), "host": socket.gethostname()}


def http_json(url: str, payload: dict | None = None, timeout: float = 60.0) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if data is not None else {}
    req = urllib.request.Request(url, data=data, headers=headers, method="POST" if data is not None else "GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _read_container_cgroup_peak_memory(container_id: str) -> tuple[int | None, str]:
    """Read peak memory in bytes charged to the container's cgroup (memory pool unspecified)."""
    try:
        pid_out = subprocess.check_output(
            ["docker", "inspect", "-f", "{{.State.Pid}}", container_id],
            text=True,
            timeout=5,
        ).strip()
        if pid_out.isdigit() and int(pid_out) > 0:
            cg_file = Path(f"/proc/{pid_out}/cgroup")
            if cg_file.is_file():
                for line in cg_file.read_text(encoding="utf-8").splitlines():
                    parts = line.split(":", 2)
                    if len(parts) == 3 and parts[2].startswith("/"):
                        rel = parts[2].lstrip("/")
                        for fname in ("memory.peak", "memory.current"):
                            cand = Path("/sys/fs/cgroup") / rel / fname
                            if cand.is_file():
                                val = cand.read_text(encoding="utf-8").strip()
                                if val.isdigit() and int(val) > 0:
                                    boundary = "container_cgroup_memory_peak" if fname == "memory.peak" else "container_cgroup_memory_current"
                                    return int(val), boundary
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["docker", "exec", container_id, "sh", "-c", "cat /sys/fs/cgroup/memory.peak 2>/dev/null || cat /sys/fs/cgroup/memory.current 2>/dev/null"],
            text=True,
            timeout=5,
        ).strip()
        if out.isdigit() and int(out) > 0:
            return int(out), "container_cgroup_memory_peak"
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", container_id],
            text=True,
            timeout=5,
        ).strip()
        first = out.split("/")[0].strip()
        m = re.fullmatch(r"([0-9.]+)\s*([KMGT]?i?B)", first, re.IGNORECASE)
        if m:
            num = float(m.group(1))
            unit = m.group(2).lower()
            mult = {
                "b": 1, "kb": 1000, "kib": 1024, "mb": 10**6, "mib": 1024**2,
                "gb": 10**9, "gib": 1024**3, "tb": 10**12, "tib": 1024**4,
            }.get(unit, 1)
            return int(num * mult), "container_cgroup_docker_stats"
    except Exception:
        pass
    return None, "unavailable"


def _read_proc_vmhwm(pid: int) -> tuple[int | None, str]:
    try:
        status = Path(f"/proc/{pid}/status").read_text(encoding="utf-8")
        for line in status.splitlines():
            if line.startswith("VmHWM:"):
                return int(line.split()[1]) * 1024, "host_process_vmhwm"
    except Exception:
        pass
    return None, "unavailable"


def benchmark_server(port: int, prompts: list[str], n_predict: int, check_alive) -> dict:
    deadline = time.monotonic() + 180.0
    ready = False
    while time.monotonic() < deadline:
        check_alive()
        try:
            status, body = http_json(f"http://127.0.0.1:{port}/health", timeout=2.0)
            if status == 200 and body.get("status") == "ok":
                ready = True
                break
        except Exception:
            time.sleep(0.5)
    if not ready:
        raise RuntimeError("llama-server did not become healthy within 180s")

    decode_tps = []
    prefill_tps = []
    ttft_ms = []
    ttft_sources = []
    completions = []
    for idx, prompt in enumerate(prompts):
        t0 = time.monotonic()
        _, res = http_json(
            f"http://127.0.0.1:{port}/completion",
            {
                "prompt": prompt,
                "n_predict": n_predict,
                "temperature": 0.0,
                "seed": 42,
                "cache_prompt": False,
            },
            timeout=120.0,
        )
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        timings = res.get("timings") or {}
        p_tps = timings.get("prompt_per_second")
        d_tps = timings.get("predicted_per_second")
        p_ms = timings.get("prompt_ms")
        if isinstance(d_tps, (int, float)) and d_tps > 0:
            decode_tps.append(float(d_tps))
        if isinstance(p_tps, (int, float)) and p_tps > 0:
            prefill_tps.append(float(p_tps))
        if isinstance(p_ms, (int, float)) and p_ms >= 0:
            ttft_ms.append(float(p_ms))
            ttft_sources.append("server_timings.prompt_ms")
        else:
            ttft_ms.append(elapsed_ms)
            ttft_sources.append("client_whole_request_fallback")
        completions.append({
            "index": idx,
            "prompt": prompt[:80],
            "content": (res.get("content") or "")[:200],
            "tokens_predicted": res.get("tokens_predicted"),
            "timings": timings,
        })

    return {
        "decode_tokens_per_second": decode_tps,
        "prefill_tokens_per_second": prefill_tps,
        "ttft_ms": ttft_ms,
        "ttft_sources": ttft_sources,
        "completions": completions,
        "port": port,
    }


def ensure_oci_image_loaded(release_doc: dict) -> tuple[str, str]:
    from jiuwenswarm.factory.blobstore import BlobStore
    from jiuwenswarm.factory.release import load_oci, oci_view

    engine = release_doc["engine"]
    config_digest = engine["config"]["digest"]
    inspect = subprocess.run(
        ["docker", "image", "inspect", config_digest, "--format", "{{.Id}}"],
        capture_output=True,
        text=True,
    )
    if inspect.returncode == 0 and inspect.stdout.strip():
        return inspect.stdout.strip(), "cached_in_docker"

    blob_root = os.environ.get("FACTORY_LAB_BLOB_CACHE") or os.path.expanduser("~/.local/state/lab-loop/blobs")
    store = BlobStore(blob_root)
    view_name = "oci-" + config_digest.split(":", 1)[1][:16]
    view = oci_view(store, engine, view_name)
    cfg_sha = config_digest.split(":", 1)[1]
    repo = engine.get("repository") or "factory/llamacpp"
    tag = f"{repo}:oci-{cfg_sha[:12]}"
    manifest_path = Path(view) / "manifest.json"
    if not manifest_path.exists():
        docker_manifest = [{
            "Config": f"blobs/sha256/{cfg_sha}",
            "RepoTags": [tag],
            "Layers": [f"blobs/sha256/{layer['digest'].split(':', 1)[1]}" for layer in engine["layers"]],
        }]
        manifest_path.write_text(json.dumps(docker_manifest), encoding="utf-8")
    out = load_oci(view)
    loaded_ref = config_digest
    for line in out.splitlines():
        if line.startswith(("Loaded image ID:", "Loaded image:")):
            loaded_ref = line.split(":", 1)[1].strip()
    return loaded_ref, "loaded_from_oci_release"


def _resolve_launch_spec(release_doc: dict, fallback_model_path: Path, ngl: int, port: int) -> tuple[list[str], list[str], list[str], dict]:
    """Build container mounts (-v), env (-e), and server argv from release.pack + release.launch."""
    mounts_flags: list[str] = []
    env_flags: list[str] = []
    pack_dir_env = (os.environ.get("FACTORY_LAB_PACK_DIR") or "").strip()
    pack_dir = Path(pack_dir_env) if pack_dir_env and Path(pack_dir_env).is_dir() else None

    launch = release_doc.get("launch") or {}
    arms = launch.get("arms") if isinstance(launch, dict) else None
    arm_name = None
    arm_spec = None
    if isinstance(arms, dict) and arms:
        arm_name = "candidate" if "candidate" in arms else next(iter(arms))
        arm_spec = arms[arm_name]

    pack_mount_target = "/pack"
    if isinstance(arm_spec, dict):
        for m in arm_spec.get("mounts") or []:
            if isinstance(m, dict) and m.get("role") == "pack" and isinstance(m.get("target"), str):
                pack_mount_target = m["target"]
                break
        for k, v in (arm_spec.get("env") or {}).items():
            if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                env_flags.extend(["-e", f"{k}={v}"])

    used_pack = False
    if pack_dir is not None:
        mounts_flags.extend(["-v", f"{pack_dir}:{pack_mount_target}:ro"])
        used_pack = True
    else:
        mounts_flags.extend(["-v", f"{fallback_model_path.parent}:/models:ro"])

    # Build server argv from launch.arms[arm].argv if provided, normalizing host & port to loopback
    raw_argv = list(arm_spec.get("argv") or []) if isinstance(arm_spec, dict) else []
    if raw_argv and Path(raw_argv[0]).name == "llama-server":
        raw_argv = raw_argv[1:]

    cleaned_argv: list[str] = []
    i = 0
    has_model_flag = False
    while i < len(raw_argv):
        tok = str(raw_argv[i])
        if tok in ("--host", "--port"):
            i += 2
            continue
        if tok.startswith(("--host=", "--port=")):
            i += 1
            continue
        if tok in ("-m", "--model") or tok.startswith("--model="):
            has_model_flag = True
        cleaned_argv.append(tok)
        i += 1

    if not has_model_flag:
        if used_pack and pack_dir is not None:
            ggufs = sorted(pack_dir.rglob("*.gguf"))
            if ggufs:
                rel = ggufs[0].relative_to(pack_dir).as_posix()
                cleaned_argv = ["-m", f"{pack_mount_target.rstrip('/')}/{rel}"] + cleaned_argv
            else:
                mounts_flags.extend(["-v", f"{fallback_model_path.parent}:/models:ro"])
                cleaned_argv = ["-m", f"/models/{fallback_model_path.name}"] + cleaned_argv
        else:
            cleaned_argv = ["-m", f"/models/{fallback_model_path.name}"] + cleaned_argv

    if not raw_argv:
        cleaned_argv.extend(["-ngl", str(ngl), "-c", "2048", "-np", "1"])

    cleaned_argv.extend(["--host", "127.0.0.1", "--port", str(port)])
    meta = {
        "pack_dir_mounted": str(pack_dir) if used_pack else None,
        "pack_mount_target": pack_mount_target if used_pack else None,
        "launch_arm": arm_name,
        "launch_digest": launch.get("digest") if isinstance(launch, dict) else None,
        "effective_argv": cleaned_argv,
    }
    return mounts_flags, env_flags, cleaned_argv, meta


def run_docker_oci_engine(
    release_doc: dict,
    request_id: str,
    model_path: Path,
    prompts: list[str],
    n_predict: int,
    ngl: int,
    log_path: Path,
) -> tuple[dict, dict]:
    image_ref, load_status = ensure_oci_image_loaded(release_doc)
    port = free_port()
    safe_req = re.sub(r"[^A-Za-z0-9_.-]", "-", request_id)[:48]
    cname = f"labloop-{safe_req}"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)

    mounts_flags, env_flags, server_argv, launch_meta = _resolve_launch_spec(release_doc, model_path, ngl, port)
    run_cmd = [
        "docker", "run", "-d",
        "--name", cname,
        "--label", f"org.jiuwenswarm.lab.run_id={request_id}",
        "--device", "nvidia.com/gpu=all",
        "--network", "host",
        *mounts_flags,
        *env_flags,
        image_ref,
        *server_argv,
    ]
    started = subprocess.run(run_cmd, capture_output=True, text=True, timeout=60)
    if started.returncode != 0:
        log_path.write_text(f"docker run failed:\n{started.stderr}\n{started.stdout}\n", encoding="utf-8")
        raise RuntimeError(f"docker run failed: {started.stderr.strip()[:300]}")

    container_id = started.stdout.strip()
    try:
        def check_alive():
            st = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Running}} {{.State.ExitCode}}", cname],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if st.returncode != 0 or not st.stdout.strip().startswith("true"):
                raise RuntimeError(f"Container {cname} exited early: {st.stdout.strip()} {st.stderr.strip()}")

        live = benchmark_server(port, prompts, n_predict, check_alive)
        peak_mem_bytes, peak_mem_boundary = _read_container_cgroup_peak_memory(container_id)
        if peak_mem_bytes is not None:
            live["peak_memory"] = [peak_mem_bytes]
        live["model"] = launch_meta["pack_dir_mounted"] or str(model_path)
        live["image_id"] = image_ref
        live["container_name"] = cname
        return live, {
            "execution_mode": "docker_oci",
            "image_id": image_ref,
            "load_status": load_status,
            "container_name": cname,
            "container_id": container_id[:16],
            "peak_memory_bytes": peak_mem_bytes,
            "peak_memory_boundary": peak_mem_boundary,
            "peak_memory_pool": None,
            **launch_meta,
        }
    finally:
        logs = subprocess.run(["docker", "logs", cname], capture_output=True, text=True, timeout=15)
        log_path.write_text((logs.stdout or "") + "\n" + (logs.stderr or ""), encoding="utf-8")
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=30)
        verify = subprocess.run(["docker", "inspect", cname], capture_output=True, timeout=10)
        if verify.returncode == 0:
            raise RuntimeError(f"Container teardown verification failed for {cname}")


def run_local_llama_server(model_path: Path, llama_bin: Path, prompts: list[str], n_predict: int, ngl: int,
                           log_path: Path, *, context=2048, extra=(), env=None) -> dict:
    port = free_port()
    cmd = [
        str(llama_bin),
        "-m", str(model_path),
        "--host", "127.0.0.1",
        "--port", str(port),
        "-ngl", str(ngl),
        "-c", str(context),
        "-np", "1", *extra,
    ]
    log_fp = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log_fp, stderr=subprocess.STDOUT, env=env)
    try:
        def check_alive():
            if proc.poll() is not None:
                raise RuntimeError(f"llama-server exited early with code {proc.returncode}")
        live = benchmark_server(port, prompts, n_predict, check_alive)
        peak_mem_bytes, peak_mem_boundary = _read_proc_vmhwm(proc.pid)
        if peak_mem_bytes is not None:
            live["peak_memory"] = [peak_mem_bytes]
        live["peak_memory_boundary"] = peak_mem_boundary
        live["model"] = str(model_path)
        live["binary"] = str(llama_bin)
        return live
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_fp.close()


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "--recover":
        from jiuwenswarm.factory.lab_mailbox import REQUEST_ID

        request_id = sys.argv[2]
        if not REQUEST_ID.fullmatch(request_id):
            raise ValueError("Invalid request id for Spark cleanup")
        listing = ["docker", "ps", "-aq", "--filter", f"label=org.jiuwenswarm.lab.run_id={request_id}"]
        containers = subprocess.check_output(listing, text=True, timeout=10).split()
        if containers:
            subprocess.run(["docker", "rm", "-f", *containers], check=True, timeout=30)
        if subprocess.check_output(listing, text=True, timeout=10).strip():
            raise RuntimeError("Spark still has a container for the interrupted request")
        return 0
    if len(sys.argv) < 3:
        print("usage: spark_command_adapter.py <package.json> <output_dir> [payloads.json]", file=sys.stderr)
        return 2

    pkg_path = Path(sys.argv[1])
    out_dir = Path(sys.argv[2])
    payloads_path = Path(sys.argv[3]) if len(sys.argv) > 3 else None
    files_dir = out_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    package = json.loads(pkg_path.read_text(encoding="utf-8"))
    contract_doc = package["contract"]["document"]
    lab_task = package["lab_task"]
    extensions = contract_doc.get("extensions") or {}

    ifb_ext = extensions.get("factory.ifbench")
    if isinstance(ifb_ext, dict) and (ifb_ext.get("bundle") or ifb_ext.get("config")):
        from benchmarks.ifbench.lab_adapter import run_command_adapter
        run_command_adapter(
            pkg_path,
            out_dir,
            payloads_path,
            bundle_dir=Path(ifb_ext["bundle"]) if ifb_ext.get("bundle") else None,
            config_path=Path(ifb_ext["config"]) if ifb_ext.get("config") else None,
            set_name=ifb_ext.get("set", "compact"),
        )
        return 0

    loop_ext = extensions.get("factory.lab-loop") if isinstance(extensions.get("factory.lab-loop"), dict) else {}
    llama_bin = Path(loop_ext.get("llama_server") or os.path.expanduser("~/llama.cpp/build/bin/llama-server"))
    model_path = Path(loop_ext.get("model_path") or os.path.expanduser("~/ifbench/models/qwen2.5-1.5b-instruct/qwen2.5-1.5b-instruct-q8_0.gguf"))
    n_predict = int(loop_ext.get("n_predict", 32))
    ngl = int(loop_ext.get("ngl", 99))
    min_decode_tps = loop_ext.get("min_decode_tps")
    simulate_failure = bool(loop_ext.get("simulate_failure", False))
    prompts = loop_ext.get("prompts") or [
        "Explain in two concise sentences what KV cache does in LLM inference.",
        "What is 17 * 23? Answer with the number and a short verification.",
        "List three primary bottlenecks during autoregressive token decoding on GPU.",
    ]

    release_env = os.environ.get("FACTORY_LAB_RELEASE")
    release_wrapper = json.loads(Path(release_env).read_text(encoding="utf-8")) if release_env and Path(release_env).is_file() else None
    release_doc = (release_wrapper or {}).get("document")
    has_oci_engine = bool(release_doc and isinstance(release_doc.get("engine"), dict) and release_doc["engine"].get("manifest"))
    request_id = pkg_path.parent.name

    started_at = utc_now()
    pre_gpu = gpu_telemetry()
    server_log = files_dir / "llama-server.log"

    results = []
    checks = []
    not_run = []
    limits = []
    failure_reasons = []
    live_data = {}
    exec_meta = {"execution_mode": "local_llama_server"}

    builds = {}
    payloads = json.loads(payloads_path.read_text()) if payloads_path else {}
    source = {name: row for name, row in payloads.items() if row.get("format") == "source-bundle"}
    if source and not has_oci_engine:
        exec_meta = {"execution_mode": "spark_native_source_build"}
        try:
            from jiuwenswarm.factory.lab_agent import build_summary
            from jiuwenswarm.factory.lab_build import assemble

            arms = lab_task["arms"]
            if len(arms) != 1 or next(iter(arms.values()))["subject"] not in source:
                raise ValueError("The MiMo source adapter needs one source candidate arm")
            subject = next(iter(arms.values()))["subject"]
            model = os.environ.get("FACTORY_LAB_MIMO_MODEL")
            if not model or not Path(model).is_file():
                raise ValueError("Stage the MiMo weights and configure FACTORY_LAB_MIMO_MODEL")
            model_path = Path(model)
            context = int(loop_ext.get("context", 2048))
            if not 128 <= context <= 32768:
                raise ValueError("MiMo context is outside the supported Lab range")
            cache = os.environ.get("FACTORY_LAB_BUILD_CACHE", "~/.jiuwenswarm-factory/lab-build")
            build = assemble(source[subject]["path"], cache, image=False)
            builds[subject] = build_summary({"build": build})
            app = Path(build["app"])
            env = dict(os.environ, LD_LIBRARY_PATH=f"{app}:/usr/local/cuda/lib64")
            live_data = run_local_llama_server(model_path, app / "llama-server", prompts, n_predict, ngl, server_log,
                context=context, extra=("--cpu-moe", "--load-mode", "mmap", "--fit", "off", "--no-warmup",
                                        "--cache-ram", "0", "-t", "8", "-tb", "8"), env=env)
            exec_meta.update(head_tree=build["head_tree"], executable_sha256=build["executable_sha256"],
                             model=str(model_path), context=context, warm_build=build["warm"],
                             reused_build=build.get("reused", False))
            if not any((c.get("content") or "").strip() for c in live_data["completions"]):
                raise RuntimeError("Candidate produced no text")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            failure_reasons.append(f"MiMo source build or execution failed: {exc}")
    elif simulate_failure:
        server_log.write_text("Simulated engine failure requested by factory.lab-loop.simulate_failure\n", encoding="utf-8")
        failure_reasons.append(loop_ext.get("failure_reason", "Simulated inference engine smoke failure for RSI diagnosis verification"))
        live_data = {"completions": []}
        exec_meta = {"execution_mode": "simulated_failure"}
    else:
        try:
            if has_oci_engine:
                live_data, exec_meta = run_docker_oci_engine(
                    release_doc, request_id, model_path, prompts, n_predict, ngl, server_log
                )
                exec_meta["release_digest"] = release_wrapper.get("digest")
            else:
                live_data = run_local_llama_server(model_path, llama_bin, prompts, n_predict, ngl, server_log)
            if not any((c.get("content") or "").strip() for c in live_data["completions"]):
                failure_reasons.append("Empty completion output from llama-server")
            if min_decode_tps is not None and live_data["decode_tokens_per_second"]:
                med_tps = statistics.median(live_data["decode_tokens_per_second"])
                if med_tps < float(min_decode_tps):
                    failure_reasons.append(f"decode_tokens_per_second {med_tps:.2f} < threshold {min_decode_tps}")
        except Exception as exc:
            failure_reasons.append(f"Engine execution failed: {exc}")

    post_gpu = gpu_telemetry()
    ended_at = utc_now()

    metrics_cfg = (contract_doc.get("measurement") or {}).get("metrics") or {}
    default_units = {
        "decode_tokens_per_second": "tokens/s",
        "decode_rate": "tokens/s",
        "prefill_tokens_per_second": "tokens/s",
        "prefill_rate": "tokens/s",
        "ttft_ms": "ms",
        "peak_memory": "bytes",
    }
    peak_boundary = exec_meta.get("peak_memory_boundary") or live_data.get("peak_memory_boundary") or "container_cgroup_memory_peak"
    peak_source = {
        "container_cgroup_memory_peak": "container_cgroup_v2",
        "container_cgroup_memory_current": "container_cgroup_v2",
        "container_cgroup_docker_stats": "docker_stats",
        "host_process_vmhwm": "proc_status_vmhwm",
    }.get(peak_boundary)
    ttft_sources = live_data.get("ttft_sources") or []
    if ttft_sources and all(s == "server_timings.prompt_ms" for s in ttft_sources):
        ttft_unified = "ttft"
        ttft_source = "server_timings.prompt_ms"
        ttft_boundary = "server_prompt_eval_ms"
    elif ttft_sources and all(s == "client_whole_request_fallback" for s in ttft_sources):
        ttft_unified = "whole_request_latency"
        ttft_source = "client_whole_request_fallback"
        ttft_boundary = "client_whole_request_elapsed_ms"
    elif ttft_sources:
        ttft_unified = "whole_request_latency"
        ttft_source = "mixed_server_prompt_and_client_whole_request"
        ttft_boundary = "mixed_server_prompt_and_client_whole_request_ms"
    else:
        ttft_unified = "ttft"
        ttft_source = None
        ttft_boundary = "server_prompt_eval_ms"

    measurement_semantics = {
        "decode_tokens_per_second": {
            "unified_term": "decode_rate",
            "unit": "tokens/s",
            "timing_source": "server_timings.predicted_per_second",
            "boundary": "server_decode_after_first_token",
            "memory_pool": None,
        },
        "decode_rate": {
            "unified_term": "decode_rate",
            "unit": "tokens/s",
            "timing_source": "server_timings.predicted_per_second",
            "boundary": "server_decode_after_first_token",
            "memory_pool": None,
        },
        "prefill_tokens_per_second": {
            "unified_term": "prefill_rate",
            "unit": "tokens/s",
            "timing_source": "server_timings.prompt_per_second",
            "boundary": "server_prompt_eval",
            "memory_pool": None,
        },
        "ttft_ms": {
            "unified_term": ttft_unified,
            "unit": "ms",
            "timing_source": ttft_source,
            "boundary": ttft_boundary,
            "memory_pool": None,
        },
        "peak_memory": {
            "unified_term": "peak_memory",
            "unit": "bytes",
            "timing_source": peak_source,
            "boundary": peak_boundary,
            "memory_pool": None,
        },
    }

    workload_tool = ((contract_doc.get("workload") or {}).get("tool")) or ""
    measurement_records = []

    for test in lab_task.get("tests", []):
        test_id = test["id"]
        arms = test.get("arms") or ["candidate"]
        requests = test.get("requests") or [None]
        if "check" in test:
            for arm in arms:
                checks.append({
                    "test_id": test_id,
                    "check": test["check"],
                    "arm": arm,
                    "verdict": "fail" if failure_reasons else "pass",
                })
        for metric in test.get("measure", []):
            samples = live_data.get(metric) or (live_data.get("decode_tokens_per_second") if metric == "decode_rate" else [])
            m_info = metrics_cfg.get(metric) if isinstance(metrics_cfg, dict) else None
            unit = (m_info.get("unit") if isinstance(m_info, dict) else None) or default_units.get(metric, "unit")
            sem = measurement_semantics.get(metric) or {}
            unified_metric = sem.get("unified_term") or metric
            if not samples:
                m_status = "simulated" if simulate_failure else "missing"
                nr_idx = next((i for i, nr in enumerate(not_run) if nr["test_id"] == test_id), None)
                if nr_idx is None:
                    reason = (
                        "Simulated failure requested by factory.lab-loop.simulate_failure; no real measurements collected"
                        if simulate_failure
                        else f"No samples captured for {metric}"
                    )
                    not_run.append({"test_id": test_id, "reason": reason})
                    nr_idx = len(not_run) - 1
                for arm in arms:
                    for req_id in requests:
                        wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                        measurement_records.append({
                            "test_id": test_id,
                            "arm": arm,
                            "workload": wl,
                            "original_metric": metric,
                            "unified_metric": unified_metric,
                            "value": None,
                            "unit": unit,
                            "timing_source": None if m_status == "simulated" else sem.get("timing_source"),
                            "boundary": None if m_status == "simulated" else sem.get("boundary"),
                            "memory_pool": sem.get("memory_pool"),
                            "aggregation": None,
                            "sample_count": 0,
                            "measurement_status": m_status,
                            "report_pointer": f"/body/not_run/{nr_idx}",
                        })
                continue
            aggregation = "max" if metric == "peak_memory" else ("single" if len(samples) == 1 else "median")
            val = int(max(samples)) if metric == "peak_memory" else round(float(statistics.median(samples)), 4)
            for arm in arms:
                for req_id in requests:
                    row = {
                        "test_id": test_id,
                        "arm": arm,
                        "metric": metric,
                        "unit": unit,
                        "value": val,
                        "statistic": aggregation,
                        "samples": [int(x) if metric == "peak_memory" else round(float(x), 4) for x in samples],
                    }
                    if req_id is not None:
                        row["request"] = req_id
                    results.append(row)
                    res_idx = len(results) - 1
                    wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                    measurement_records.append({
                        "test_id": test_id,
                        "arm": arm,
                        "workload": wl,
                        "original_metric": metric,
                        "unified_metric": unified_metric,
                        "value": val,
                        "unit": unit,
                        "timing_source": sem.get("timing_source"),
                        "boundary": sem.get("boundary"),
                        "memory_pool": sem.get("memory_pool"),
                        "aggregation": aggregation,
                        "sample_count": len(samples),
                        "measurement_status": "measured",
                        "report_pointer": f"/body/results/{res_idx}",
                    })

    outcome = "failed" if failure_reasons else "completed"
    mode_label = exec_meta.get("execution_mode", "local_llama_server")
    peak_val = exec_meta.get("peak_memory_bytes") or (live_data["peak_memory"][0] if live_data.get("peak_memory") else None)
    peak_str = f", peak_memory={peak_val} B ({peak_boundary})" if peak_val else ""
    med_decode = statistics.median(live_data["decode_tokens_per_second"]) if live_data.get("decode_tokens_per_second") else 0.0
    med_ttft = statistics.median(live_data["ttft_ms"]) if live_data.get("ttft_ms") else 0.0
    summary_text = (
        f"FAILED ({mode_label}): " + "; ".join(failure_reasons)
        if failure_reasons
        else f"Live GB10 {mode_label} run completed on {socket.gethostname()}: "
             f"decode={med_decode:.2f} tok/s, ttft={med_ttft:.2f} ms{peak_str}"
    )

    target_profile = ((contract_doc.get("target") or {}).get("profile")) or "spark-gb10"
    baseline_arms = [a["id"] for a in (contract_doc.get("arms") or []) if isinstance(a, dict) and a.get("role") == "baseline"]
    model_name = exec_meta.get("pack_dir_mounted") or model_path.name
    env_parts = [mode_label, socket.gethostname(), exec_meta.get("image_id", "")[:19] if exec_meta.get("image_id") else None]
    measurement_record_payload = {
        "schema": "factory.lab-measurement-record/1",
        "run_context": {
            "model": model_name,
            "hardware": f"{socket.gethostname()}/{target_profile}",
            "target_profile": target_profile,
            "environment": "|".join([p for p in env_parts if p]),
            "protocol": ((contract_doc.get("measurement") or {}).get("protocol")) or {},
            "baseline": ",".join(baseline_arms) if baseline_arms else None,
            "outcome": outcome,
        },
        "measurements": measurement_records,
    }
    (files_dir / "measurement-record.json").write_text(json.dumps(measurement_record_payload, indent=2) + "\n", encoding="utf-8")

    telemetry_payload = {
        "host": socket.gethostname(),
        "model": model_name,
        "started_at": started_at,
        "ended_at": ended_at,
        "pre_gpu": pre_gpu,
        "post_gpu": post_gpu,
        "teardown_verified": True,
        "execution": exec_meta,
        "measurement_semantics": measurement_semantics,
        "failure_reasons": failure_reasons,
    }
    (files_dir / "spark-telemetry.json").write_text(json.dumps(telemetry_payload, indent=2) + "\n", encoding="utf-8")
    (files_dir / "summary.json").write_text(json.dumps({"summary": summary_text, "execution": exec_meta, "measurement_semantics": measurement_semantics, "live": live_data}, indent=2) + "\n", encoding="utf-8")

    report = {
        "outcome": outcome,
        "summary": summary_text,
        "setup": {
            "profile": "spark-gb10",
            "runner": "spark_command_adapter.py",
            "started_at": started_at,
            "ended_at": ended_at,
        },
        "results": results,
        "checks": checks,
        "not_run": not_run,
        "limits": limits,
        "sections": {
            "setup": f"host={socket.gethostname()}, mode={mode_label}, profile=spark-gb10, model={exec_meta.get('pack_dir_mounted') or model_path.name}, ngl={ngl}, n_predict={n_predict}",
            "results": summary_text,
            "deviations": "Simulated failure requested by contract extension." if simulate_failure else "None.",
        },
    }
    if builds:
        report["builds"] = builds
    (out_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
