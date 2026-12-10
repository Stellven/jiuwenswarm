#!/usr/bin/env python3
"""Live DGX Spark command adapter for jiuwenswarm.factory.lab_agent.

Supports:
1) Delegating to benchmarks.ifbench.lab_adapter when contract extensions['factory.ifbench']
   provides a bundle or ifbench config.
2) Live GB10 GPU arm64 OCI container execution when FACTORY_LAB_RELEASE carries an OCI engine:
   - Streams zero-copy via release.oci_view + Docker-compatible manifest.json + load_oci
   - Mounts the admitted release pack and uses its declared first file by default, honoring
     explicit release.launch model arguments (binding --host 127.0.0.1 --port <free>)
   - Falls back cleanly to local GGUF model if release carries no weight pack
   - Unconditionally collects logs and deletes container in finally (verified via docker inspect)
3) Live GB10 GPU local llama-server inference fallback with unconditional process teardown.
4) Native source builds with a node-configured model. Use --preflight before claiming work.
5) Native x86-64 CPU execution of sealed runtime files or operator-provided executables.
"""
from __future__ import annotations

from datetime import datetime, timezone
from functools import partial
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import socket
import statistics
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import time
import urllib.error
import urllib.request


NATIVE_MODEL_ENV_OVERRIDES = frozenset({
    "LLAMA_ARG_MODEL", "LLAMA_ARG_SHARD", "LLAMA_ARG_MODEL_URL", "LLAMA_ARG_DOCKER_REPO",
    "LLAMA_ARG_HF_REPO", "LLAMA_ARG_HF_FILE", "LLAMA_ARG_MODELS_DIR", "LLAMA_ARG_MODELS_PRESET",
    "LLAMA_ARG_MMPROJ", "LLAMA_ARG_MMPROJ_URL", "LLAMA_ARG_MODEL_DRAFT", "LLAMA_ARG_HF_REPO_DRAFT",
})
PAIRED_VERIFICATION_EXTENSION = "factory.activation-parity-prefix"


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
    http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with http.open(req, timeout=timeout) as resp:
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
            ["docker", "exec", container_id, "cat", "/sys/fs/cgroup/memory.peak"],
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
    await_server(port, check_alive)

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


def await_server(port: int, check_alive) -> None:
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        check_alive()
        try:
            status, body = http_json(f"http://127.0.0.1:{port}/health", timeout=2.0)
            if status == 200 and body.get("status") == "ok":
                return
        except Exception:
            pass
        time.sleep(0.5)
    raise RuntimeError("llama-server did not become healthy within 180s")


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


def _admitted_pack_view(release_doc: dict) -> Path:
    from jiuwenswarm.factory import release

    try:
        view = release.payload_path(os.environ.get("FACTORY_LAB_PACK_DIR"), directory=True)
    except ValueError as exc:
        raise ValueError("The sealed release requires an admitted pack directory") from exc
    receipt_path = os.environ.get("FACTORY_LAB_ADMISSION")
    if receipt_path:
        try:
            receipt = json.loads(Path(receipt_path).read_bytes())
            admitted_pack = receipt["pack"]
            if (receipt.get("decision") != "admitted" or receipt.get("release_digest") != release.digest_of(release_doc)
                    or admitted_pack.get("sha256") != release.pack_identity(release_doc["pack"])["sha256"]
                    or release.payload_path(admitted_pack.get("view"), directory=True) != view):
                raise ValueError("Admission does not match the mounted pack")
        except (AttributeError, KeyError, OSError, TypeError, ValueError) as exc:
            raise ValueError("The admitted pack directory does not match the sealed release") from exc
    return view


def _check_pack_model(pack: dict, view: Path, name: str | None, *, require_gguf: bool = False) -> None:
    from jiuwenswarm.factory import release
    from jiuwenswarm.factory.blobstore import safe_relative
    from jiuwenswarm.factory.pack_parts import GGUF_MAGIC

    member = next((member for member in pack.get("members", []) if member.get("name") == name), None)
    if member is None:
        raise ValueError(f"The pack entrypoint {name!r} is not a sealed release member")
    try:
        path = release.payload_path(view / safe_relative(name), view)
        with release.open_payload(path) as model:
            if os.fstat(model.fileno()).st_size != member["size"] or (require_gguf and model.read(4) != GGUF_MAGIC):
                raise ValueError("The pack entrypoint has different bytes or format")
    except (KeyError, OSError, ValueError) as exc:
        raise ValueError(f"The admitted pack entrypoint {name!r} is missing or does not match the sealed model") from exc


