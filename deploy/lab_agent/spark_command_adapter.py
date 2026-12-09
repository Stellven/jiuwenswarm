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
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import math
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


NATIVE_MODEL_ENV_OVERRIDES = frozenset({
    "LLAMA_ARG_MODEL", "LLAMA_ARG_SHARD", "LLAMA_ARG_MODEL_URL", "LLAMA_ARG_DOCKER_REPO",
    "LLAMA_ARG_HF_REPO", "LLAMA_ARG_HF_FILE", "LLAMA_ARG_MODELS_DIR", "LLAMA_ARG_MODELS_PRESET",
    "LLAMA_ARG_MMPROJ", "LLAMA_ARG_MMPROJ_URL", "LLAMA_ARG_MODEL_DRAFT", "LLAMA_ARG_HF_REPO_DRAFT",
})

MAX_PINNED_PROMPT_BYTES = 1 << 20
PINNED_REQUEST_PARAMS = frozenset({
    "n_predict", "max_tokens", "temperature", "seed", "cache_prompt", "stream", "stop", "top_k", "top_p",
    "min_p", "ignore_eos", "typical_p", "repeat_penalty", "repeat_last_n",
})


class PinnedTestUnavailable(ValueError):
    """A compiled test cannot run with its exact pins on this worker."""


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


def _wait_for_server(port: int, check_alive) -> None:
    deadline = time.monotonic() + 180.0
    while time.monotonic() < deadline:
        check_alive()
        try:
            status, body = http_json(f"http://127.0.0.1:{port}/health", timeout=2.0)
            if status == 200 and body.get("status") == "ok":
                return
        except Exception:
            time.sleep(0.5)
    raise RuntimeError("llama-server did not become healthy within 180s")


def benchmark_server(port: int, prompts: list[str], n_predict: int, check_alive) -> dict:
    _wait_for_server(port, check_alive)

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


def _pinned_prompt(contract_doc: dict, release_doc: dict, pin: dict) -> str:
    from jiuwenswarm.factory import release
    from jiuwenswarm.factory.blobstore import safe_relative

    reference, digest = pin["ref"], pin["sha256"]
    source = (contract_doc.get("inputs") or {}).get(reference) or {}
    if not isinstance(source, dict) or source.get("sha256", digest) != digest:
        raise PinnedTestUnavailable(f"workload_digest_mismatch: {reference!r} differs from the sealed contract input")

    candidates = []
    if inputs := os.environ.get("FACTORY_LAB_INPUTS"):
        root = Path(inputs) / "workload"
        for asset in (release_doc.get("workload") or {}).get("assets", []):
            if asset.get("sha256") == digest:
                candidates.append((root, safe_relative(asset["name"]), asset["size"]))
    if source.get("repo_path"):
        candidates.append((Path(__file__).resolve().parents[2], safe_relative(source["repo_path"]), source.get("size")))

    observed = False
    for root, relative, expected_size in candidates:
        try:
            resolved_root = release.payload_path(root, directory=True)
            path = release.payload_path(resolved_root / relative, resolved_root)
            with release.open_payload(path) as stream:
                size = os.fstat(stream.fileno()).st_size
                if size > MAX_PINNED_PROMPT_BYTES:
                    raise PinnedTestUnavailable(f"workload_unsupported: {reference!r} exceeds the Spark text input limit")
                raw = stream.read(MAX_PINNED_PROMPT_BYTES + 1)
        except PinnedTestUnavailable:
            raise
        except (OSError, ValueError):
            continue
        observed = True
        if (size != len(raw) or size > MAX_PINNED_PROMPT_BYTES
                or any(expected is not None and expected != size for expected in (expected_size, source.get("size")))
                or hashlib.sha256(raw).hexdigest() != digest):
            continue
        try:
            prompt = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise PinnedTestUnavailable(f"workload_unsupported: {reference!r} is not a UTF-8 text input") from exc
        if not prompt:
            raise PinnedTestUnavailable(f"workload_unsupported: {reference!r} is empty")
        return prompt
    reason = "workload_digest_mismatch" if observed else "workload_unavailable"
    raise PinnedTestUnavailable(f"{reason}: no usable bytes for {reference!r} at SHA-256 {digest}")


