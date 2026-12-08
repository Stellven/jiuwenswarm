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
import http.client
import json
import os
from pathlib import Path
import re
import shutil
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


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def resolve_physical_device_id(target_profile: str) -> str:
    """Return one stable physical-device ID shared between attachments and SQLite index."""
    override = (os.environ.get("FACTORY_LAB_PHYSICAL_DEVICE_ID") or "").strip()
    if override:
        if "/" in override or not target_profile:
            return override
        return f"{override}/{target_profile}"
    host = socket.gethostname()
    return f"{host}/{target_profile}" if target_profile else host


def _resolve_stream_flag(contract_doc: dict, loop_ext: dict) -> bool:
    """Honor stream: true from factory.lab-loop extension, workload request params, or measurement protocol."""
    if "stream" in loop_ext:
        return bool(loop_ext["stream"])
    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    for req in workload.get("requests") or []:
        if isinstance(req, dict):
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            if "stream" in params:
                return bool(params["stream"])
            if "stream" in req:
                return bool(req["stream"])
    w_params = workload.get("params") if isinstance(workload.get("params"), dict) else {}
    if "stream" in w_params:
        return bool(w_params["stream"])
    protocol = ((contract_doc.get("measurement") or {}).get("protocol")) or {}
    if isinstance(protocol, dict) and "stream" in protocol:
        return bool(protocol["stream"])
    return False


def _resolve_n_predict(contract_doc: dict, loop_ext: dict) -> int:
    if loop_ext.get("n_predict") is not None:
        return int(loop_ext["n_predict"])
    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    for req in workload.get("requests") or []:
        if isinstance(req, dict):
            params = req.get("params") if isinstance(req.get("params"), dict) else {}
            for key in ("n_predict", "max_new_tokens"):
                if params.get(key) is not None:
                    return int(params[key])
                if req.get(key) is not None:
                    return int(req[key])
    return 32


def _resolve_prompts(contract_doc: dict, loop_ext: dict) -> list[str]:
    if isinstance(loop_ext.get("prompts"), list) and loop_ext["prompts"]:
        return [str(p) for p in loop_ext["prompts"]]
    if isinstance(loop_ext.get("prompt"), str) and loop_ext["prompt"].strip():
        return [loop_ext["prompt"]]
    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    found: list[str] = []
    for req in workload.get("requests") or []:
        if not isinstance(req, dict):
            continue
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if isinstance(params.get("prompts"), list) and params["prompts"]:
            found.extend(str(p) for p in params["prompts"])
        elif isinstance(params.get("prompt"), str) and params["prompt"].strip():
            found.append(params["prompt"])
        elif isinstance(req.get("prompt"), str) and req["prompt"].strip():
            found.append(req["prompt"])
    if found:
        return found
    return [
        "Explain in two concise sentences what KV cache does in LLM inference.",
        "What is 17 * 23? Answer with the number and a short verification.",
        "List three primary bottlenecks during autoregressive token decoding on GPU.",
    ]


def _normalize_diagnostic_specs(loop_ext: dict) -> list[dict]:
    raw = loop_ext.get("diagnostic_tests")
    if not isinstance(raw, list):
        return []
    specs: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if isinstance(item, str) and item.strip():
            diag_id = item.strip()
            params = {}
        elif isinstance(item, dict) and str(item.get("id") or "").strip():
            diag_id = str(item["id"]).strip()
            params = dict(item.get("params") or {}) if isinstance(item.get("params"), dict) else {}
        else:
            continue
        if diag_id not in seen:
            seen.add(diag_id)
            specs.append({"id": diag_id, "params": params})
    return specs