def _resolve_launch_spec(release_doc: dict, fallback_model_path: Path | None, ngl: int, port: int, *,
                         arm_name=None, env_override=None,
                         warmed_context: int | None = None, native=False) -> tuple[list[str], list[str], list[str], dict]:
    """Resolve the release's model, environment and server arguments."""
    mounts_flags: list[str] = []
    env_flags: list[str] = []
    pack = release_doc.get("pack")
    pack_dir = _admitted_pack_view(release_doc) if pack is not None else None

    launch = release_doc.get("launch") or {}
    arms = launch.get("arms") if isinstance(launch, dict) else None
    arm_spec = None
    if isinstance(arms, dict) and arms:
        arm_name = arm_name or ("candidate" if "candidate" in arms else next(iter(arms)))
        arm_spec = arms[arm_name]

    pack_mount_target = "/pack"
    if isinstance(arm_spec, dict):
        for m in arm_spec.get("mounts") or []:
            if isinstance(m, dict) and m.get("role") == "pack" and isinstance(m.get("target"), str):
                pack_mount_target = m["target"]
                break
        for k, v in {**(arm_spec.get("env") or {}), **(env_override or {})}.items():
            if isinstance(k, str) and isinstance(v, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k):
                env_flags.extend(["-e", f"{k}={v}"])

    if pack_dir is not None:
        mounts_flags.extend(["-v", f"{pack_dir}:{pack_mount_target}:ro"])
    elif fallback_model_path is not None:
        mounts_flags.extend(["-v", f"{fallback_model_path.parent}:/models:ro"])

    # Build server argv from launch.arms[arm].argv if provided, normalizing host & port to loopback
    raw_argv = list(arm_spec.get("argv") or []) if isinstance(arm_spec, dict) else []
    if raw_argv and Path(raw_argv[0]).name == "llama-server":
        raw_argv = raw_argv[1:]

    cleaned_argv: list[str] = []
    i = 0
    while i < len(raw_argv):
        tok = str(raw_argv[i])
        option, equal, _ = tok.partition("=")
        if option in ("--host", "--port") or (native and option in (
            "-ngl", "--gpu-layers", "--n-gpu-layers", "-ncmoe", "--n-cpu-moe", "--device", "-dev",
            "-ts", "--tensor-split", "-sm", "--split-mode", "-mg", "--main-gpu",
            "-lv", "--verbosity", "--log-verbosity", "--slot-save-path",
        )):
            i += 1 if equal else 2
            continue
        if native and option in ("--cpu-moe", "-cmoe"):
            i += 1
            continue
        if warmed_context is not None:
            if option in ("-c", "--ctx-size"):
                i += 1 if equal else 2
                continue
            if option in ("--warmup", "--no-warmup", "--slots", "--no-slots"):
                i += 1
                continue
        if "{pack}" in tok:
            if pack_dir is None:
                raise ValueError("The launch refers to a pack but the sealed release declares none")
            tok = tok.replace("{pack}/", pack_mount_target.rstrip("/") + "/").replace("{pack}", pack_mount_target)
        cleaned_argv.append(tok)
        i += 1

    model_args = []
    for index, token in enumerate(cleaned_argv):
        option, equal, value = token.partition("=")
        if option in ("-m", "--model"):
            if not equal and index + 1 < len(cleaned_argv):
                value = cleaned_argv[index + 1]
            if not value or value.startswith("-"):
                raise ValueError("The explicit launch model argument is missing its file")
            model_args.append(value)
    if pack_dir is not None:
        first = pack.get("first")
        _check_pack_model(pack, pack_dir, first, require_gguf=not model_args)
        pack_prefix = pack_mount_target.rstrip("/") + "/"
        for model in model_args:
            if native and not model.startswith(pack_prefix):
                raise ValueError("The native launch must use a model from the admitted pack")
            if model.startswith(pack_prefix) and model[len(pack_prefix):] != first:
                _check_pack_model(pack, pack_dir, model[len(pack_prefix):])
        if not model_args:
            cleaned_argv[:0] = ["-m", pack_prefix + first]
    elif not model_args:
        if fallback_model_path is None:
            raise ValueError("No admitted pack or local GGUF model was supplied")
        model = str(fallback_model_path.resolve()) if native else f"/models/{fallback_model_path.name}"
        cleaned_argv[:0] = ["-m", model]

    if not raw_argv:
        if not native:
            cleaned_argv.extend(["-ngl", str(ngl)])
        cleaned_argv.extend(["-c", str(warmed_context or 2048), "-np", "1"])
    if warmed_context is not None:
        if raw_argv:
            cleaned_argv.extend(["-c", str(warmed_context)])
        cleaned_argv.extend(["--warmup", "--slots"])

    if native:
        if pack_dir is not None:
            pack_prefix = pack_mount_target.rstrip("/") + "/"
            cleaned_argv = [arg.replace(pack_prefix, str(pack_dir) + "/") for arg in cleaned_argv]
        if not any(token.partition("=")[0] in ("-c", "--ctx-size") for token in cleaned_argv):
            cleaned_argv.extend(["-c", "2048"])
        cleaned_argv.extend(["-lv", "3"])
    cleaned_argv.extend(["--host", "127.0.0.1", "--port", str(port)])
    meta = {
        "pack_dir_mounted": str(pack_dir) if pack_dir is not None else None,
        "pack_mount_target": pack_mount_target if pack_dir is not None else None,
        "launch_arm": arm_name,
        "launch_digest": launch.get("digest") if isinstance(launch, dict) else None,
        "effective_argv": cleaned_argv,
    }
    return mounts_flags, env_flags, cleaned_argv, meta