def _compiled_test_requests(contract_doc: dict, release_doc: dict, test: dict, benchmark_sha256: str) -> list[dict]:
    from jiuwenswarm.factory.lab_packaging import compiled_workload_requests

    if test["profiled"]:
        raise PinnedTestUnavailable("profiler_unavailable: this Spark runner has no verified profiler for the compiled test")
    benchmark = test["benchmark"]
    if benchmark["ref"] != "llama-server":
        raise PinnedTestUnavailable(
            f"benchmark_unavailable: {benchmark['ref']!r} at SHA-256 {benchmark['sha256']} has no installed Spark runner")
    if benchmark["sha256"] != benchmark_sha256:
        raise PinnedTestUnavailable(
            f"benchmark_digest_mismatch: installed llama-server benchmark is {benchmark_sha256}, expected {benchmark['sha256']}")
    workload = test["workload"]
    requests = compiled_workload_requests(contract_doc, workload["ref"])
    if not requests:
        raise PinnedTestUnavailable(f"workload_unavailable: no sealed contract request uses {workload['ref']!r}")
    prompt = _pinned_prompt(contract_doc, release_doc, workload)
    prepared = []
    for request in requests:
        params = dict(request.get("params") or {})
        if unsupported := params.keys() - PINNED_REQUEST_PARAMS:
            raise PinnedTestUnavailable(f"workload_unsupported: unsupported parameters for {request['id']!r}: {', '.join(sorted(unsupported))}")
        max_tokens = params.pop("max_tokens", None)
        generation = params.get("n_predict", max_tokens)
        if (type(generation) is not int or generation < 1
                or max_tokens is not None and max_tokens != generation):
            raise PinnedTestUnavailable(f"workload_unsupported: {request['id']!r} requires one bounded generation length")
        if type(params.get("stream", False)) is not bool:
            raise PinnedTestUnavailable(f"workload_unsupported: stream must be boolean for {request['id']!r}")
        expect = request.get("expect") or {}
        if not isinstance(expect, dict) or expect.keys() - {"rendered_prompt_tokens"}:
            raise PinnedTestUnavailable(f"workload_unsupported: unsupported expectations for {request['id']!r}")
        prepared.append({"id": request["id"], "payload": {**params, "prompt": prompt, "n_predict": generation},
                         "expect": expect, "repeats": test["repeats"]})
    return prepared


