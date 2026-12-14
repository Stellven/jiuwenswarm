#!/usr/bin/env python3
"""Run and parse a single-sequence CUDA event profile."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

PREFIX = "LLAMA_CUDA_OP_PROFILE "
PROBE_PROMPT = "Write a short numbered list explaining how GPUs process matrix operations."
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def parse(log, top_k=20, *, full=False):
    if type(top_k) is not int or not 1 <= top_k <= 20:
        raise ValueError("top_k must be in 1..20")
    records = [json.loads(line[len(PREFIX):]) for line in log.splitlines() if line.startswith(PREFIX)]
    counts = [row["graphs"] for row in records if row["batch"] == 1 and "graphs" in row]
    if len(counts) != 1 or type(counts[0]) is not int or counts[0] <= 0:
        raise ValueError("Expected one positive single-token CUDA graph count")
    decode_steps = counts[0]
    ranked = []
    for row in records:
        if row["batch"] != 1 or "op" not in row:
            continue
        if (not math.isfinite(row["gpu_us"]) or row["gpu_us"] < 0
                or row["calls"] <= 0 or len(row["shape"]) != 4 or min(row["shape"]) <= 0):
            raise ValueError("Invalid CUDA event sample")
        ranked.append({k: v for k, v in row.items() if k != "batch"} |
                      {"gpu_us_per_token": row["gpu_us"] / decode_steps})
    if not ranked:
        raise ValueError("Profiler emitted no decode operations")
    ranked.sort(key=lambda row: (-row["gpu_us_per_token"], row["op"], row["shape"]))
    return {
        "decode_steps": decode_steps,
        **({"operations": ranked} if full else {}),
        "top_ops": ranked[:top_k],
        "fusion_candidates": [
            {"op": row["op"], "shape": row["shape"], "existing_fusion": "+" in row["op"]}
            for row in ranked[:top_k]
            if any(op in row["op"] for op in ("RMS_NORM", "MUL_MAT_ID", "SSM_CONV"))
        ],
    }


def _fetch(url, data=None, timeout=1):
    request = urllib.request.Request(url, data=None if data is None else json.dumps(data).encode(),
                                     headers={"Content-Type": "application/json"})
    with HTTP.open(request, timeout=timeout) as reply:
        return json.load(reply)


def probe(binary, model, *, gpu, top_k=20, host="127.0.0.2", cuda_lib=None):
    binary = Path(binary).resolve(strict=True)
    model = Path(model).resolve(strict=True)
    if host not in {"127.0.0.2", "127.0.0.3"}:
        raise ValueError("Use one of the dedicated loopback benchmark addresses")
    port = 5175
    endpoint = f"http://{host}:{port}"
    run_env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    run_env.update(CUDA_VISIBLE_DEVICES=gpu, LLAMA_CUDA_OP_PROFILE="1")
    run_env["LD_LIBRARY_PATH"] = os.pathsep.join(
        part for part in (str(binary.parent), cuda_lib, run_env.get("LD_LIBRARY_PATH")) if part)
    command = [str(binary), "-m", str(model), "-ngl", "99", "-c", "1024", "-ctk", "f16",
               "-ctv", "f16", "-fa", "off", "--no-warmup"]
    server = binary.name.startswith("llama-server")
    if server:
        command += ["--host", host, "--port", str(port), "-np", "1"]
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    elif binary.name.startswith("llama-cli"):
        command += ["-p", PROBE_PROMPT, "-n", "10", "--temp", "0", "--seed", "42",
                    "--ignore-eos", "--single-turn", "--no-conversation"]
    else:
        raise ValueError("Expected a llama-server or llama-cli binary")
    with tempfile.TemporaryFile() as trace:
        with subprocess.Popen(command, env=run_env, stdout=trace, stderr=subprocess.STDOUT) as process:
            try:
                if server:
                    deadline = time.monotonic() + 45
                    while process.poll() is None and time.monotonic() < deadline:
                        try:
                            if _fetch(endpoint + "/health").get("status") == "ok":
                                break
                        except OSError:
                            time.sleep(0.1)
                    else:
                        raise RuntimeError("Profiler server did not become healthy")
                    response = _fetch(endpoint + "/completion", {
                        "prompt": PROBE_PROMPT, "n_predict": 10, "temperature": 0, "seed": 42,
                        "cache_prompt": False, "ignore_eos": True,
                    }, timeout=90)
                    if response.get("timings", {}).get("predicted_n") != 10:
                        raise RuntimeError("Probe failed to generate ten tokens")
                    process.terminate()
                process.wait(timeout=90)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
            trace.seek(0)
            log = trace.read().decode(errors="replace")
    try:
        profile = parse(log, top_k)
    except ValueError as exc:
        raise ValueError(f"{exc}\n{log[-3000:]}") from exc
    if profile["decode_steps"] != 9:
        raise ValueError(f"Expected 9 incremental decodes after the prefill token, got {profile['decode_steps']}")
    with binary.open("rb") as executable:
        digest = hashlib.file_digest(executable, "sha256").hexdigest()
    return {**profile, "generated_tokens": 10, "gpu": gpu, "command": command,
            "workload_sha256": hashlib.sha256(PROBE_PROMPT.encode()).hexdigest(),
            "binary_sha256": digest}, log


def dispatch(capability, values):
    if capability == "parse_profile":
        return {"profile": parse(values["log"], values.get("top_k", 20))}
    raise ValueError(f"Unknown capability {capability}")


def main():
    if len(sys.argv) == 1:
        try:
            request = json.load(sys.stdin)
            outputs = dispatch(request["capability"], request["inputs"])
            result = {"outcome": "ok", "outputs": outputs}
            if len(json.dumps(result).encode()) > 8192:
                raise ValueError("Select a smaller top_k for the model-facing profile")
        except (AttributeError, KeyError, OSError, OverflowError, RuntimeError, TypeError, ValueError) as exc:
            result = {"outcome": "error", "error": {"code": "profile_failed", "message": str(exc)[:600]}}
        print(json.dumps(result))
        return
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary")
    parser.add_argument("model")
    parser.add_argument("--gpu", default="0", help="NVIDIA index or UUID")
    parser.add_argument("--cuda-lib")
    parser.add_argument("--raw", type=Path)
    parser.add_argument("--full", action="store_true", help="Include all operation rows for op-delta verification")
    args = parser.parse_args()
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    try:
        gpu = subprocess.check_output(
            ["nvidia-smi", f"--id={args.gpu}", "--query-gpu=uuid", "--format=csv,noheader"],
            text=True, timeout=8,
        ).strip()
        with gpu_locks([gpu]):
            profile, log = probe(args.binary, args.model, gpu=gpu, cuda_lib=args.cuda_lib)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"CUDA profiling failed: {exc}\n")
    if args.raw:
        args.raw.write_text(log)
    if args.full:
        profile.update(parse(log, full=True))
    print(json.dumps(profile, indent=2))


if __name__ == "__main__":
    main()