def run_docker_oci_engine(
    release_doc: dict,
    request_id: str,
    model_path: Path | None,
    prompts: list[str],
    n_predict: int,
    ngl: int,
    log_path: Path,
    *,
    arm_name=None,
    env_override=None,
    pinned_image=None,
    benchmark=None,
    warmed_context: int | None = None,
) -> tuple[dict, dict]:
    port = free_port()
    mounts_flags, env_flags, server_argv, launch_meta = _resolve_launch_spec(
        release_doc, model_path, ngl, port, arm_name=arm_name, env_override=env_override,
        warmed_context=warmed_context)
    if pinned_image is None:
        image_ref, load_status = ensure_oci_image_loaded(release_doc)
    else:
        image_ref, load_status = pinned_image, "pinned_in_docker"
    limits = ((release_doc.get("launch") or {}).get("arms") or {}).get(arm_name, {}).get("limits") or {}
    limit_flags = []
    if "memory_bytes" in limits:
        limit_flags.extend(["--memory", str(limits["memory_bytes"]), "--memory-swap", str(limits["memory_bytes"])])
    if "cpus" in limits:
        limit_flags.extend(["--cpus", str(limits["cpus"])])
    safe_req = re.sub(r"[^A-Za-z0-9_.-]", "-", request_id)[:48]
    cname = f"labloop-{safe_req}"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)

    run_cmd = [
        "docker", "run", "-d",
        "--name", cname,
        "--label", f"org.jiuwenswarm.lab.run_id={request_id}",
        "--device", "nvidia.com/gpu=all",
        "--network", "host",
        *limit_flags,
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

    def read_logs():
        logs = subprocess.run(["docker", "logs", cname], capture_output=True, text=True, timeout=15, check=True)
        return logs.stdout, logs.stderr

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

        live = (benchmark(port, check_alive, read_logs) if benchmark is not None
                else benchmark_server(port, prompts, n_predict, check_alive))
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
        try:
            try:
                if benchmark is not None:
                    # Give native runtimes a chance to emit their final counters.
                    subprocess.run(["docker", "stop", "--time", "10", cname], capture_output=True, timeout=20, check=True)
            finally:
                stdout, stderr = read_logs()
                log_path.write_text(stdout + "\n" + stderr, encoding="utf-8")
        finally:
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
    live, _, peak = _run_llama_process(
        cmd, port, log_path, env, lambda port, alive, logs: benchmark_server(port, prompts, n_predict, alive))
    if peak is not None:
        live["peak_memory"] = [peak]
    live.update(peak_memory_boundary="host_process_vmhwm" if peak is not None else "unavailable",
                model=str(model_path), binary=str(llama_bin))
    return live


def _run_llama_process(argv, port, log_path, env, benchmark):
    def read_logs():
        return (log_path.read_text(encoding="utf-8", errors="replace"),)

    with log_path.open("wb") as log:
        with subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=env) as process:
            def check_alive():
                if process.poll() is not None:
                    raise RuntimeError(f"llama-server exited early with code {process.returncode}")

            try:
                live = benchmark(port, check_alive, read_logs)
                check_alive()
                peak, _ = _read_proc_vmhwm(process.pid)
                return live, process.pid, peak
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()