def _pinned_completion(port: int, payload: dict) -> tuple[dict, float | None, float]:
    url = f"http://127.0.0.1:{port}/completion"
    started = time.monotonic()
    if not payload.get("stream"):
        _, body = http_json(url, payload, timeout=120.0)
        return body, None, (time.monotonic() - started) * 1000.0

    req = urllib.request.Request(url, json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    pieces = []
    body = {}
    first_ms = None
    stopped = False
    with urllib.request.urlopen(req, timeout=120.0) as response:
        for raw in response:
            elapsed = time.monotonic() - started
            if elapsed > 120.0:
                raise RuntimeError("Pinned streamed completion exceeded 120 seconds")
            if not raw.startswith(b"data:"):
                continue
            data = raw[5:].strip()
            if data == b"[DONE]":
                stopped = True
                break
            if not data:
                continue
            event = json.loads(data)
            if event.get("error"):
                raise RuntimeError("The pinned completion stream returned an error")
            if piece := event.get("content"):
                if first_ms is None:
                    first_ms = elapsed * 1000.0
                pieces.append(piece)
            body.update(event)
            if event.get("stop") is True:
                stopped = True
                break
    if not stopped:
        raise RuntimeError("The pinned completion stream ended without a completion event")
    return {**body, "content": "".join(pieces)}, first_ms, (time.monotonic() - started) * 1000.0


def _benchmark_pinned_server(port: int, requests: list[dict], check_alive, launched: float) -> dict:
    _wait_for_server(port, check_alive)
    live = {"requests": {}, "load_seconds": [time.monotonic() - launched]}
    for request in requests:
        measured = live["requests"][request["id"]] = {"completions": []}
        for repeat in range(request["repeats"]):
            check_alive()
            body, first_ms, total_ms = _pinned_completion(port, request["payload"])
            if not (body.get("content") or "").strip():
                raise RuntimeError(f"Pinned request {request['id']!r} returned empty output on repeat {repeat + 1}")
            timings = body.get("timings") or {}
            if "rendered_prompt_tokens" in request["expect"]:
                expected = request["expect"]["rendered_prompt_tokens"]
                observed = body.get("tokens_evaluated")
                if type(expected) is not int or type(observed) is not int or observed != expected:
                    raise RuntimeError(f"Pinned request {request['id']!r} expected {expected!r} prompt tokens, observed {observed!r}")
            for metric, value in (
                ("decode_tokens_per_second", timings.get("predicted_per_second")),
                ("prefill_tokens_per_second", timings.get("prompt_per_second")),
                ("server_prompt_eval_ms", timings.get("prompt_ms")),
                ("client_ttft_ms", first_ms),
                ("total_request_duration_ms", total_ms),
            ):
                if (type(value) in (int, float) and math.isfinite(value) and value >= 0
                        and (not metric.endswith("_per_second") or value > 0)):
                    measured.setdefault(metric, []).append(value)
            measured["completions"].append({"repeat": repeat + 1, "content": body["content"][:200],
                                            "tokens_predicted": body.get("tokens_predicted"), "timings": timings})
    return live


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


def _resolve_launch_spec(release_doc: dict, fallback_model_path: Path, ngl: int, port: int) -> tuple[list[str], list[str], list[str], dict]:
    """Build container mounts (-v), env (-e), and server argv from release.pack + release.launch."""
    mounts_flags: list[str] = []
    env_flags: list[str] = []
    pack = release_doc.get("pack")
    pack_dir = _admitted_pack_view(release_doc) if pack is not None else None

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

    if pack_dir is not None:
        mounts_flags.extend(["-v", f"{pack_dir}:{pack_mount_target}:ro"])
    else:
        mounts_flags.extend(["-v", f"{fallback_model_path.parent}:/models:ro"])

    # Build server argv from launch.arms[arm].argv if provided, normalizing host & port to loopback
    raw_argv = list(arm_spec.get("argv") or []) if isinstance(arm_spec, dict) else []
    if raw_argv and Path(raw_argv[0]).name == "llama-server":
        raw_argv = raw_argv[1:]

    cleaned_argv: list[str] = []
    i = 0
    while i < len(raw_argv):
        tok = str(raw_argv[i])
        if tok in ("--host", "--port"):
            i += 2
            continue
        if tok.startswith(("--host=", "--port=")):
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
            if model.startswith(pack_prefix) and model[len(pack_prefix):] != first:
                _check_pack_model(pack, pack_dir, model[len(pack_prefix):])
        if not model_args:
            cleaned_argv[:0] = ["-m", pack_prefix + first]
    elif not model_args:
        cleaned_argv[:0] = ["-m", f"/models/{fallback_model_path.name}"]

    if not raw_argv:
        cleaned_argv.extend(["-ngl", str(ngl), "-c", "2048", "-np", "1"])

    cleaned_argv.extend(["--host", "127.0.0.1", "--port", str(port)])
    meta = {
        "pack_dir_mounted": str(pack_dir) if pack_dir is not None else None,
        "pack_mount_target": pack_mount_target if pack_dir is not None else None,
        "launch_arm": arm_name,
        "launch_digest": launch.get("digest") if isinstance(launch, dict) else None,
        "effective_argv": cleaned_argv,
    }
    return mounts_flags, env_flags, cleaned_argv, meta


def _missing_runtime_library(error: str, log_path: Path) -> str | None:
    try:
        with log_path.open("rb") as log:
            log.seek(max(0, log.seek(0, os.SEEK_END) - 16 * 1024))
            error += "\n" + log.read().decode("utf-8", errors="replace")
    except OSError:
        pass
    failure = re.search(r"error while loading shared libraries: ([^:/\s]+): cannot open shared object file", error)
    return failure[1] if failure else None


def run_docker_oci_engine(
    release_doc: dict,
    request_id: str,
    model_path: Path,
    prompts: list[str],
    n_predict: int,
    ngl: int,
    log_path: Path,
    *,
    pinned_requests: list[dict] | None = None,
) -> tuple[dict, dict]:
    port = free_port()
    mounts_flags, env_flags, server_argv, launch_meta = _resolve_launch_spec(release_doc, model_path, ngl, port)
    image_ref, load_status = ensure_oci_image_loaded(release_doc)
    safe_req = re.sub(r"[^A-Za-z0-9_.-]", "-", request_id)[:48]
    cname = f"labloop-{safe_req}"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)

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
    launched = time.monotonic()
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

        live = (_benchmark_pinned_server(port, pinned_requests, check_alive, launched)
                if pinned_requests is not None else benchmark_server(port, prompts, n_predict, check_alive))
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