def _make_synthetic_prompt(target_words: int) -> str:
    unit = (
        "In autoregressive transformer inference, prefill evaluates the prompt tokens in parallel "
        "to populate key-value cache pages while decode streams one token per step across memory bandwidth. "
    )
    words = unit.split()
    reps = max(1, (target_words + len(words) - 1) // len(words))
    body = " ".join((words * reps)[:target_words])
    return f"Summarize the key performance bottleneck described below in one concise sentence.\n\n{body}\n\nSummary:"


def _run_completion_request(
    port: int,
    prompt: str,
    n_predict: int,
    *,
    stream: bool = False,
    timeout: float = 120.0,
) -> dict:
    """Execute one /completion call, honoring stream: true with distinct monotonic timestamps."""
    payload = {
        "prompt": prompt,
        "n_predict": int(n_predict),
        "temperature": 0.0,
        "seed": 42,
        "cache_prompt": False,
        "stream": bool(stream),
    }
    raw_body = json.dumps(payload).encode("utf-8")
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t_first_token: float | None = None
    first_nonempty_idx: int | None = None
    chunk_count = 0
    content_parts: list[str] = []
    timings: dict = {}
    tokens_predicted = None
    used_sse = False

    try:
        t_start = time.monotonic()
        conn.request(
            "POST",
            "/completion",
            body=raw_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json" if stream else "application/json",
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            err_body = resp.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"POST /completion returned HTTP {resp.status}: {err_body}")

        ctype = (resp.getheader("Content-Type") or "").lower()
        if stream and "text/event-stream" in ctype:
            used_sse = True
            while True:
                raw_line = resp.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                else:
                    continue
                if not data_str or data_str == "[DONE]":
                    continue
                try:
                    chunk = json.loads(data_str)
                except ValueError:
                    continue
                if not isinstance(chunk, dict):
                    continue
                piece = chunk.get("content")
                if piece is None and isinstance(chunk.get("choices"), list) and chunk["choices"]:
                    c0 = chunk["choices"][0]
                    if isinstance(c0, dict):
                        delta = c0.get("delta") if isinstance(c0.get("delta"), dict) else {}
                        piece = delta.get("content") if delta.get("content") is not None else c0.get("text")
                if isinstance(piece, str):
                    if t_first_token is None and len(piece) > 0:
                        t_first_token = time.monotonic()
                        first_nonempty_idx = chunk_count
                    content_parts.append(piece)
                if isinstance(chunk.get("timings"), dict):
                    timings = chunk["timings"]
                if chunk.get("tokens_predicted") is not None:
                    tokens_predicted = chunk.get("tokens_predicted")
                chunk_count += 1
            t_end = time.monotonic()
            content = "".join(content_parts)
        else:
            body_bytes = resp.read()
            t_end = time.monotonic()
            res = json.loads(body_bytes.decode("utf-8"))
            content = res.get("content") or ""
            timings = res.get("timings") if isinstance(res.get("timings"), dict) else {}
            tokens_predicted = res.get("tokens_predicted")
    finally:
        conn.close()

    total_duration_ms = (t_end - t_start) * 1000.0
    client_ttft_ms = ((t_first_token - t_start) * 1000.0) if (used_sse and t_first_token is not None) else None
    p_ms = timings.get("prompt_ms")
    server_prompt_ms = float(p_ms) if isinstance(p_ms, (int, float)) and p_ms >= 0 else None
    p_tps = timings.get("prompt_per_second")
    d_tps = timings.get("predicted_per_second")

    return {
        "stream_requested": bool(stream),
        "stream_sse_received": used_sse,
        "stream_chunks": chunk_count,
        "first_nonempty_chunk_index": first_nonempty_idx,
        "content": content,
        "tokens_predicted": tokens_predicted,
        "timings": timings,
        "decode_tps": float(d_tps) if isinstance(d_tps, (int, float)) and d_tps > 0 else None,
        "prefill_tps": float(p_tps) if isinstance(p_tps, (int, float)) and p_tps > 0 else None,
        "client_ttft_ms": client_ttft_ms,
        "total_request_duration_ms": total_duration_ms,
        "server_prompt_eval_ms": server_prompt_ms,
    }


def _summarize_samples(samples: list[float]) -> dict:
    if not samples:
        return {"count": 0, "median": None, "mean": None, "stdev": None, "min": None, "max": None, "cv_pct": None}
    mean_v = statistics.mean(samples)
    stdev_v = statistics.stdev(samples) if len(samples) > 1 else 0.0
    cv_pct = (stdev_v / mean_v * 100.0) if mean_v > 0 else 0.0
    return {
        "count": len(samples),
        "median": round(float(statistics.median(samples)), 4),
        "mean": round(float(mean_v), 4),
        "stdev": round(float(stdev_v), 4),
        "min": round(float(min(samples)), 4),
        "max": round(float(max(samples)), 4),
        "cv_pct": round(float(cv_pct), 4),
        "samples": [round(float(x), 4) for x in samples],
    }


def _run_server_diagnostics(
    port: int,
    prompts: list[str],
    n_predict: int,
    *,
    stream: bool,
    diagnostic_tests: list[dict],
    context: int,
) -> dict[str, dict]:
    """Execute optional server-backed diagnostic tests on the live running server."""
    out: dict[str, dict] = {}
    for spec in diagnostic_tests:
        diag_id = spec["id"]
        params = spec.get("params") or {}
        if diag_id == "repeat_variance":
            repeats = max(2, min(int(params.get("repeats", 5)), 20))
            diag_n_predict = max(1, min(int(params.get("n_predict", n_predict)), 512))
            prompt = str(params.get("prompt") or prompts[0])
            runs = []
            decodes, client_ttfts, server_prompts, totals = [], [], [], []
            for idx in range(repeats):
                sample = _run_completion_request(port, prompt, diag_n_predict, stream=stream, timeout=120.0)
                if sample["decode_tps"] is not None:
                    decodes.append(sample["decode_tps"])
                if sample["client_ttft_ms"] is not None:
                    client_ttfts.append(sample["client_ttft_ms"])
                if sample["server_prompt_eval_ms"] is not None:
                    server_prompts.append(sample["server_prompt_eval_ms"])
                totals.append(sample["total_request_duration_ms"])
                runs.append({
                    "repeat": idx,
                    "decode_tps": sample["decode_tps"],
                    "client_ttft_ms": round(sample["client_ttft_ms"], 4) if sample["client_ttft_ms"] is not None else None,
                    "server_prompt_eval_ms": round(sample["server_prompt_eval_ms"], 4) if sample["server_prompt_eval_ms"] is not None else None,
                    "total_request_duration_ms": round(sample["total_request_duration_ms"], 4),
                })
            dec_stats = _summarize_samples(decodes)
            c_ttft_stats = _summarize_samples(client_ttfts)
            s_prompt_stats = _summarize_samples(server_prompts)
            tot_stats = _summarize_samples(totals)
            metrics = {}
            if dec_stats["cv_pct"] is not None:
                metrics["decode_rate_cv_pct"] = {
                    "unified_metric": "decode_rate_cv_pct",
                    "value": dec_stats["cv_pct"],
                    "unit": "%",
                    "timing_source": "server_timings.predicted_per_second",
                    "boundary": "repeat_variance_cv_pct",
                    "aggregation": "cv_pct",
                    "sample_count": dec_stats["count"],
                    "samples": dec_stats["samples"],
                }
            if c_ttft_stats["cv_pct"] is not None:
                metrics["client_ttft_cv_pct"] = {
                    "unified_metric": "client_ttft_cv_pct",
                    "value": c_ttft_stats["cv_pct"],
                    "unit": "%",
                    "timing_source": "client_stream_first_token",
                    "boundary": "repeat_variance_cv_pct",
                    "aggregation": "cv_pct",
                    "sample_count": c_ttft_stats["count"],
                    "samples": c_ttft_stats["samples"],
                }
            elif s_prompt_stats["cv_pct"] is not None:
                metrics["ttft_cv_pct"] = {
                    "unified_metric": "ttft_cv_pct",
                    "value": s_prompt_stats["cv_pct"],
                    "unit": "%",
                    "timing_source": "server_timings.prompt_ms",
                    "boundary": "repeat_variance_cv_pct",
                    "aggregation": "cv_pct",
                    "sample_count": s_prompt_stats["count"],
                    "samples": s_prompt_stats["samples"],
                }
            if tot_stats["cv_pct"] is not None:
                metrics["total_request_duration_cv_pct"] = {
                    "unified_metric": "total_request_duration_cv_pct",
                    "value": tot_stats["cv_pct"],
                    "unit": "%",
                    "timing_source": "client_request_wall_clock",
                    "boundary": "repeat_variance_cv_pct",
                    "aggregation": "cv_pct",
                    "sample_count": tot_stats["count"],
                    "samples": tot_stats["samples"],
                }
            out[diag_id] = {
                "id": diag_id,
                "status": "completed",
                "params": {"repeats": repeats, "n_predict": diag_n_predict, "stream": bool(stream)},
                "stats": {
                    "decode_tokens_per_second": dec_stats,
                    "client_ttft_ms": c_ttft_stats,
                    "server_prompt_eval_ms": s_prompt_stats,
                    "total_request_duration_ms": tot_stats,
                },
                "runs": runs,
                "metrics": metrics,
            }
        elif diag_id == "long_context_probe":
            max_safe_words = max(64, int(context * 0.6))
            target_words = max(64, min(int(params.get("target_prompt_words", 512)), max_safe_words, 8192))
            diag_n_predict = max(1, min(int(params.get("n_predict", n_predict)), 256))
            prompt = _make_synthetic_prompt(target_words)
            sample = _run_completion_request(port, prompt, diag_n_predict, stream=stream, timeout=180.0)
            metrics = {}
            if sample["prefill_tps"] is not None:
                metrics["long_context_prefill_tokens_per_second"] = {
                    "unified_metric": "prefill_rate",
                    "value": round(sample["prefill_tps"], 4),
                    "unit": "tokens/s",
                    "timing_source": "server_timings.prompt_per_second",
                    "boundary": "server_prompt_eval",
                    "aggregation": "single",
                    "sample_count": 1,
                    "samples": [round(sample["prefill_tps"], 4)],
                }
            if sample["decode_tps"] is not None:
                metrics["long_context_decode_tokens_per_second"] = {
                    "unified_metric": "decode_rate",
                    "value": round(sample["decode_tps"], 4),
                    "unit": "tokens/s",
                    "timing_source": "server_timings.predicted_per_second",
                    "boundary": "server_decode_after_first_token",
                    "aggregation": "single",
                    "sample_count": 1,
                    "samples": [round(sample["decode_tps"], 4)],
                }
            if sample["client_ttft_ms"] is not None:
                metrics["long_context_client_ttft_ms"] = {
                    "unified_metric": "ttft",
                    "value": round(sample["client_ttft_ms"], 4),
                    "unit": "ms",
                    "timing_source": "client_stream_first_token",
                    "boundary": "client_request_to_first_token",
                    "aggregation": "single",
                    "sample_count": 1,
                    "samples": [round(sample["client_ttft_ms"], 4)],
                }
            if sample["server_prompt_eval_ms"] is not None:
                metrics["long_context_server_prompt_eval_ms"] = {
                    "unified_metric": "server_prompt_eval_time",
                    "value": round(sample["server_prompt_eval_ms"], 4),
                    "unit": "ms",
                    "timing_source": "server_timings.prompt_ms",
                    "boundary": "server_prompt_eval_ms",
                    "aggregation": "single",
                    "sample_count": 1,
                    "samples": [round(sample["server_prompt_eval_ms"], 4)],
                }
            metrics["long_context_total_request_duration_ms"] = {
                "unified_metric": "whole_request_latency",
                "value": round(sample["total_request_duration_ms"], 4),
                "unit": "ms",
                "timing_source": "client_request_wall_clock",
                "boundary": "client_request_start_to_response_complete",
                "aggregation": "single",
                "sample_count": 1,
                "samples": [round(sample["total_request_duration_ms"], 4)],
            }
            out[diag_id] = {
                "id": diag_id,
                "status": "completed",
                "params": {"target_prompt_words": target_words, "n_predict": diag_n_predict, "stream": bool(stream)},
                "result": {
                    "prompt_words": len(prompt.split()),
                    "prefill_tps": sample["prefill_tps"],
                    "decode_tps": sample["decode_tps"],
                    "client_ttft_ms": round(sample["client_ttft_ms"], 4) if sample["client_ttft_ms"] is not None else None,
                    "server_prompt_eval_ms": round(sample["server_prompt_eval_ms"], 4) if sample["server_prompt_eval_ms"] is not None else None,
                    "total_request_duration_ms": round(sample["total_request_duration_ms"], 4),
                },
                "metrics": metrics,
            }
        elif diag_id == "prefill_sweep":
            raw_lengths = params.get("prompt_word_lengths") or [64, 256, 512]
            max_safe_words = max(64, int(context * 0.6))
            lengths = []
            for item in raw_lengths[:8]:
                val = max(16, min(int(item), max_safe_words, 4096))
                if val not in lengths:
                    lengths.append(val)
            if not lengths:
                lengths = [64, 256]
            diag_n_predict = max(1, min(int(params.get("n_predict", 8)), 64))
            points = []
            prefills, ttfts = [], []
            for words in lengths:
                prompt = _make_synthetic_prompt(words)
                sample = _run_completion_request(port, prompt, diag_n_predict, stream=stream, timeout=180.0)
                if sample["prefill_tps"] is not None:
                    prefills.append(sample["prefill_tps"])
                t_val = sample["client_ttft_ms"] if (stream and sample["client_ttft_ms"] is not None) else sample["server_prompt_eval_ms"]
                if t_val is not None:
                    ttfts.append(t_val)
                points.append({
                    "prompt_words": words,
                    "prefill_tps": sample["prefill_tps"],
                    "client_ttft_ms": round(sample["client_ttft_ms"], 4) if sample["client_ttft_ms"] is not None else None,
                    "server_prompt_eval_ms": round(sample["server_prompt_eval_ms"], 4) if sample["server_prompt_eval_ms"] is not None else None,
                    "total_request_duration_ms": round(sample["total_request_duration_ms"], 4),
                })
            metrics = {}
            if prefills:
                metrics["prefill_sweep_min_tps"] = {
                    "unified_metric": "prefill_rate",
                    "value": round(min(prefills), 4),
                    "unit": "tokens/s",
                    "timing_source": "server_timings.prompt_per_second",
                    "boundary": "server_prompt_eval",
                    "aggregation": "min",
                    "sample_count": len(prefills),
                    "samples": [round(x, 4) for x in prefills],
                }
                metrics["prefill_sweep_max_tps"] = {
                    "unified_metric": "prefill_rate",
                    "value": round(max(prefills), 4),
                    "unit": "tokens/s",
                    "timing_source": "server_timings.prompt_per_second",
                    "boundary": "server_prompt_eval",
                    "aggregation": "max",
                    "sample_count": len(prefills),
                    "samples": [round(x, 4) for x in prefills],
                }
            if ttfts:
                metrics["prefill_sweep_max_ttft_ms"] = {
                    "unified_metric": "ttft" if stream else "server_prompt_eval_time",
                    "value": round(max(ttfts), 4),
                    "unit": "ms",
                    "timing_source": "client_stream_first_token" if stream else "server_timings.prompt_ms",
                    "boundary": "client_request_to_first_token" if stream else "server_prompt_eval_ms",
                    "aggregation": "max",
                    "sample_count": len(ttfts),
                    "samples": [round(x, 4) for x in ttfts],
                }
            out[diag_id] = {
                "id": diag_id,
                "status": "completed",
                "params": {"prompt_word_lengths": lengths, "n_predict": diag_n_predict, "stream": bool(stream)},
                "points": points,
                "metrics": metrics,
            }
    return out


def _run_nsys_profile_diagnostic(
    *,
    llama_bin: Path | None,
    model_path: Path | None,
    prompt: str,
    n_predict: int,
    ngl: int,
    context: int,
    extra: tuple[str, ...],
    env: dict | None,
    files_dir: Path,
    stream: bool,
) -> dict:
    """Optional Nsight Systems diagnostic run executed separately after the unprofiled speed run."""
    nsys_bin = shutil.which("nsys")
    if not nsys_bin:
        return {
            "id": "nsys_profile",
            "status": "unavailable",
            "reason": "nsys binary not found on target",
            "metrics": {},
        }
    if not llama_bin or not llama_bin.is_file() or not model_path or not model_path.is_file():
        return {
            "id": "nsys_profile",
            "status": "unavailable",
            "reason": "nsys_profile currently requires a local/native llama-server binary and model path on target",
            "metrics": {},
        }
    port = free_port()
    report_base = files_dir / "nsys-profile"
    nsys_log = files_dir / "nsys-profile.log"
    prefix = [sys.executable, str(llama_bin)] if llama_bin.suffix == ".py" else [str(llama_bin)]
    cmd = [
        nsys_bin,
        "profile",
        "--stats=true",
        "--force-overwrite=true",
        "-o",
        str(report_base),
        *prefix,
        "-m",
        str(model_path),
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "-ngl",
        str(ngl),
        "-c",
        str(context),
        "-np",
        "1",
        *extra,
    ]
    log_fp = nsys_log.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log_fp, stderr=subprocess.STDOUT, env=env)
    try:
        deadline = time.monotonic() + 180.0
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise RuntimeError(f"nsys-profiled llama-server exited early with code {proc.returncode}")
            try:
                status, body = http_json(f"http://127.0.0.1:{port}/health", timeout=2.0)
                if status == 200 and body.get("status") == "ok":
                    ready = True
                    break
            except Exception:
                time.sleep(0.5)
        if not ready:
            raise RuntimeError("nsys-profiled llama-server did not become healthy within 180s")
        sample = _run_completion_request(port, prompt, min(n_predict, 32), stream=stream, timeout=120.0)
    except Exception as exc:
        return {
            "id": "nsys_profile",
            "status": "failed",
            "reason": str(exc),
            "log_file": nsys_log.name,
            "metrics": {},
        }
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        log_fp.close()

    return {
        "id": "nsys_profile",
        "status": "completed",
        "log_file": nsys_log.name,
        "report_files": [p.name for p in sorted(files_dir.glob("nsys-profile*")) if p.is_file()],
        "probe": {
            "total_request_duration_ms": round(sample["total_request_duration_ms"], 4),
            "client_ttft_ms": round(sample["client_ttft_ms"], 4) if sample["client_ttft_ms"] is not None else None,
            "server_prompt_eval_ms": round(sample["server_prompt_eval_ms"], 4) if sample["server_prompt_eval_ms"] is not None else None,
        },
        "metrics": {
            "nsys_profile_duration_ms": {
                "unified_metric": "whole_request_latency",
                "value": round(sample["total_request_duration_ms"], 4),
                "unit": "ms",
                "timing_source": "client_request_wall_clock",
                "boundary": "nsys_profiled_request_duration_ms",
                "aggregation": "single",
                "sample_count": 1,
                "samples": [round(sample["total_request_duration_ms"], 4)],
            }
        },
    }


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