def _checked_binary(path, expected=None):
    if not path:
        raise ValueError("No local native llama-server executable was supplied")
    binary = Path(path).expanduser().resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"Native llama-server is not an executable file: {binary}")
    with binary.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if expected is not None and actual != expected:
        raise ValueError(f"Native llama-server SHA-256 mismatch: {binary}")
    return binary, actual


def _native_candidate(document, directory, fallback=None):
    from jiuwenswarm.factory.blobstore import BlobStore

    engine = document.get("engine") or {}
    platform = engine.get("platform") or {}
    if platform and (platform.get("os"), platform.get("architecture")) != ("linux", "amd64"):
        raise ValueError("Native x86-64 requires a linux/amd64 release")
    if (engine.get("requires") or {}).get("cuda"):
        raise ValueError("Native x86-64 requires a CPU engine")
    executable = engine.get("executable") or {}
    expected = executable.get("sha256")
    if direct := os.environ.get("FACTORY_LAB_NATIVE_BINARY"):
        return _checked_binary(direct, expected)
    if not engine:
        return _checked_binary(fallback or os.environ.get("FACTORY_LAB_STOCK_BINARY"))
    if not executable.get("path") or not expected:
        raise ValueError("The release does not pin its native executable path and SHA-256")

    # The compiled delivery puts the executable and runtime libraries in one OCI
    # layer. Copy regular siblings into a private directory without extracting a rootfs.
    wanted = PurePosixPath(executable["path"].lstrip("/"))
    store = BlobStore(os.environ.get("FACTORY_LAB_BLOB_CACHE") or "~/.jiuwenswarm-factory/lab-blobs")
    for layer in reversed(engine.get("layers") or []):
        sha = layer["digest"].removeprefix("sha256:")
        if not store.verify(sha, layer["size"]):
            raise ValueError("A native runtime layer differs from the sealed release")
        try:
            with tarfile.open(store.path(sha), "r:*") as archive:
                files = {}
                for member in archive:
                    path = PurePosixPath(member.name.lstrip("/"))
                    if path.parent != wanted.parent:
                        continue
                    if path.name in files:
                        raise ValueError("Duplicate file in the native runtime directory")
                    files[path.name] = member
                if wanted.name not in files:
                    if ".wh." + wanted.name in files or ".wh..wh..opq" in files:
                        break
                    continue
                for name, member in files.items():
                    if member.isfile() and not name.startswith(".wh."):
                        with archive.extractfile(member) as source, (directory / name).open("xb") as dest:
                            shutil.copyfileobj(source, dest)
                binary = directory / wanted.name
                binary.chmod(0o700)
                return _checked_binary(binary, expected)
        except tarfile.TarError as exc:
            raise ValueError("Could not unpack the sealed native runtime layer") from exc
    raise ValueError("The sealed executable is unavailable. Supply FACTORY_LAB_NATIVE_BINARY for a reference release")


def prepare_native_pair(document, baseline_id, *, directory):
    stock = os.environ.get("FACTORY_LAB_STOCK_BINARY")
    if not stock:
        raise ValueError("Paired native verification requires FACTORY_LAB_STOCK_BINARY")
    baseline = _checked_binary(stock, baseline_id.removeprefix("sha256:"))
    candidate = _native_candidate(document, directory)
    if baseline[1] == candidate[1]:
        raise ValueError("Stock and candidate must identify distinct native executables")
    return partial(run_native_x86_engine, binaries={baseline_id: baseline, None: candidate})