def _evaluate_compiled_tests(package: dict, release_doc: dict | None, request_id: str, model_path: Path,
                             ngl: int, files_dir: Path, min_decode_tps) -> tuple[dict, dict, list[str], dict]:
    """Resolve and execute each admitted v2 test independently, with no v1 smoke fallback."""
    task = package["lab_task"]
    origin = package.get("origin") or {}
    pin_envelope = (task.get("extensions") or {}).get("factory.lab-package-v2") or {}
    runs = {}
    unavailable = {}
    failures = []
    meta = {"execution_mode": "docker_oci", "compiled_tests": {}}
    tasks = task.get("tests", [])
    pins = pin_envelope.get("tests") if isinstance(pin_envelope, dict) else None
    if (not origin.get("v2_request_id") or not origin.get("v2_package_id")
            or not isinstance(pins, list) or not pins or not all(isinstance(test, dict) for test in pins)
            or not all(isinstance(test.get("id"), str) and test["id"] for test in pins)
            or [test.get("id") for test in pins] != [test["id"] for test in tasks]
            or len({test.get("id") for test in pins}) != len(pins)
            or any(origin.get(field) != pin_envelope.get(field) for field in ("v2_request_id", "v2_package_id"))):
        reason = "compiled_test_manifest_invalid: the Agent package has no matching sealed v2 tests"
        return runs, {test["id"]: reason for test in tasks}, [reason], meta
    if not ((release_doc or {}).get("engine") or {}).get("manifest"):
        reason = "compiled_image_unavailable: the Agent package has no admitted OCI engine"
        return runs, {test["id"]: reason for test in tasks}, [reason], meta
    if not release_doc.get("pack"):
        reason = "compiled_model_unavailable: the Agent package has no admitted model pack"
        return runs, {test["id"]: reason for test in tasks}, [reason], meta

    with Path(__file__).open("rb") as stream:
        benchmark_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
    contract_doc = package["contract"]["document"]
    for index, (task_test, test) in enumerate(zip(tasks, pins), start=1):
        test_id = task_test["id"]
        log_path = files_dir / f"llama-server-test-{index}.log"
        test_meta = meta["compiled_tests"][test_id] = {"pins": test}
        try:
            prepared = _compiled_test_requests(contract_doc, release_doc, test, benchmark_sha256)
            if [request["id"] for request in prepared] != task_test.get("requests", []):
                raise PinnedTestUnavailable("compiled_test_manifest_invalid: task requests differ from the sealed workload")
            if task_test.get("repeats") != test["repeats"]:
                raise PinnedTestUnavailable("compiled_test_manifest_invalid: task repeats differ from the sealed test")
        except PinnedTestUnavailable as exc:
            unavailable[test_id] = str(exc)
            test_meta.update(status="not_run", reason=str(exc))
            continue
        except (KeyError, TypeError, ValueError) as exc:
            reason = f"compiled_test_manifest_invalid: {exc}"
            unavailable[test_id] = reason
            test_meta.update(status="not_run", reason=reason)
            failures.append(f"{test_id}: {reason}")
            continue
        try:
            live, execution = run_docker_oci_engine(release_doc, request_id, model_path, [], 0, ngl, log_path,
                                                    pinned_requests=prepared)
            if set(live.get("requests", {})) != {request["id"] for request in prepared}:
                raise RuntimeError("The benchmark did not return the sealed requests")
            for spec in prepared:
                observations = live["requests"][spec["id"]]
                if len(observations.get("completions", [])) != spec["repeats"]:
                    raise RuntimeError(f"The benchmark returned the wrong repeat count for {spec['id']!r}")
                if problem := _decode_threshold_failure(observations, min_decode_tps):
                    failures.append(f"{test_id}/{spec['id']}: {problem}")
            runs[test_id] = live
            test_meta.update(status="observed", execution=execution)
            for field in ("image_id", "pack_dir_mounted", "peak_memory_boundary"):
                if value := execution.get(field):
                    meta[field] = value
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            missing = _missing_runtime_library(str(exc), log_path)
            code = "missing_runtime_dependency" if missing else "compiled_test_execution_failed"
            reason = f"{code}: {missing or exc}"
            unavailable[test_id] = reason
            test_meta.update(status="failed", reason=reason, failure_stage="runtime_evaluation", failure_reason=code)
            if "failure_reason" not in meta:
                meta.update(failure_stage="runtime_evaluation", failure_kind="execution", failure_reason=code)
                if missing:
                    meta["missing_library"] = missing
            failures.append(f"{test_id}: {reason}")
    return runs, unavailable, failures, meta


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