def benchmark_server(
    port: int,
    prompts: list[str],
    n_predict: int,
    check_alive,
    *,
    stream: bool = False,
    diagnostic_tests: list[dict] | None = None,
    context: int = 2048,
) -> dict:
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

    decode_tps: list[float] = []
    prefill_tps: list[float] = []
    ttft_ms: list[float] = []
    ttft_sources: list[str] = []
    client_ttft_ms: list[float] = []
    total_request_duration_ms: list[float] = []
    server_prompt_eval_ms: list[float] = []
    completions = []
    for idx, prompt in enumerate(prompts):
        sample = _run_completion_request(port, prompt, n_predict, stream=stream, timeout=120.0)
        if sample["decode_tps"] is not None:
            decode_tps.append(sample["decode_tps"])
        if sample["prefill_tps"] is not None:
            prefill_tps.append(sample["prefill_tps"])
        total_request_duration_ms.append(sample["total_request_duration_ms"])
        if sample["server_prompt_eval_ms"] is not None:
            server_prompt_eval_ms.append(sample["server_prompt_eval_ms"])
        if sample["client_ttft_ms"] is not None:
            client_ttft_ms.append(sample["client_ttft_ms"])

        if stream:
            # Honor stream: true — never conflate server prompt_ms into ttft_ms on a streaming run.
            if sample["client_ttft_ms"] is not None:
                ttft_ms.append(sample["client_ttft_ms"])
                ttft_sources.append("client_stream_first_token")
        else:
            if sample["server_prompt_eval_ms"] is not None:
                ttft_ms.append(sample["server_prompt_eval_ms"])
                ttft_sources.append("server_timings.prompt_ms")
            else:
                ttft_ms.append(sample["total_request_duration_ms"])
                ttft_sources.append("client_whole_request_fallback")

        completions.append({
            "index": idx,
            "prompt": prompt[:80],
            "content": (sample["content"] or "")[:200],
            "tokens_predicted": sample["tokens_predicted"],
            "stream_requested": sample["stream_requested"],
            "stream_sse_received": sample["stream_sse_received"],
            "stream_chunks": sample["stream_chunks"],
            "first_nonempty_chunk_index": sample["first_nonempty_chunk_index"],
            "client_ttft_ms": round(sample["client_ttft_ms"], 4) if sample["client_ttft_ms"] is not None else None,
            "total_request_duration_ms": round(sample["total_request_duration_ms"], 4),
            "server_prompt_eval_ms": round(sample["server_prompt_eval_ms"], 4) if sample["server_prompt_eval_ms"] is not None else None,
            "timings": sample["timings"],
        })

    diagnostics = (
        _run_server_diagnostics(
            port,
            prompts,
            n_predict,
            stream=stream,
            diagnostic_tests=diagnostic_tests,
            context=context,
        )
        if diagnostic_tests
        else {}
    )

    return {
        "decode_tokens_per_second": decode_tps,
        "prefill_tokens_per_second": prefill_tps,
        "ttft_ms": ttft_ms,
        "ttft_sources": ttft_sources,
        "client_ttft_ms": client_ttft_ms,
        "total_request_duration_ms": total_request_duration_ms,
        "server_prompt_eval_ms": server_prompt_eval_ms,
        "stream": bool(stream),
        "completions": completions,
        "diagnostics": diagnostics,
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


def run_docker_oci_engine(
    release_doc: dict,
    request_id: str,
    model_path: Path,
    prompts: list[str],
    n_predict: int,
    ngl: int,
    log_path: Path,
    *,
    stream: bool = False,
    diagnostic_tests: list[dict] | None = None,
    context: int = 2048,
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

        live = benchmark_server(
            port,
            prompts,
            n_predict,
            check_alive,
            stream=stream,
            diagnostic_tests=diagnostic_tests,
            context=context,
        )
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


def run_local_llama_server(
    model_path: Path,
    llama_bin: Path,
    prompts: list[str],
    n_predict: int,
    ngl: int,
    log_path: Path,
    *,
    context: int = 2048,
    extra=(),
    env=None,
    stream: bool = False,
    diagnostic_tests: list[dict] | None = None,
) -> dict:
    port = free_port()
    prefix = [sys.executable, str(llama_bin)] if llama_bin.suffix == ".py" else [str(llama_bin)]
    cmd = [
        *prefix,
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
        live = benchmark_server(
            port,
            prompts,
            n_predict,
            check_alive,
            stream=stream,
            diagnostic_tests=diagnostic_tests,
            context=context,
        )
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
    target_profile = (os.environ.get("FACTORY_LAB_PROFILE") or (lab_task.get("constraints") or {}).get("lab_profile")
                      or (contract_doc.get("target") or {}).get("profile") or "spark-gb10")
    n_predict = _resolve_n_predict(contract_doc, loop_ext)
    ngl = int(loop_ext.get("ngl", 99))
    context = int(loop_ext.get("context", 2048)) if not isinstance(loop_ext.get("context"), bool) and isinstance(loop_ext.get("context", 2048), (int, str)) and str(loop_ext.get("context", 2048)).lstrip("-").isdigit() else 2048
    stream = _resolve_stream_flag(contract_doc, loop_ext)
    min_decode_tps = loop_ext.get("min_decode_tps")
    simulate_failure = bool(loop_ext.get("simulate_failure", False))
    prompts = _resolve_prompts(contract_doc, loop_ext)
    diagnostic_tests = _normalize_diagnostic_specs(loop_ext)
    server_diagnostics = [d for d in diagnostic_tests if d["id"] != "nsys_profile"]
    want_nsys = any(d["id"] == "nsys_profile" for d in diagnostic_tests)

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
    exec_meta = {"execution_mode": "local_llama_server", "stream": stream}
    active_llama_bin: Path | None = None
    active_model_path: Path | None = None
    active_extra: tuple[str, ...] = ()
    active_env: dict | None = None

    builds = {}
    payloads = json.loads(payloads_path.read_text()) if payloads_path else {}
    source = {name: row for name, row in payloads.items() if row.get("format") == "source-bundle"}
    declared_source = any((row.get("payload") or {}).get("format") == "source-bundle"
                          for row in (package.get("subjects") or {}).values())
    native_source = bool(source or declared_source) and not has_oci_engine
    model_path: Path | None = None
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
        exec_meta = {"execution_mode": "spark_native_source_build", "stream": stream}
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
            active_llama_bin = app / "llama-server"
            active_model_path = model.path
            active_extra = model.launch_args
            active_env = env
            live_data = run_local_llama_server(
                model.path,
                active_llama_bin,
                prompts,
                n_predict,
                ngl,
                server_log,
                context=context,
                extra=model.launch_args,
                env=env,
                stream=stream,
                diagnostic_tests=server_diagnostics,
            )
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
        exec_meta = {"execution_mode": "simulated_failure", "stream": stream}
    else:
        try:
            if has_oci_engine:
                exec_meta["execution_mode"] = "docker_oci"
                live_data, exec_meta = run_docker_oci_engine(
                    release_doc,
                    request_id,
                    model_path,
                    prompts,
                    n_predict,
                    ngl,
                    server_log,
                    stream=stream,
                    diagnostic_tests=server_diagnostics,
                    context=context,
                )
                exec_meta["release_digest"] = release_wrapper.get("digest")
                exec_meta["stream"] = stream
                model_name = exec_meta.get("pack_dir_mounted") or model_name
            else:
                active_llama_bin = llama_bin
                active_model_path = model_path
                live_data = run_local_llama_server(
                    model_path,
                    llama_bin,
                    prompts,
                    n_predict,
                    ngl,
                    server_log,
                    context=context,
                    stream=stream,
                    diagnostic_tests=server_diagnostics,
                )
            if not any((c.get("content") or "").strip() for c in live_data["completions"]):
                failure_reasons.append("Empty completion output from llama-server")
            if problem := _decode_threshold_failure(live_data, min_decode_tps):
                failure_reasons.append(problem)
        except Exception as exc:
            failure_reasons.append(f"Engine execution failed: {exc}")

    diagnostics_results: dict[str, dict] = dict(live_data.get("diagnostics") or {})
    if want_nsys and not simulate_failure and not failure_reasons:
        diagnostics_results["nsys_profile"] = _run_nsys_profile_diagnostic(
            llama_bin=active_llama_bin,
            model_path=active_model_path,
            prompt=prompts[0],
            n_predict=n_predict,
            ngl=ngl,
            context=context,
            extra=active_extra,
            env=active_env,
            files_dir=files_dir,
            stream=stream,
        )
    if diagnostics_results:
        live_data["diagnostics"] = diagnostics_results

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
        "total_request_duration_ms": "ms",
        "server_prompt_eval_ms": "ms",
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
    if ttft_sources and all(s == "client_stream_first_token" for s in ttft_sources):
        ttft_unified = "ttft"
        ttft_source = "client_stream_first_token"
        ttft_boundary = "client_request_to_first_token"
    elif ttft_sources and all(s == "server_timings.prompt_ms" for s in ttft_sources):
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
        ttft_source = "client_stream_first_token" if stream else None
        ttft_boundary = "client_request_to_first_token" if stream else "server_prompt_eval_ms"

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
        "total_request_duration_ms": {
            "unified_term": "whole_request_latency",
            "unit": "ms",
            "timing_source": "client_request_wall_clock",
            "boundary": "client_request_start_to_response_complete",
            "memory_pool": None,
        },
        "server_prompt_eval_ms": {
            "unified_term": "server_prompt_eval_time",
            "unit": "ms",
            "timing_source": "server_timings.prompt_ms",
            "boundary": "server_prompt_eval_ms",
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
    emitted_timing_sources: set[tuple[str, str, str | None, str | None]] = set()
    primary_arm = "candidate"
    native_checks_skipped = native_source and not smoke_ran
    check_verdict = "not_run" if native_checks_skipped else ("fail" if failure_reasons else "pass")

    for test in lab_task.get("tests", []):
        test_id = test["id"]
        arms = test.get("arms") or ["candidate"]
        if arms:
            primary_arm = arms[0]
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
            samples = live_data.get(metric) or (live_data.get("decode_tokens_per_second") if metric == "decode_rate" else [])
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
            aggregation = "max" if metric == "peak_memory" else ("single" if len(samples) == 1 else "median")
            val = int(max(samples)) if metric == "peak_memory" else round(float(statistics.median(samples)), 4)
            rounded_samples = [int(x) if metric == "peak_memory" else round(float(x), 4) for x in samples]
            for arm in arms:
                for req_id in requests:
                    row = {
                        "test_id": test_id,
                        "arm": arm,
                        "metric": metric,
                        "unit": unit,
                        "value": val,
                        "statistic": aggregation,
                        "samples": rounded_samples,
                    }
                    if req_id is not None:
                        row["request"] = req_id
                    results.append(row)
                    res_idx = len(results) - 1
                    wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                    emitted_timing_sources.add((test_id, arm, wl, sem.get("timing_source")))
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
                        "samples": rounded_samples,
                        "measurement_status": "measured",
                        "report_pointer": f"/body/results/{res_idx}",
                    })

        # Publish client TTFT, total request duration, and server prompt-evaluation time as distinct
        # measurements in measurement-record.json (and SQLite index) even when the sealed lab_task only asks for ttft_ms.
        if test.get("measure") and not simulate_failure and live_data.get("completions"):
            companion_metrics = [
                ("client_ttft_ms", live_data.get("client_ttft_ms") or []),
                ("total_request_duration_ms", live_data.get("total_request_duration_ms") or []),
                ("server_prompt_eval_ms", live_data.get("server_prompt_eval_ms") or []),
            ]
            for comp_metric, comp_samples in companion_metrics:
                if comp_metric == "client_ttft_ms" and not stream:
                    continue
                if not comp_samples:
                    continue
                sem = measurement_semantics[comp_metric]
                comp_agg = "single" if len(comp_samples) == 1 else "median"
                comp_val = round(float(statistics.median(comp_samples)), 4)
                comp_rounded = [round(float(x), 4) for x in comp_samples]
                for arm in arms:
                    for req_id in requests:
                        wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                        key = (test_id, arm, wl, sem.get("timing_source"))
                        if key in emitted_timing_sources:
                            continue
                        emitted_timing_sources.add(key)
                        measurement_records.append({
                            "test_id": test_id,
                            "arm": arm,
                            "workload": wl,
                            "original_metric": comp_metric,
                            "unified_metric": sem["unified_term"],
                            "value": comp_val,
                            "unit": sem["unit"],
                            "timing_source": sem["timing_source"],
                            "boundary": sem["boundary"],
                            "memory_pool": sem["memory_pool"],
                            "aggregation": comp_agg,
                            "sample_count": len(comp_samples),
                            "samples": comp_rounded,
                            "measurement_status": "measured",
                            "report_pointer": f"/files/summary.json#/live/{comp_metric}",
                        })

    # Publish optional diagnostic test measurements and write files/diagnostics.json when requested.
    if diagnostic_tests:
        for spec in diagnostic_tests:
            diag_id = spec["id"]
            diag_entry = diagnostics_results.get(diag_id) or {
                "id": diag_id,
                "status": "not_run",
                "reason": "Skipped due to run failure or simulated failure",
                "metrics": {},
            }
            diagnostics_results[diag_id] = diag_entry
            diag_wl = f"diagnostic:{diag_id}"
            diag_metrics = diag_entry.get("metrics") or {}
            if diag_metrics:
                for m_name, m_spec in diag_metrics.items():
                    measurement_records.append({
                        "test_id": diag_wl,
                        "arm": primary_arm,
                        "workload": diag_wl,
                        "original_metric": m_name,
                        "unified_metric": m_spec.get("unified_metric") or m_name,
                        "value": m_spec.get("value"),
                        "unit": m_spec.get("unit") or "unit",
                        "timing_source": m_spec.get("timing_source"),
                        "boundary": m_spec.get("boundary"),
                        "memory_pool": None,
                        "aggregation": m_spec.get("aggregation"),
                        "sample_count": int(m_spec.get("sample_count") or 0),
                        "samples": m_spec.get("samples"),
                        "measurement_status": "measured" if m_spec.get("value") is not None else "missing",
                        "report_pointer": f"/files/diagnostics.json#/diagnostics/{diag_id}/metrics/{m_name}",
                    })
            elif diag_entry.get("status") != "completed":
                reason = diag_entry.get("reason") or f"Optional diagnostic {diag_id} did not produce measurements"
                limits.append(f"diagnostic:{diag_id}: {reason}")
                measurement_records.append({
                    "test_id": diag_wl,
                    "arm": primary_arm,
                    "workload": diag_wl,
                    "original_metric": diag_id,
                    "unified_metric": diag_id,
                    "value": None,
                    "unit": "status",
                    "timing_source": None,
                    "boundary": diag_entry.get("status") or "unavailable",
                    "memory_pool": None,
                    "aggregation": None,
                    "sample_count": 0,
                    "samples": None,
                    "measurement_status": "simulated" if simulate_failure else "missing",
                    "report_pointer": f"/files/diagnostics.json#/diagnostics/{diag_id}",
                })

        (files_dir / "diagnostics.json").write_text(
            json.dumps(
                {
                    "schema": "factory.lab-diagnostics/1",
                    "requested": [d["id"] for d in diagnostic_tests],
                    "diagnostics": diagnostics_results,
                },
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )

    outcome = "failed" if failure_reasons else ("partial" if not_run else "completed")
    mode_label = exec_meta.get("execution_mode", "local_llama_server")
    peak_val = exec_meta.get("peak_memory_bytes") or (live_data["peak_memory"][0] if live_data.get("peak_memory") else None)
    peak_str = f", peak_memory={peak_val} B ({peak_boundary})" if peak_val else ""
    med_decode = statistics.median(live_data["decode_tokens_per_second"]) if live_data.get("decode_tokens_per_second") else 0.0
    med_ttft = (
        statistics.median(live_data["client_ttft_ms"])
        if stream and live_data.get("client_ttft_ms")
        else (statistics.median(live_data["ttft_ms"]) if live_data.get("ttft_ms") else 0.0)
    )
    diag_pairs = ",".join(f"{k}:{v.get('status')}" for k, v in diagnostics_results.items())
    diag_suffix = f", diagnostics={diag_pairs}" if diag_pairs else ""
    summary_text = (
        f"FAILED ({mode_label}): " + "; ".join(failure_reasons)
        if failure_reasons
        else f"Live {target_profile} {mode_label} run completed on {socket.gethostname()}: "
             f"decode={med_decode:.2f} tok/s, {'client_ttft' if stream else 'ttft'}={med_ttft:.2f} ms{peak_str}{diag_suffix}"
    )

    phys_device_id = resolve_physical_device_id(target_profile)
    baseline_arms = [a["id"] for a in (contract_doc.get("arms") or []) if isinstance(a, dict) and a.get("role") == "baseline"]
    env_parts = [mode_label, socket.gethostname(), exec_meta.get("image_id", "")[:19] if exec_meta.get("image_id") else None]
    measurement_record_payload = {
        "schema": "factory.lab-measurement-record/1",
        "run_context": {
            "model": model_name,
            "hardware": phys_device_id,
            "physical_device_id": phys_device_id,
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
        "hardware": phys_device_id,
        "physical_device_id": phys_device_id,
        "model": model_name,
        "started_at": started_at,
        "ended_at": ended_at,
        "pre_gpu": pre_gpu,
        "post_gpu": post_gpu,
        "teardown_verified": True,
        "execution": exec_meta,
        "measurement_semantics": measurement_semantics,
        "diagnostics": {k: v.get("status") for k, v in diagnostics_results.items()} if diagnostics_results else {},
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
            "setup": (f"host={socket.gethostname()}, physical_device_id={phys_device_id}, mode={mode_label}, profile={target_profile}, "
                      f"model={model_name if model_name is not None else 'unobserved'}, ngl={ngl}, n_predict={n_predict}, stream={stream}"),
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