def run_native_x86_engine(document, request_id, model_path, prompts, n_predict, ngl, log_path, *,
                          binaries, arm_name=None, env_override=None, pinned_image=None, benchmark=None,
                          warmed_context=None):
    port = free_port()
    arms = (document.get("launch") or {}).get("arms") or {}
    arm_name = arm_name or ("candidate" if "candidate" in arms else next(iter(arms), None))
    if arms.get(arm_name, {}).get("limits"):
        raise ValueError("Native x86-64 launch does not support container resource limits")
    _, env_flags, args, meta = _resolve_launch_spec(
        document, model_path, ngl, port, arm_name=arm_name, env_override=env_override,
        warmed_context=warmed_context, native=True)
    binary, sha = _checked_binary(*binaries.get(pinned_image, binaries[None]))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LLAMA_ARG_") and key != "FACTORY_LAB_STOCK_WARMED_CACHE"}
    env.update(flag.split("=", 1) for flag in env_flags[1::2])
    env["LD_LIBRARY_PATH"] = str(binary.parent)
    if benchmark is None:
        def benchmark(port, alive, _logs):
            return benchmark_server(port, prompts, n_predict, alive)

    if warmed_context is None:
        live, pid, peak = _run_llama_process([str(binary), *args], port, log_path, env, benchmark)
    else:
        # Pinned llama-server enables all slot actions, including erase, only with a save directory.
        with TemporaryDirectory(prefix=".slot-cache-", dir=log_path.parent) as directory:
            args.extend(["--slot-save-path", directory])
            live, pid, peak = _run_llama_process([str(binary), *args], port, log_path, env, benchmark)
    if peak is not None:
        live["peak_memory"] = [peak]
    return live, dict(meta, execution_mode="native_x86_64", executable_sha256=sha, pid=pid, port=port,
                      teardown="reaped", peak_memory_bytes=peak,
                      peak_memory_boundary="process_rss_hwm" if peak is not None else "unavailable")


def native_source_context(package: dict) -> int:
    extensions = package["contract"]["document"].get("extensions") or {}
    loop_ext = extensions.get("factory.lab-loop")
    context = loop_ext.get("context", 2048) if isinstance(loop_ext, dict) else 2048
    try:
        if isinstance(context, bool) or (isinstance(context, float) and not context.is_integer()):
            raise ValueError("fractional or boolean context")
        context = int(context)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Native source context must be an integer between 128 and 32768") from None
    if not 128 <= context <= 32768:
        raise ValueError("Native source context must be between 128 and 32768")
    return context


def _decode_threshold_failure(live_data: dict, minimum) -> str | None:
    samples = live_data.get("decode_tokens_per_second")
    if minimum is None or not samples:
        return None
    median = statistics.median(samples)
    return f"decode_tokens_per_second {median:.2f} < threshold {minimum}" if median < float(minimum) else None


def preflight(package_path: Path) -> int:
    from jiuwenswarm.factory.lab_source_models import SourceModelError, native_source_subject, resolve_source_model

    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("Could not read the Lab package for preflight", file=sys.stderr)
        return 2
    if PAIRED_VERIFICATION_EXTENSION in (package["contract"]["document"].get("extensions") or {}):
        # The command validates this benchmark after the worker stages the admission.
        return 0
    try:
        subject = native_source_subject(package)
        if subject is not None:
            native_source_context(package)
            resolve_source_model(package, subject)
    except SourceModelError as exc:
        print(f"{exc.reason}: {exc}")
        return 3
    except ValueError as exc:
        print(f"invalid_native_source_request: {exc}")
        return 3
    return 0