def _metric_samples(metric: str, data: dict, *, compiled: bool) -> list:
    if compiled:
        alias = {"decode_rate": "decode_tokens_per_second", "prefill_rate": "prefill_tokens_per_second",
                 "ttft_ms": "client_ttft_ms"}.get(metric, metric)
        return data.get(alias) or []
    if metric == "decode_rate":
        return data.get(metric) or data.get("decode_tokens_per_second") or []
    if metric in ("client_ttft_ms", "p99_tail_latency_ms"):
        return data.get(metric) or data.get("ttft_ms") or []
    return data.get(metric) or []


def preflight(package_path: Path) -> int:
    from jiuwenswarm.factory.lab_source_models import SourceModelError, native_source_subject, resolve_source_model

    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("Could not read the Lab package for preflight", file=sys.stderr)
        return 2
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

    package = json.loads(pkg_path.read_text(encoding="utf-8"))
    contract_doc = package["contract"]["document"]
    lab_task = package["lab_task"]
    extensions = contract_doc.get("extensions") or {}
    compiled_delivery = bool((package.get("origin") or {}).get("v2_request_id")
                             or "factory.lab-package-v2" in (lab_task.get("extensions") or {}))

    ifb_ext = extensions.get("factory.ifbench")
    if not compiled_delivery and isinstance(ifb_ext, dict) and (ifb_ext.get("bundle") or ifb_ext.get("config")):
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
    target_profile = (os.environ.get("FACTORY_LAB_PROFILE") or (lab_task.get("constraints") or {}).get("lab_profile")
                      or (contract_doc.get("target") or {}).get("profile") or "spark-gb10")
    n_predict = 0 if compiled_delivery else int(loop_ext.get("n_predict", 32))
    ngl = int(loop_ext.get("ngl", 99))
    min_decode_tps = loop_ext.get("min_decode_tps")
    simulate_failure = not compiled_delivery and bool(loop_ext.get("simulate_failure", False))
    prompts = [] if compiled_delivery else loop_ext.get("prompts") or [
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
    compiled_runs, compiled_skips = {}, {}

    builds = {}
    payloads = json.loads(payloads_path.read_text()) if payloads_path else {}
    source = {name: row for name, row in payloads.items() if row.get("format") == "source-bundle"}
    declared_source = any((row.get("payload") or {}).get("format") == "source-bundle"
                          for row in (package.get("subjects") or {}).values())
    native_source = bool(source or declared_source) and not has_oci_engine and not compiled_delivery
    if not native_source:
        model_path = Path(loop_ext.get("model_path") or os.environ.get("FACTORY_LAB_STOCK_MODEL")
                          or "~/ifbench/models/qwen2.5-1.5b-instruct/qwen2.5-1.5b-instruct-q8_0.gguf").expanduser()
        if not (has_oci_engine and release_doc.get("pack") is not None):
            model_name = model_path.name
    smoke_ran = False
    if compiled_delivery:
        compiled_runs, compiled_skips, failure_reasons, exec_meta = _evaluate_compiled_tests(
            package, release_doc, request_id, model_path, ngl, files_dir, min_decode_tps
        )
        exec_meta["release_digest"] = (release_wrapper or {}).get("digest")
        model_name = exec_meta.get("pack_dir_mounted")
        live_data = {"compiled_tests": compiled_runs}
        not_run.extend({"test_id": test_id, "reason": reason} for test_id, reason in compiled_skips.items())
    elif native_source:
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
            live_data = run_local_llama_server(model.path, app / "llama-server", prompts, n_predict, ngl, server_log,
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
            if has_oci_engine:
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
            missing_library = _missing_runtime_library(str(exc), server_log) if has_oci_engine else None
            if missing_library:
                exec_meta.update(
                    failure_stage="runtime_evaluation",
                    failure_kind="execution",
                    failure_reason="missing_runtime_dependency",
                    missing_library=missing_library,
                )
                failure_reasons.append(f"OCI engine is missing runtime library {missing_library}: {exc}")
            else:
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
        "client_ttft_ms": "ms",
        "p99_tail_latency_ms": "ms",
        "bit_exact_parity": "ratio",
        "peak_memory": "bytes",
        "load_seconds": "s",
        "server_prompt_eval_ms": "ms",
        "total_request_duration_ms": "ms",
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
    if compiled_delivery:
        measurement_semantics["ttft_ms"] = measurement_semantics["client_ttft_ms"]
        measurement_semantics["prefill_rate"] = measurement_semantics["prefill_tokens_per_second"]
        measurement_semantics.update({
            "server_prompt_eval_ms": {"unit": "ms", "timing_source": "server_timings.prompt_ms",
                                      "boundary": "server_prompt_eval_ms"},
            "total_request_duration_ms": {"unit": "ms", "timing_source": "client_request_wall_clock",
                                          "boundary": "client_whole_request_elapsed_ms"},
            "load_seconds": {"unit": "s", "timing_source": "client_request_wall_clock",
                             "boundary": "container_launch_to_server_ready"},
        })

    workload_tool = ((contract_doc.get("workload") or {}).get("tool")) or ""
    measurement_records = []
    native_checks_skipped = native_source and not smoke_ran
    check_verdict = "not_run" if native_checks_skipped else ("fail" if failure_reasons else "pass")

    for test in lab_task.get("tests", []):
        test_id = test["id"]
        arms = test.get("arms") or ["candidate"]
        requests = test.get("requests") or [None]
        if compiled_delivery and "check" in test and test_id not in compiled_skips:
            not_run.append({"test_id": test_id, "reason": f"unsupported_check: no runner is bound to {test['check']!r}"})
        if "check" in test and not compiled_delivery:
            for arm in arms:
                checks.append({
                    "test_id": test_id,
                    "check": test["check"],
                    "arm": arm,
                    "verdict": check_verdict,
                })
        for metric in test.get("measure", []):
            test_run = compiled_runs.get(test_id) or {}
            if compiled_delivery and metric in {"peak_memory", "load_seconds"}:
                metric_cases = [(None, test_run)]
            elif compiled_delivery:
                observed = test_run.get("requests") or {}
                metric_cases = [(req_id, observed.get(req_id) or {}) for req_id in requests]
            else:
                metric_cases = [(req_id, live_data) for req_id in requests]
            m_info = metrics_cfg.get(metric) if isinstance(metrics_cfg, dict) else None
            unit = (m_info.get("unit") if isinstance(m_info, dict) else None) or default_units.get(metric, "unit")
            sem = measurement_semantics.get(metric) or {}
            if compiled_delivery and metric == "peak_memory":
                execution = exec_meta["compiled_tests"].get(test_id, {}).get("execution") or {}
                boundary = execution.get("peak_memory_boundary")
                source = {"container_cgroup_memory_peak": "container_cgroup_v2",
                          "container_cgroup_memory_current": "container_cgroup_v2",
                          "container_cgroup_docker_stats": "docker_stats"}.get(boundary)
                sem = {**sem, "timing_source": source, "boundary": boundary}
            unified_metric = sem.get("unified_term") or metric
            for arm in arms:
                for req_id, case_data in metric_cases:
                    samples = _metric_samples(metric, case_data, compiled=compiled_delivery)
                    incomplete = (compiled_delivery and bool(case_data) and req_id is not None
                                  and len(samples) != test["repeats"])
                    wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                    if not samples or incomplete:
                        m_status = "simulated" if simulate_failure else "missing"
                        nr_idx = next((i for i, nr in enumerate(not_run) if nr["test_id"] == test_id), None)
                        if nr_idx is None:
                            if native_checks_skipped and failure_reasons:
                                reason = failure_reasons[0]
                            elif simulate_failure:
                                reason = "Simulated failure requested by factory.lab-loop.simulate_failure; no real measurements collected"
                            elif incomplete:
                                reason = (f"incomplete_pinned_measurement: {metric} on {req_id!r} returned "
                                          f"{len(samples)} of {test['repeats']} sealed repeat samples")
                            else:
                                reason = f"No samples captured for {metric}"
                            not_run.append({"test_id": test_id, "reason": reason})
                            nr_idx = len(not_run) - 1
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
    if failure_reasons:
        summary_text = f"FAILED ({mode_label}): " + "; ".join(failure_reasons)
    elif compiled_delivery:
        summary_text = (f"Spark ran {len(compiled_runs)} of {len(lab_task.get('tests', []))} sealed tests on "
                        f"{socket.gethostname()}. See per-test evidence for the measured or unavailable results.")
    else:
        summary_text = (f"Live {target_profile} {mode_label} run {completion} on {socket.gethostname()}: "
                        f"decode={decode_summary}, ttft={ttft_summary}{peak_str}")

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
                      f"model={model_name if model_name is not None else 'unobserved'}, ngl={ngl}"
                      + ("" if compiled_delivery else f", n_predict={n_predict}")),
            "results": summary_text,
            "deviations": ("See not_run for unavailable pinned tests or measurements." if compiled_delivery and not_run
                           else "Simulated failure requested by contract extension." if simulate_failure else "None."),
        },
    }
    if builds:
        report["builds"] = builds
    (out_dir / "report.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