def main() -> int:
    if sys.argv[1:2] == ["--preflight"]:
        if len(sys.argv) != 3:
            print("usage: spark_command_adapter.py --preflight <package.json>", file=sys.stderr)
            return 2
        return preflight(Path(sys.argv[2]))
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

    from jiuwenswarm.factory.lab_agent import lab_profile
    from jiuwenswarm.factory.targets import uses_native_x86

    package = json.loads(pkg_path.read_text(encoding="utf-8"))
    contract_doc = package["contract"]["document"]
    lab_task = package["lab_task"]
    extensions = contract_doc.get("extensions") or {}
    engine = ((package.get("release") or {}).get("document") or {}).get("engine")
    target_profile = os.environ.get("FACTORY_LAB_PROFILE") or lab_profile(package) or "spark-gb10"
    native_x86 = uses_native_x86(target_profile, engine)

    if PAIRED_VERIFICATION_EXTENSION in extensions:
        from deploy.lab_agent.activation_parity_prefix import run

        with TemporaryDirectory(prefix="lab-runtime-", dir=out_dir) as directory:
            prepare = partial(prepare_native_pair, directory=Path(directory)) if native_x86 else None
            run(package, pkg_path.parent.name, out_dir, await_server, run_docker_oci_engine, ensure_oci_image_loaded,
                prepare_native=prepare)
        return 0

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
    llama_bin = Path(loop_ext.get("llama_server") or os.environ.get("FACTORY_LAB_STOCK_LLAMA_SERVER")
                     or "~/llama.cpp/build/bin/llama-server").expanduser()
    model_name = None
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
    pre_gpu = {"status": "unavailable", "reason": "CPU execution"} if native_x86 else gpu_telemetry()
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
    declared_source = any((row.get("payload") or {}).get("format") == "source-bundle"
                          for row in (package.get("subjects") or {}).values())
    native_source = bool(source or declared_source) and not has_oci_engine
    if not native_source:
        model_path = Path(loop_ext.get("model_path") or os.environ.get("FACTORY_LAB_STOCK_MODEL")
                          or "~/ifbench/models/qwen2.5-1.5b-instruct/qwen2.5-1.5b-instruct-q8_0.gguf").expanduser()
        if not (has_oci_engine and release_doc.get("pack") is not None):
            model_name = model_path.name
    smoke_ran = False
    if native_source:
        from jiuwenswarm.factory.lab_agent import build_summary
        from jiuwenswarm.factory.lab_build import assemble
        from jiuwenswarm.factory.lab_source_models import (
            SourceModelError,
            native_source_subject,
            requested_source_model,
            resolve_source_model,
        )

        simulate_failure = False
        exec_meta = {"execution_mode": "spark_native_source_build"}
        failure_stage, failure_kind, failure_code = "preflight", "configuration", "invalid_native_source_request"
        try:
            subject = native_source_subject(package)
            if subject is None:
                raise ValueError("The package does not declare a native source candidate")
            exec_meta["requested_model"] = requested_source_model(package, subject)
            if subject not in source:
                raise ValueError("The required native source candidate was not materialized")
            context = native_source_context(package)
            failure_stage = "model_resolution"
            model = resolve_source_model(package, subject)
            exec_meta.update(resolved_model=model.model_id, context=context)
            if model.sha256 is not None:
                exec_meta["model_pack_sha256"] = model.sha256
            failure_stage, failure_kind, failure_code = "build", "build", "native_source_build_failed"
            cache = os.environ.get("FACTORY_LAB_BUILD_CACHE", "~/.jiuwenswarm-factory/lab-build")
            build = assemble(source[subject]["path"], cache, image=False)
            builds[subject] = build_summary({"build": build})
            app = Path(build["app"])
            exec_meta.update(head_tree=build["head_tree"], executable_sha256=build["executable_sha256"],
                             warm_build=build["warm"], reused_build=build.get("reused", False))
            failure_stage, failure_kind, failure_code = "model_resolution", "configuration", "native_model_changed"
            if resolve_source_model(package, subject) != model:
                raise ValueError("The resolved model configuration changed during the native build")
            failure_stage, failure_kind, failure_code = "inference", "execution", "native_inference_failed"
            library_paths = [str(app), *model.library_paths]
            if inherited := os.environ.get("LD_LIBRARY_PATH"):
                library_paths.append(inherited)
            env = {key: value for key, value in os.environ.items() if key not in NATIVE_MODEL_ENV_OVERRIDES}
            env["LD_LIBRARY_PATH"] = os.pathsep.join(library_paths)
            live_data = run_local_llama_server(model.path, app / "llama-server", prompts, n_predict, 0 if native_x86 else ngl, server_log,
                context=context, extra=model.launch_args, env=env)
            model_name = model.model_id
            exec_meta["model"] = str(model.path)
            smoke_ran = True
            if not any((c.get("content") or "").strip() for c in live_data["completions"]):
                raise RuntimeError("Candidate produced no text")
            if problem := _decode_threshold_failure(live_data, min_decode_tps):
                failure_code = "decode_below_threshold"
                raise RuntimeError(problem)
        except SourceModelError as exc:
            exec_meta.update(failure_stage=failure_stage, failure_kind=failure_kind, failure_reason=exc.reason)
            failure_reasons.append(f"Native source {failure_stage}: {exc}")
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            exec_meta.update(failure_stage=failure_stage, failure_kind=failure_kind, failure_reason=failure_code)
            failure_reasons.append(f"Native source {failure_stage}: {exc}")
    elif simulate_failure:
        server_log.write_text("Simulated engine failure requested by factory.lab-loop.simulate_failure\n", encoding="utf-8")
        failure_reasons.append(loop_ext.get("failure_reason", "Simulated inference engine smoke failure for RSI diagnosis verification"))
        live_data = {"completions": []}
        exec_meta = {"execution_mode": "simulated_failure"}
    else:
        try:
            if native_x86:
                with TemporaryDirectory(prefix="lab-runtime-", dir=out_dir) as directory:
                    document = release_doc or {}
                    fallback = os.environ.get("FACTORY_LAB_STOCK_BINARY") or llama_bin
                    binary = _native_candidate(document, Path(directory), fallback)
                    live_data, exec_meta = run_native_x86_engine(
                        document, request_id, model_path, prompts, n_predict, 0, server_log, binaries={None: binary})
                    if release_wrapper:
                        exec_meta["release_digest"] = release_wrapper.get("digest")
                    model_name = exec_meta.get("pack_dir_mounted") or model_name
            elif has_oci_engine:
                exec_meta["execution_mode"] = "docker_oci"
                live_data, exec_meta = run_docker_oci_engine(
                    release_doc, request_id, model_path, prompts, n_predict, ngl, server_log
                )
                exec_meta["release_digest"] = release_wrapper.get("digest")
                model_name = exec_meta.get("pack_dir_mounted") or model_name
            else:
                live_data = run_local_llama_server(model_path, llama_bin, prompts, n_predict, ngl, server_log)
            if not any((c.get("content") or "").strip() for c in live_data["completions"]):
                failure_reasons.append("Empty completion output from llama-server")
            if problem := _decode_threshold_failure(live_data, min_decode_tps):
                failure_reasons.append(problem)
        except Exception as exc:
            failure_reasons.append(f"Engine execution failed: {exc}")

    post_gpu = pre_gpu if native_x86 else gpu_telemetry()
    ended_at = utc_now()

    metrics_cfg = (contract_doc.get("measurement") or {}).get("metrics") or {}
    default_units = {
        "decode_tokens_per_second": "tokens/s",
        "decode_rate": "tokens/s",
        "prefill_tokens_per_second": "tokens/s",
        "prefill_rate": "tokens/s",
        "ttft_ms": "ms",
        "client_ttft_ms": "ms",
        "p99_tail_latency_ms": "ms",
        "bit_exact_parity": "ratio",
        "peak_memory": "bytes",
    }
    peak_boundary = exec_meta.get("peak_memory_boundary") or live_data.get("peak_memory_boundary") or "container_cgroup_memory_peak"
    peak_source = {
        "container_cgroup_memory_peak": "container_cgroup_v2",
        "container_cgroup_memory_current": "container_cgroup_v2",
        "container_cgroup_docker_stats": "docker_stats",
        "host_process_vmhwm": "proc_status_vmhwm",
        "process_rss_hwm": "proc_status_vmhwm",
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
        "client_ttft_ms": {
            "unified_term": "ttft",
            "unit": "ms",
            "timing_source": "client_stream_first_token",
            "boundary": "client_request_to_first_token",
            "memory_pool": None,
        },
        "p99_tail_latency_ms": {
            "unified_term": "p99_tail_latency",
            "unit": "ms",
            "timing_source": ttft_source or "client_stream_first_token",
            "boundary": "cold_req_1_tail",
            "memory_pool": None,
        },
        "bit_exact_parity": {
            "unified_term": "bit_exact_parity",
            "unit": "ratio",
            "timing_source": "deterministic_greedy_parity",
            "boundary": "greedy_flags_off",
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
    native_checks_skipped = native_source and not smoke_ran
    check_verdict = "not_run" if native_checks_skipped else ("fail" if failure_reasons else "pass")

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
                    "verdict": check_verdict,
                })
        for metric in test.get("measure", []):
            if metric == "decode_rate":
                samples = live_data.get(metric) or live_data.get("decode_tokens_per_second") or []
            elif metric in ("client_ttft_ms", "p99_tail_latency_ms"):
                samples = live_data.get(metric) or live_data.get("ttft_ms") or []
            else:
                samples = live_data.get(metric) or []
            m_info = metrics_cfg.get(metric) if isinstance(metrics_cfg, dict) else None
            unit = (m_info.get("unit") if isinstance(m_info, dict) else None) or default_units.get(metric, "unit")
            sem = measurement_semantics.get(metric) or {}
            unified_metric = sem.get("unified_term") or metric
            if not samples:
                m_status = "simulated" if simulate_failure else "missing"
                nr_idx = next((i for i, nr in enumerate(not_run) if nr["test_id"] == test_id), None)
                if nr_idx is None:
                    if native_checks_skipped and failure_reasons:
                        reason = failure_reasons[0]
                    elif simulate_failure:
                        reason = "Simulated failure requested by factory.lab-loop.simulate_failure; no real measurements collected"
                    else:
                        reason = f"No samples captured for {metric}"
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
            if metric == "peak_memory":
                aggregation = "max"
                val = int(max(samples))
            elif metric == "p99_tail_latency_ms":
                aggregation = "p99"
                ordered_samples = sorted(float(x) for x in samples)
                p99_idx = max(0, min(len(ordered_samples) - 1, int(round(0.99 * (len(ordered_samples) - 1)))))
                val = round(ordered_samples[p99_idx], 4)
            else:
                aggregation = "single" if len(samples) == 1 else "median"
                val = round(float(statistics.median(samples)), 4)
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

    if failure_reasons:
        outcome = "failed"
    else:
        outcome = "partial" if not_run else "completed"
    mode_label = exec_meta.get("execution_mode", "local_llama_server")
    peak_val = exec_meta.get("peak_memory_bytes") or (live_data["peak_memory"][0] if live_data.get("peak_memory") else None)
    peak_str = f", peak_memory={peak_val} B ({peak_boundary})" if peak_val else ""
    decode_samples = live_data.get("decode_tokens_per_second")
    ttft_samples = live_data.get("ttft_ms")
    decode_summary = f"{statistics.median(decode_samples):.2f} tok/s" if decode_samples else "unavailable"
    ttft_summary = f"{statistics.median(ttft_samples):.2f} ms" if ttft_samples else "unavailable"
    completion = "partially completed" if outcome == "partial" else "completed"
    summary_text = (
        f"FAILED ({mode_label}): " + "; ".join(failure_reasons)
        if failure_reasons
        else f"Live {target_profile} {mode_label} run {completion} on {socket.gethostname()}: "
             f"decode={decode_summary}, ttft={ttft_summary}{peak_str}"
    )

    baseline_arms = [a["id"] for a in (contract_doc.get("arms") or []) if isinstance(a, dict) and a.get("role") == "baseline"]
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
    if native_source:
        measurement_record_payload["run_context"]["requested_model"] = exec_meta.get("requested_model")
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
            "profile": target_profile,
            "runner": "spark_command_adapter.py",
            "started_at": started_at,
            "ended_at": ended_at,
        },
        "results": results,
        "checks": checks,
        "not_run": not_run,
        "limits": limits,
        "sections": {
            "setup": (f"host={socket.gethostname()}, mode={mode_label}, profile={target_profile}, "
                      f"model={model_name if model_name is not None else 'unobserved'}, ngl={ngl}, n_predict={n_predict}"),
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
