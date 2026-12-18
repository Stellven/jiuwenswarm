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
6) Native Bluezone CUDA execution of sealed runtimes and paired compiled tests.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from functools import partial
import hashlib
import http.client
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
import urllib.error
import urllib.request
import uuid

# CommandAdapter also invokes this file directly, from a request working directory.
# Resolve sibling Lab modules from this checkout rather than requiring PYTHONPATH.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


NATIVE_MODEL_ENV_OVERRIDES = frozenset({
    "LLAMA_ARG_MODEL", "LLAMA_ARG_SHARD", "LLAMA_ARG_MODEL_URL", "LLAMA_ARG_DOCKER_REPO",
    "LLAMA_ARG_HF_REPO", "LLAMA_ARG_HF_FILE", "LLAMA_ARG_MODELS_DIR", "LLAMA_ARG_MODELS_PRESET",
    "LLAMA_ARG_MMPROJ", "LLAMA_ARG_MMPROJ_URL", "LLAMA_ARG_MODEL_DRAFT", "LLAMA_ARG_HF_REPO_DRAFT",
})
PAIRED_VERIFICATION_EXTENSION = "factory.activation-parity-prefix"
BLUEZONE_CUDA_LIB = Path("/home/tcpuser01/cuda-13.2/lib64")

MAX_PINNED_PROMPT_BYTES = 1 << 20
PINNED_REQUEST_PARAMS = frozenset({
    "n_predict", "max_tokens", "temperature", "seed", "cache_prompt", "stream", "stop", "top_k", "top_p",
    "min_p", "ignore_eos", "typical_p", "repeat_penalty", "repeat_last_n",
})


class PinnedTestUnavailable(ValueError):
    """A compiled test cannot run with its exact pins on this worker."""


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


_STREAMING_LATENCY_PROMPT = "What is 17 * 23? Answer with the number and a short verification."
_DEFAULT_PROMPTS = [
    "Explain in two concise sentences what KV cache does in LLM inference.",
    _STREAMING_LATENCY_PROMPT,
    "List three primary bottlenecks during autoregressive token decoding on GPU.",
]

COMPLETION_SEED = 42
COMPLETION_CACHE_PROMPT = False
STREAMING_MEASUREMENT_SEMANTICS = {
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
}

MAX_ERROR_BODY_BYTES = 8 * 1024
MAX_JSON_BODY_BYTES = 4 * 1024 * 1024
MAX_SSE_LINE_BYTES = 256 * 1024
MAX_SSE_TOTAL_BYTES = 4 * 1024 * 1024
MAX_RETAINED_CONTENT_CHARS = 65536


def _resolve_stream_default(contract_doc: dict, loop_ext: dict) -> bool:
    """Resolve workload/extension-level default stream setting (extension -> workload defaults -> protocol)."""
    if "stream" in loop_ext:
        return bool(loop_ext["stream"])
    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    w_params = workload.get("params") if isinstance(workload.get("params"), dict) else {}
    if "stream" in w_params:
        return bool(w_params["stream"])
    protocol = ((contract_doc.get("measurement") or {}).get("protocol")) or {}
    if isinstance(protocol, dict) and "stream" in protocol:
        return bool(protocol["stream"])
    return False


def _resolve_n_predict_default(contract_doc: dict, loop_ext: dict) -> int:
    """Resolve workload/extension-level default n_predict (extension -> workload defaults -> 32)."""
    if loop_ext.get("n_predict") is not None:
        return int(loop_ext["n_predict"])
    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    w_params = workload.get("params") if isinstance(workload.get("params"), dict) else {}
    for key in ("n_predict", "max_new_tokens"):
        if w_params.get(key) is not None:
            return int(w_params[key])
    return 32


def _resolve_request_prompts(req: dict | None, req_id: str | None, loop_ext: dict) -> list[str]:
    by_req = loop_ext.get("prompts_by_request")
    if req_id and isinstance(by_req, dict) and req_id in by_req:
        val = by_req[req_id]
        if isinstance(val, list) and val:
            return [str(p) for p in val]
        if isinstance(val, str) and val.strip():
            return [val]
    if isinstance(loop_ext.get("prompts"), list) and loop_ext["prompts"]:
        return [str(p) for p in loop_ext["prompts"]]
    if isinstance(loop_ext.get("prompt"), str) and loop_ext["prompt"].strip():
        return [loop_ext["prompt"]]
    if isinstance(req, dict):
        params = req.get("params") if isinstance(req.get("params"), dict) else {}
        if isinstance(params.get("prompts"), list) and params["prompts"]:
            return [str(p) for p in params["prompts"]]
        if isinstance(params.get("prompt"), str) and params["prompt"].strip():
            return [params["prompt"]]
        if isinstance(req.get("prompt"), str) and req["prompt"].strip():
            return [req["prompt"]]
    return list(_DEFAULT_PROMPTS)


def _resolve_request_plans(contract_doc: dict, lab_task: dict, loop_ext: dict) -> list[dict]:
    """Resolve per-request execution plans: extension override -> request params -> workload defaults."""
    stream_default = _resolve_stream_default(contract_doc, loop_ext)
    n_predict_default = _resolve_n_predict_default(contract_doc, loop_ext)
    has_ext_stream = "stream" in loop_ext
    has_ext_n_predict = loop_ext.get("n_predict") is not None

    workload = contract_doc.get("workload") if isinstance(contract_doc.get("workload"), dict) else {}
    raw_requests = [r for r in (workload.get("requests") or []) if isinstance(r, dict)
                    and not (isinstance(r.get("params"), dict) and r["params"].get("benchmark") == "sol_execbench")]
    req_by_id: dict[str, dict] = {}
    workload_ids: list[str] = []
    for idx, req in enumerate(raw_requests):
        rid = str(req.get("id") or f"req-{idx}")
        req_by_id[rid] = req
        if rid not in workload_ids:
            workload_ids.append(rid)

    ordered_ids: list[str] = []
    from deploy.lab_agent.sol_lab import is_sol_test
    for test in (lab_task.get("tests") or []):
        if not isinstance(test, dict) or is_sol_test(test):
            continue
        for rid in (test.get("requests") or []):
            if rid is not None and str(rid) not in ordered_ids:
                ordered_ids.append(str(rid))
    if not ordered_ids:
        ordered_ids = workload_ids

    if not ordered_ids:
        return [{
            "request_id": None,
            "prompts": _resolve_request_prompts(None, None, loop_ext),
            "stream": stream_default,
            "n_predict": n_predict_default,
        }]

    plans: list[dict] = []
    for rid in ordered_ids:
        req = req_by_id.get(rid)
        params = req.get("params") if isinstance(req, dict) and isinstance(req.get("params"), dict) else {}
        if has_ext_stream:
            req_stream = bool(loop_ext["stream"])
        elif "stream" in params:
            req_stream = bool(params["stream"])
        elif isinstance(req, dict) and "stream" in req:
            req_stream = bool(req["stream"])
        else:
            req_stream = stream_default

        req_n_predict = n_predict_default
        if has_ext_n_predict:
            req_n_predict = int(loop_ext["n_predict"])
        else:
            for key in ("n_predict", "max_new_tokens"):
                if params.get(key) is not None:
                    req_n_predict = int(params[key])
                    break
                if isinstance(req, dict) and req.get(key) is not None:
                    req_n_predict = int(req[key])
                    break

        plans.append({
            "request_id": rid,
            "prompts": _resolve_request_prompts(req, rid, loop_ext),
            "stream": req_stream,
            "n_predict": req_n_predict,
        })
    return plans


def _resolve_stream_flag(contract_doc: dict, loop_ext: dict) -> bool:
    """Return True if extension/defaults or any workload request enables streaming."""
    plans = _resolve_request_plans(contract_doc, {}, loop_ext)
    return any(p["stream"] for p in plans)


def _resolve_n_predict(contract_doc: dict, loop_ext: dict) -> int:
    plans = _resolve_request_plans(contract_doc, {}, loop_ext)
    return int(plans[0]["n_predict"]) if plans else 32


def _resolve_prompts(contract_doc: dict, loop_ext: dict) -> list[str]:
    plans = _resolve_request_plans(contract_doc, {}, loop_ext)
    found: list[str] = []
    for plan in plans:
        found.extend(plan["prompts"])
    return found or list(_DEFAULT_PROMPTS)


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


def _apply_remaining_deadline(conn: http.client.HTTPConnection, resp: http.client.HTTPResponse | None, deadline: float, label: str) -> None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(f"{label} exceeded total request deadline")
    sock = getattr(conn, "sock", None)
    if sock is not None:
        try:
            sock.settimeout(remaining)
        except OSError:
            pass
    if resp is not None:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        rsock = getattr(raw, "_sock", None)
        if rsock is not None and rsock is not sock:
            try:
                rsock.settimeout(remaining)
            except OSError:
                pass


def _read_bounded_body(
    conn: http.client.HTTPConnection,
    resp: http.client.HTTPResponse,
    deadline: float,
    max_bytes: int,
    label: str,
    *,
    allow_truncate: bool = False,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        _apply_remaining_deadline(conn, resp, deadline, label)
        to_read = min(65536, max_bytes - total + (0 if allow_truncate else 1))
        if to_read <= 0:
            if allow_truncate:
                break
            raise RuntimeError(f"{label} exceeded maximum size ({max_bytes} bytes)")
        part = resp.read(to_read)
        if not part:
            break
        chunks.append(part)
        total += len(part)
        if total > max_bytes:
            if allow_truncate:
                break
            raise RuntimeError(f"{label} exceeded maximum size ({max_bytes} bytes)")
    data = b"".join(chunks)
    return data[:max_bytes] if allow_truncate else data


def _server_timing(value) -> float | None:
    if type(value) not in (int, float) or value < 0:
        return None
    try:
        return float(value) if math.isfinite(value) else None
    except OverflowError:
        return None


def _run_completion_request(
    port: int,
    prompt: str,
    n_predict: int,
    *,
    stream: bool = False,
    pinned_payload: dict | None = None,
    timeout: float = 120.0,
    max_json_bytes: int = MAX_JSON_BODY_BYTES,
    max_sse_line_bytes: int = MAX_SSE_LINE_BYTES,
    max_sse_total_bytes: int = MAX_SSE_TOTAL_BYTES,
    max_content_chars: int = MAX_RETAINED_CONTENT_CHARS,
) -> dict:
    """Execute one /completion call with bounded reads, full SSE framing, and a total monotonic deadline."""
    payload = pinned_payload if pinned_payload is not None else {
        "prompt": prompt,
        "n_predict": int(n_predict),
        "temperature": 0.0,
        "seed": COMPLETION_SEED,
        "cache_prompt": COMPLETION_CACHE_PROMPT,
        "stream": bool(stream),
    }
    raw_body = json.dumps(payload).encode("utf-8")
    t_start = time.monotonic()
    deadline = t_start + float(timeout)
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    t_first_token: float | None = None
    t_first_token_id: float | None = None
    t_last_token_id: float | None = None
    first_nonempty_idx: int | None = None
    chunk_count = 0
    content_parts: list[str] = []
    retained_chars = 0
    total_content_chars = 0
    timings: dict = {}
    tokens_predicted = None
    tokens_evaluated = None
    token_ids = []
    truncated = None
    stop_type = None
    used_sse = False
    terminated = False
    done_received = False

    def _append_content(piece: str) -> None:
        nonlocal retained_chars, total_content_chars
        total_content_chars += len(piece)
        if retained_chars < max_content_chars:
            keep = piece[: max_content_chars - retained_chars]
            content_parts.append(keep)
            retained_chars += len(keep)

    def _dispatch_sse_event(data_lines: list[str]) -> None:
        nonlocal t_first_token, first_nonempty_idx, chunk_count, timings, tokens_predicted, tokens_evaluated
        nonlocal t_first_token_id, t_last_token_id, truncated, stop_type, terminated, done_received
        if not data_lines:
            return
        data_str = "\n".join(data_lines)
        if not data_str.strip():
            return
        if data_str.strip() == "[DONE]":
            terminated = True
            done_received = True
            return
        try:
            chunk = json.loads(data_str)
        except ValueError as exc:
            raise RuntimeError(f"Malformed JSON in SSE event: {exc}") from None
        if not isinstance(chunk, dict):
            raise RuntimeError("Malformed SSE event: expected JSON object")
        if "error" in chunk:
            raise RuntimeError(f"POST /completion returned an SSE error event: {str(chunk['error'])[:300]}")
        piece = chunk.get("content")
        finish_reason = None
        if isinstance(chunk.get("choices"), list) and chunk["choices"]:
            c0 = chunk["choices"][0]
            if isinstance(c0, dict):
                finish_reason = c0.get("finish_reason")
                if piece is None:
                    delta = c0.get("delta") if isinstance(c0.get("delta"), dict) else {}
                    piece = delta.get("content") if delta.get("content") is not None else c0.get("text")
        if isinstance(piece, str):
            if t_first_token is None and len(piece) > 0:
                t_first_token = time.monotonic()
                first_nonempty_idx = chunk_count
            _append_content(piece)
        if isinstance(chunk.get("timings"), dict):
            timings = chunk["timings"]
        if chunk.get("tokens_predicted") is not None:
            tokens_predicted = chunk.get("tokens_predicted")
        if chunk.get("tokens_evaluated") is not None:
            tokens_evaluated = chunk["tokens_evaluated"]
        if isinstance(chunk.get("tokens"), list):
            token_ids.extend(chunk["tokens"])
            if chunk["tokens"]:
                t_last_token_id = time.monotonic()
                if t_first_token_id is None:
                    t_first_token_id = t_last_token_id
        if "truncated" in chunk:
            truncated = chunk["truncated"]
        if "stop_type" in chunk:
            stop_type = chunk["stop_type"]
        if chunk.get("stop") is True or finish_reason is not None:
            terminated = True
        chunk_count += 1

    try:
        conn.request(
            "POST",
            "/completion",
            body=raw_body,
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream, application/json" if stream else "application/json",
            },
        )
        _apply_remaining_deadline(conn, None, deadline, "POST /completion response headers")
        resp = conn.getresponse()
        if resp.status != 200:
            err_bytes = _read_bounded_body(
                conn, resp, deadline, MAX_ERROR_BODY_BYTES, "POST /completion error body", allow_truncate=True
            )
            err_body = err_bytes.decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"POST /completion returned HTTP {resp.status}: {err_body}")

        ctype = (resp.getheader("Content-Type") or "").lower()
        if stream and "text/event-stream" in ctype:
            used_sse = True
            event_data_lines: list[str] = []
            sse_bytes_read = 0
            while True:
                _apply_remaining_deadline(conn, resp, deadline, "POST /completion SSE stream")
                raw_line = resp.readline(max_sse_line_bytes + 1)
                if not raw_line:
                    if event_data_lines:
                        _dispatch_sse_event(event_data_lines)
                        event_data_lines.clear()
                    break
                if len(raw_line) > max_sse_line_bytes and not raw_line.endswith(b"\n"):
                    raise RuntimeError(f"SSE line exceeded maximum size ({max_sse_line_bytes} bytes)")
                sse_bytes_read += len(raw_line)
                if sse_bytes_read > max_sse_total_bytes:
                    raise RuntimeError(f"SSE response exceeded maximum total size ({max_sse_total_bytes} bytes)")
                line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
                if line == "":
                    _dispatch_sse_event(event_data_lines)
                    event_data_lines.clear()
                    if done_received or terminated:
                        break
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    field_val = line[5:]
                    if field_val.startswith(" "):
                        field_val = field_val[1:]
                    event_data_lines.append(field_val)
            if not terminated:
                raise RuntimeError("Incomplete SSE stream: premature EOF before stop:true or [DONE]")
            t_end = time.monotonic()
            content = "".join(content_parts)
        else:
            body_bytes = _read_bounded_body(
                conn, resp, deadline, max_json_bytes, "POST /completion JSON body", allow_truncate=False
            )
            t_end = time.monotonic()
            res = json.loads(body_bytes.decode("utf-8"))
            if not isinstance(res, dict):
                raise RuntimeError("POST /completion returned non-object JSON payload")
            raw_content = res.get("content") or ""
            _append_content(str(raw_content))
            content = "".join(content_parts)
            timings = res.get("timings") if isinstance(res.get("timings"), dict) else {}
            tokens_predicted = res.get("tokens_predicted")
            tokens_evaluated = res.get("tokens_evaluated")
            if isinstance(res.get("tokens"), list):
                token_ids.extend(res["tokens"])
        if time.monotonic() > deadline:
            raise TimeoutError("POST /completion exceeded total request deadline")
    finally:
        conn.close()

    total_duration_ms = (t_end - t_start) * 1000.0
    client_ttft_ms = ((t_first_token - t_start) * 1000.0) if (used_sse and t_first_token is not None) else None

    return {
        "stream_requested": bool(stream),
        "stream_sse_received": used_sse,
        "stream_chunks": chunk_count,
        "stream_terminated": terminated if used_sse else None,
        "first_nonempty_chunk_index": first_nonempty_idx,
        "content": content,
        "content_chars": total_content_chars,
        "tokens_predicted": tokens_predicted,
        "tokens_evaluated": tokens_evaluated,
        "token_ids": token_ids,
        "first_token_id_ms": (t_first_token_id - t_start) * 1000.0 if t_first_token_id is not None else None,
        "last_token_id_ms": (t_last_token_id - t_start) * 1000.0 if t_last_token_id is not None else None,
        "truncated": truncated,
        "stop_type": stop_type,
        "timings": timings,
        "decode_tps": _server_timing(timings.get("predicted_per_second")) or None,
        "prefill_tps": _server_timing(timings.get("prompt_per_second")) or None,
        "client_ttft_ms": client_ttft_ms,
        "total_request_duration_ms": total_duration_ms,
        "server_prompt_eval_ms": _server_timing(timings.get("prompt_ms")),
    }


def _summarize_samples(samples: list[float]) -> dict:
    if not samples:
        return {"count": 0, "median": None, "mean": None, "stdev": None, "min": None, "max": None,
                "range": None, "cv_pct": None, "samples": []}
    minimum, maximum = min(samples), max(samples)
    mean_v = statistics.mean(samples)
    stdev_v = statistics.stdev(samples) if len(samples) >= 2 else None
    cv_pct = (stdev_v / mean_v * 100.0) if (stdev_v is not None and mean_v > 0) else None
    return {
        "count": len(samples),
        "median": round(float(statistics.median(samples)), 4),
        "mean": round(float(mean_v), 4),
        "stdev": round(float(stdev_v), 4) if stdev_v is not None else None,
        "min": round(float(minimum), 4),
        "max": round(float(maximum), 4),
        "range": round(float(maximum - minimum), 4),
        "cv_pct": round(float(cv_pct), 4) if cv_pct is not None else None,
        "samples": [round(float(x), 4) for x in samples],
    }


def _run_streaming_latency(port: int, params: dict) -> dict:
    """Run one short stream independently of the baseline request plan."""
    prompt = params.get("prompt", _STREAMING_LATENCY_PROMPT)
    n_predict = params.get("n_predict", 12)

    sample = _run_completion_request(port, prompt, n_predict, stream=True)
    result = {"id": "streaming_latency", "params": {"n_predict": n_predict, "stream": True}, "metrics": {}}
    if not sample["stream_sse_received"]:
        return {**result, "status": "unavailable", "reason": "The server did not return an SSE completion"}

    result["stream_chunks"] = sample["stream_chunks"]
    result["first_nonempty_chunk_index"] = sample["first_nonempty_chunk_index"]
    predicted = sample["tokens_predicted"]
    result["tokens_predicted"] = predicted if type(predicted) is int and predicted >= 0 else None
    missing = []
    for name, semantics in STREAMING_MEASUREMENT_SEMANTICS.items():
        value = sample[name]
        if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
            missing.append(name)
            continue
        value = round(value, 4)
        result["metrics"][name] = {
            "unified_metric": semantics["unified_term"],
            "value": value,
            "unit": semantics["unit"],
            "timing_source": semantics["timing_source"],
            "boundary": semantics["boundary"],
            "aggregation": "single",
            "sample_count": 1,
            "samples": [value],
        }
    if missing:
        return {**result, "status": "unavailable", "reason": "Missing streaming timings: " + ", ".join(missing)}
    return {**result, "status": "completed"}


def _run_server_diagnostics(
    port: int,
    prompts: list[str],
    n_predict: int,
    *,
    stream: bool,
    diagnostic_tests: list[dict],
    context: int,
) -> dict[str, dict]:
    """Execute optional server-backed diagnostic tests on the live running server, isolated per probe."""
    from deploy.lab_agent.diagnostic_params import validate_probe_params

    out: dict[str, dict] = {}
    for spec in diagnostic_tests:
        diag_id = spec["id"]
        params = spec.get("params") or {}
        try:
            validate_probe_params(diag_id, params)
            if diag_id == "streaming_latency":
                out[diag_id] = _run_streaming_latency(port, params)
            elif diag_id == "repeat_variance":
                repeats = params.get("repeats", 5)
                diag_n_predict = params.get("n_predict", 32)
                prompt = params.get("prompt") or prompts[0]
                runs = []
                decodes, client_ttfts, server_prompts, totals = [], [], [], []
                # A baseline request may use a different prompt or output budget.
                request = partial(_run_completion_request, port, prompt, diag_n_predict, stream=stream, timeout=120.0)
                request()  # Warm up once under the measurement settings.
                for idx in range(repeats):
                    sample = request()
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
                if s_prompt_stats["cv_pct"] is not None:
                    metrics["server_prompt_eval_cv_pct"] = {
                        "unified_metric": "server_prompt_eval_cv_pct",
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
                    "params": {
                        "warmup_repeats": 1,
                        "repeats": repeats,
                        "n_predict": diag_n_predict,
                        "seed": COMPLETION_SEED,
                        "cache_prompt": COMPLETION_CACHE_PROMPT,
                        "stream": bool(stream),
                    },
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
                prefills: list[float] = []
                client_ttfts: list[float] = []
                server_prompts: list[float] = []
                for words in lengths:
                    prompt = _make_synthetic_prompt(words)
                    sample = _run_completion_request(port, prompt, diag_n_predict, stream=stream, timeout=180.0)
                    if sample["prefill_tps"] is not None:
                        prefills.append(sample["prefill_tps"])
                    # Aggregate client TTFT and server prompt time independently — never fall back server prompt_ms into client TTFT.
                    if stream and sample["client_ttft_ms"] is not None:
                        client_ttfts.append(sample["client_ttft_ms"])
                    if sample["server_prompt_eval_ms"] is not None:
                        server_prompts.append(sample["server_prompt_eval_ms"])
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
                if stream and client_ttfts:
                    metrics["prefill_sweep_max_ttft_ms"] = {
                        "unified_metric": "ttft",
                        "value": round(max(client_ttfts), 4),
                        "unit": "ms",
                        "timing_source": "client_stream_first_token",
                        "boundary": "client_request_to_first_token",
                        "aggregation": "max",
                        "sample_count": len(client_ttfts),
                        "samples": [round(x, 4) for x in client_ttfts],
                    }
                if server_prompts:
                    metrics["prefill_sweep_max_server_prompt_eval_ms"] = {
                        "unified_metric": "server_prompt_eval_time",
                        "value": round(max(server_prompts), 4),
                        "unit": "ms",
                        "timing_source": "server_timings.prompt_ms",
                        "boundary": "server_prompt_eval_ms",
                        "aggregation": "max",
                        "sample_count": len(server_prompts),
                        "samples": [round(x, 4) for x in server_prompts],
                    }
                    if not stream:
                        metrics["prefill_sweep_max_ttft_ms"] = {
                            "unified_metric": "server_prompt_eval_time",
                            "value": round(max(server_prompts), 4),
                            "unit": "ms",
                            "timing_source": "server_timings.prompt_ms",
                            "boundary": "server_prompt_eval_ms",
                            "aggregation": "max",
                            "sample_count": len(server_prompts),
                            "samples": [round(x, 4) for x in server_prompts],
                        }
                out[diag_id] = {
                    "id": diag_id,
                    "status": "completed",
                    "params": {"prompt_word_lengths": lengths, "n_predict": diag_n_predict, "stream": bool(stream)},
                    "points": points,
                    "metrics": metrics,
                }
        except Exception as exc:
            out[diag_id] = {
                "id": diag_id,
                "status": "failed",
                "reason": str(exc),
                "metrics": {},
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
    report_base = files_dir / f"nsys-profile-{uuid.uuid4().hex}"
    nsys_log = report_base.with_suffix(".log")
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
    probe_n_predict = max(1, min(int(n_predict), 256))
    log_fp = nsys_log.open("w", encoding="utf-8")
    proc = None
    killed = False
    termination_requested = False
    probe_error: str | None = None
    sample: dict | None = None
    try:
        proc = subprocess.Popen(cmd, stdout=log_fp, stderr=subprocess.STDOUT, env=env)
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
        sample = _run_completion_request(port, prompt, probe_n_predict, stream=stream, timeout=120.0)
    except Exception as exc:
        probe_error = str(exc)
    finally:
        try:
            if proc is not None and proc.poll() is None:
                termination_requested = True
                proc.terminate()
                try:
                    proc.wait(timeout=30)
                except subprocess.TimeoutExpired:
                    killed = True
                    proc.kill()
                    proc.wait(timeout=5)
        finally:
            log_fp.close()

    capture_exts = {".nsys-rep", ".qdrep", ".sqlite"}
    capture_files = [
        p for p in sorted(report_base.with_suffix(ext) for ext in capture_exts)
        if p.is_file() and p.stat().st_size > 0
    ]
    expected_exit_codes = {0}
    if termination_requested:
        expected_exit_codes.update({-signal.SIGTERM, 128 + signal.SIGTERM})
    if probe_error is None and not killed and proc is not None and proc.returncode not in expected_exit_codes:
        probe_error = f"nsys profiler exited with unexpected code {proc.returncode}"
    if probe_error is not None:
        return {
            "id": "nsys_profile",
            "status": "failed",
            "reason": probe_error,
            "log_file": nsys_log.name,
            "report_files": [p.name for p in capture_files],
            "params": {"n_predict": probe_n_predict, "stream": bool(stream)},
            "metrics": {},
        }
    if killed:
        return {
            "id": "nsys_profile",
            "status": "failed",
            "reason": "nsys profiler did not finalize cleanly on shutdown and was killed",
            "log_file": nsys_log.name,
            "report_files": [p.name for p in capture_files],
            "params": {"n_predict": probe_n_predict, "stream": bool(stream)},
            "metrics": {},
        }
    if not capture_files:
        return {
            "id": "nsys_profile",
            "status": "failed",
            "reason": f"nsys exited (code={proc.returncode}) without producing a nonempty capture artifact",
            "log_file": nsys_log.name,
            "report_files": [],
            "params": {"n_predict": probe_n_predict, "stream": bool(stream)},
            "metrics": {},
        }

    assert sample is not None
    return {
        "id": "nsys_profile",
        "status": "completed",
        "log_file": nsys_log.name,
        "report_files": [p.name for p in capture_files],
        "params": {"n_predict": probe_n_predict, "stream": bool(stream)},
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


def _gpu_process_memory(pid: int) -> int | None:
    """Read the CUDA memory charged to this process across its visible GPUs."""
    try:
        output = subprocess.check_output(
            ["nvidia-smi", "--query-compute-apps=pid,used_memory", "--format=csv,noheader,nounits"],
            text=True, timeout=2, stderr=subprocess.DEVNULL,
        )
        memory = [int(mib) for owner, mib in
                  (map(str.strip, line.split(",")) for line in output.splitlines()) if owner == str(pid)]
        return sum(memory) * 2**20 if memory else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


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


def _wait_for_server(port: int, check_alive) -> None:
    await_server(port, check_alive)


def benchmark_server(
    port: int,
    prompts: list[str],
    n_predict: int,
    check_alive,
    *,
    stream: bool = False,
    diagnostic_tests: list[dict] | None = None,
    context: int = 2048,
    request_plans: list[dict] | None = None,
    snapshot_baseline_memory=None,
) -> dict:
    _wait_for_server(port, check_alive)

    effective_plans = (
        list(request_plans)
        if request_plans
        else [{
            "request_id": None,
            "prompts": list(prompts),
            "stream": bool(stream),
            "n_predict": int(n_predict),
        }]
    )

    decode_tps: list[float] = []
    prefill_tps: list[float] = []
    ttft_ms: list[float] = []
    ttft_sources: list[str] = []
    client_ttft_ms: list[float] = []
    total_request_duration_ms: list[float] = []
    server_prompt_eval_ms: list[float] = []
    completions = []
    by_request: dict[str, dict] = {}
    comp_idx = 0

    for plan in effective_plans:
        req_id = plan.get("request_id")
        req_stream = bool(plan.get("stream", stream))
        req_n_predict = int(plan.get("n_predict", n_predict))
        req_prompts = list(plan.get("prompts") or prompts)

        bucket = {
            "request_id": req_id,
            "stream": req_stream,
            "n_predict": req_n_predict,
            "decode_tokens_per_second": [],
            "prefill_tokens_per_second": [],
            "ttft_ms": [],
            "ttft_sources": [],
            "client_ttft_ms": [],
            "total_request_duration_ms": [],
            "server_prompt_eval_ms": [],
        }

        for prompt in req_prompts:
            sample = _run_completion_request(port, prompt, req_n_predict, stream=req_stream, timeout=120.0)
            if sample["decode_tps"] is not None:
                decode_tps.append(sample["decode_tps"])
                bucket["decode_tokens_per_second"].append(sample["decode_tps"])
            if sample["prefill_tps"] is not None:
                prefill_tps.append(sample["prefill_tps"])
                bucket["prefill_tokens_per_second"].append(sample["prefill_tps"])
            total_request_duration_ms.append(sample["total_request_duration_ms"])
            bucket["total_request_duration_ms"].append(sample["total_request_duration_ms"])
            if sample["server_prompt_eval_ms"] is not None:
                server_prompt_eval_ms.append(sample["server_prompt_eval_ms"])
                bucket["server_prompt_eval_ms"].append(sample["server_prompt_eval_ms"])
            if sample["client_ttft_ms"] is not None:
                client_ttft_ms.append(sample["client_ttft_ms"])
                bucket["client_ttft_ms"].append(sample["client_ttft_ms"])

            if req_stream:
                # Honor stream: true — never conflate server prompt_ms into ttft_ms on a streaming request.
                if sample["client_ttft_ms"] is not None:
                    ttft_ms.append(sample["client_ttft_ms"])
                    ttft_sources.append("client_stream_first_token")
                    bucket["ttft_ms"].append(sample["client_ttft_ms"])
                    bucket["ttft_sources"].append("client_stream_first_token")
            else:
                if sample["server_prompt_eval_ms"] is not None:
                    ttft_ms.append(sample["server_prompt_eval_ms"])
                    ttft_sources.append("server_timings.prompt_ms")
                    bucket["ttft_ms"].append(sample["server_prompt_eval_ms"])
                    bucket["ttft_sources"].append("server_timings.prompt_ms")
                else:
                    ttft_ms.append(sample["total_request_duration_ms"])
                    ttft_sources.append("client_whole_request_fallback")
                    bucket["ttft_ms"].append(sample["total_request_duration_ms"])
                    bucket["ttft_sources"].append("client_whole_request_fallback")

            completions.append({
                "index": comp_idx,
                "request_id": req_id,
                "n_predict": req_n_predict,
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
            comp_idx += 1

        if req_id is not None:
            by_request[str(req_id)] = bucket

    # Snapshot baseline peak memory immediately after baseline requests and BEFORE optional probes run.
    baseline_peak_bytes: int | None = None
    baseline_peak_boundary = "unavailable"
    if callable(snapshot_baseline_memory):
        baseline_peak_bytes, baseline_peak_boundary = snapshot_baseline_memory()

    diag_prompts = effective_plans[0]["prompts"] if effective_plans else prompts
    diag_stream = any(bool(p.get("stream")) for p in effective_plans)
    diag_n_predict = int(effective_plans[0].get("n_predict", n_predict)) if effective_plans else int(n_predict)
    diagnostics = (
        _run_server_diagnostics(
            port,
            diag_prompts,
            diag_n_predict,
            stream=diag_stream,
            diagnostic_tests=diagnostic_tests,
            context=context,
        )
        if diagnostic_tests
        else {}
    )

    result = {
        "decode_tokens_per_second": decode_tps,
        "prefill_tokens_per_second": prefill_tps,
        "ttft_ms": ttft_ms,
        "ttft_sources": ttft_sources,
        "client_ttft_ms": client_ttft_ms,
        "total_request_duration_ms": total_request_duration_ms,
        "server_prompt_eval_ms": server_prompt_eval_ms,
        "by_request": by_request,
        "stream": bool(diag_stream),
        "completions": completions,
        "diagnostics": diagnostics,
        "port": port,
        "peak_memory_boundary": baseline_peak_boundary,
    }
    if baseline_peak_bytes is not None:
        result["peak_memory"] = [baseline_peak_bytes]
    return result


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


def _compiled_test_requests(contract_doc: dict, release_doc: dict, test: dict, benchmark_sha256: str,
                            *, screening_stage: str | None = None) -> list[dict]:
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
    if screening_stage is None:
        prompts = [_pinned_prompt(contract_doc, release_doc, workload)] * len(requests)
    else:
        prompts = [(request.get("params") or {}).get("prompt") for request in requests]
        if any(len(prompt.encode("utf-8")) > MAX_PINNED_PROMPT_BYTES for prompt in prompts):
            raise PinnedTestUnavailable("workload_unsupported: a screening prompt exceeds the Spark text input limit")
    prepared = []
    for request, prompt in zip(requests, prompts, strict=True):
        params = dict(request.get("params") or {})
        if screening_stage is not None:
            params.pop("prompt", None)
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
    stream = payload.get("stream", False)
    sample = _run_completion_request(port, payload["prompt"], payload["n_predict"], stream=stream,
                                     pinned_payload=payload)
    if stream and not sample["stream_sse_received"]:
        raise RuntimeError("Pinned streaming workload received a non-streaming response")
    return sample, sample["client_ttft_ms"], sample["total_request_duration_ms"]


def _screening_sample(body: dict, first_ms: float | None, total_ms: float, expected: int, output: int) -> dict:
    timings = body.get("timings") or {}
    if (body.get("truncated") is not False or body.get("stop_type") != "limit"
            or body.get("tokens_predicted") != output or timings.get("prompt_n") != expected
            or timings.get("cache_n", 0) != 0):
        raise RuntimeError("Screening requires full uncached prompt evaluation and generation to the token limit")
    first_token = body.get("first_token_id_ms")
    last_token = body.get("last_token_id_ms")
    if (any(type(value) not in (int, float) or not math.isfinite(value)
            for value in (first_ms, total_ms, first_token, last_token))
            or not 0 < first_ms <= last_token <= total_ms or not 0 < first_token < last_token):
        raise RuntimeError("Screening requires client TTFT and complete streamed token-arrival timing")
    return {
        "tokens_evaluated": expected,
        "client_ttft_ms": first_token,
        "total_request_duration_ms": total_ms,
        "first_token_id_ms": first_token,
        "last_token_id_ms": last_token,
        "decode_tokens_per_second": 1000.0 * (output - 1) / (last_token - first_token),
    }


def _benchmark_pinned_server(port: int, requests: list[dict], check_alive, launched: float, *,
                             screening_stage: str | None = None) -> dict:
    _wait_for_server(port, check_alive)
    live = {"requests": {}, "load_seconds": [time.monotonic() - launched]}
    if screening_stage is not None:
        # Warm the engine once without counting the warm-up or caching its prompt for any measured request.
        check_alive()
        _pinned_completion(port, {**requests[0]["payload"], "n_predict": 1})
        live.update(screening_stage=screening_stage, warmup_requests=1, cache_prompt=False)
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
            screening_sample = {}
            if screening_stage is not None:
                screening_sample = _screening_sample(body, first_ms, total_ms, expected, request["payload"]["n_predict"])
                first_ms = screening_sample["client_ttft_ms"]
            decode_tps = screening_sample.get("decode_tokens_per_second", timings.get("predicted_per_second"))
            for metric, value in (
                ("decode_tokens_per_second", decode_tps),
                ("prefill_tokens_per_second", timings.get("prompt_per_second")),
                ("server_prompt_eval_ms", timings.get("prompt_ms")),
                ("client_ttft_ms", first_ms),
                ("total_request_duration_ms", total_ms),
            ):
                if (type(value) in (int, float) and math.isfinite(value) and value >= 0
                        and (not metric.endswith("_per_second") or value > 0)):
                    measured.setdefault(metric, []).append(value)
            completion = {"repeat": repeat + 1, "content": body["content"][:200],
                          "tokens_predicted": body.get("tokens_predicted"), "timings": timings, **screening_sample}
            if request["payload"].get("return_tokens"):
                tokens = body.get("token_ids") or []
                if (not tokens or any(type(token) is not int or token < 0 for token in tokens)
                        or len(tokens) != body.get("tokens_predicted")):
                    raise RuntimeError("Pinned measurement requires the complete native token sequence")
                completion["token_ids"] = tokens
            measured["completions"].append(completion)
    return live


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


def _resolve_launch_spec(
    release_doc: dict, fallback_model_path: Path | None, ngl: int, port: int, *,
    arm_name=None, env_override=None, warmed_context: int | None = None, native=False,
    native_cuda=False, pinned_gpu=False, screening_context: int | None = None,
) -> tuple[list[str], list[str], list[str], dict]:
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
            "-lv", "--verbosity", "--log-verbosity", "--slot-save-path",
        )) or (native and not pinned_gpu and option in ("-ngl", "--gpu-layers", "--n-gpu-layers")) or (
            native and not native_cuda and option in ("-ncmoe", "--n-cpu-moe", "--device", "-dev",
            "-ts", "--tensor-split", "-sm", "--split-mode", "-mg", "--main-gpu",
        )):
            i += 1 if equal else 2
            continue
        if native and not native_cuda and option in ("--cpu-moe", "-cmoe"):
            i += 1
            continue
        if warmed_context is not None:
            if option in ("-c", "--ctx-size"):
                i += 1 if equal else 2
                continue
            if option in ("--warmup", "--no-warmup", "--slots", "--no-slots"):
                i += 1
                continue
        if screening_context is not None:
            if option in ("-c", "--ctx-size", "-np", "--parallel"):
                i += 1 if equal else 2
                continue
            if option in ("--warmup", "--no-warmup"):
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

    if not raw_argv and screening_context is None:
        if not native:
            cleaned_argv.extend(["-ngl", str(ngl)])
        cleaned_argv.extend(["-c", str(warmed_context or 2048), "-np", "1"])
    if warmed_context is not None:
        if raw_argv:
            cleaned_argv.extend(["-c", str(warmed_context)])
        cleaned_argv.extend(["--warmup", "--slots"])
    if screening_context is not None:
        if pack_dir is None or len(model_args) > 1:
            raise ValueError("Screening requires exactly one model from the admitted pack")
        model_member = model_args[0].removeprefix(pack_prefix) if model_args else first
        cleaned_argv.extend(["--ctx-size", str(screening_context), "--parallel", "1", "--warmup"])

    if native:
        if pack_dir is not None:
            pack_prefix = pack_mount_target.rstrip("/") + "/"
            cleaned_argv = [arg.replace(pack_prefix, str(pack_dir) + "/") for arg in cleaned_argv]
        if not any(token.partition("=")[0] in ("-c", "--ctx-size") for token in cleaned_argv):
            cleaned_argv.extend(["-c", "2048"])
        if native_cuda:
            if not pinned_gpu:
                cleaned_argv.extend(["-ngl", str(ngl)])
            elif not any(
                token.partition("=")[0] in ("-ngl", "--gpu-layers", "--n-gpu-layers") for token in cleaned_argv
            ):
                cleaned_argv.extend(["-ngl", "all"])
        # Recent llama-server builds only emit the layer offload count at trace level.
        cleaned_argv.extend(["-lv", "4" if pinned_gpu or screening_context is not None else "3"])
    cleaned_argv.extend(["--host", "127.0.0.1", "--port", str(port)])
    meta = {
        "pack_dir_mounted": str(pack_dir) if pack_dir is not None else None,
        "pack_mount_target": pack_mount_target if pack_dir is not None else None,
        "launch_arm": arm_name,
        "launch_digest": launch.get("digest") if isinstance(launch, dict) else None,
        "effective_argv": cleaned_argv,
    }
    if screening_context is not None:
        meta.update(model_member=model_member, context=screening_context, parallel=1)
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
    pinned_requests: list[dict] | None = None,
    stream: bool = False,
    diagnostic_tests: list[dict] | None = None,
    context: int = 2048,
    request_plans: list[dict] | None = None,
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
    launched = time.monotonic()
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

        if benchmark is not None or pinned_requests is not None:
            if benchmark is not None:
                live = benchmark(port, check_alive, read_logs)
            else:
                live = _benchmark_pinned_server(port, pinned_requests, check_alive, launched)
            peak_mem_bytes, peak_mem_boundary = _read_container_cgroup_peak_memory(container_id)
            if peak_mem_bytes is not None:
                live["peak_memory"] = [peak_mem_bytes]
        else:
            live = benchmark_server(
                port, prompts, n_predict, check_alive,
                stream=stream, diagnostic_tests=diagnostic_tests, context=context,
                request_plans=request_plans,
                snapshot_baseline_memory=lambda: _read_container_cgroup_peak_memory(container_id),
            )
            peak_mem_bytes = live["peak_memory"][0] if live.get("peak_memory") else None
            peak_mem_boundary = live.get("peak_memory_boundary") or "unavailable"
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


def _screening_stage(package: dict) -> str | None:
    from jiuwenswarm.factory.lab_packaging import WAVE_COMPARISON_EXTENSION

    comparison = ((package.get("lab_task") or {}).get("extensions") or {}).get(WAVE_COMPARISON_EXTENSION)
    return comparison.get("screening_stage") if isinstance(comparison, dict) else None


def _evaluate_compiled_tests(package: dict, release_doc: dict | None, request_id: str, model_path: Path,
                             ngl: int, files_dir: Path, min_decode_tps, *,
                             native_x86: bool = False, cuda: bool = False,
                             gpu: dict | None = None) -> tuple[dict, dict, list[str], dict]:
    """Resolve and execute each admitted v2 test independently, with no v1 smoke fallback."""
    from jiuwenswarm.factory.lab_packaging import WAVE_COMPARISON_EXTENSION
    from jiuwenswarm.factory.lab_screening import performance_panel

    task = package["lab_task"]
    origin = package.get("origin") or {}
    pin_envelope = (task.get("extensions") or {}).get("factory.lab-package-v2") or {}
    runs = {}
    unavailable = {}
    failures = []
    mode = "native_bluezone_cuda" if cuda else "native_x86_64" if native_x86 else "docker_oci"
    meta = {"execution_mode": mode, "compiled_tests": {}}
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
    launch_arms = (release_doc.get("launch") or {}).get("arms") or {}
    comparison = (task.get("extensions") or {}).get(WAVE_COMPARISON_EXTENSION) or {}
    screening_stage = _screening_stage(package)
    for index, (task_test, test) in enumerate(zip(tasks, pins), start=1):
        test_id = task_test["id"]
        test_meta = meta["compiled_tests"][test_id] = {"pins": test}
        arms = task_test.get("arms") or ["candidate"]
        pair = task_test.get("compare")
        policy = comparison.get("gate_policy", "bit_exact")
        try:
            if len(arms) > 1 and (
                not cuda or not isinstance(pair, dict) or len(arms) != 2
                or pair.get("base") == pair.get("candidate")
                or set(arms) != {pair.get("base"), pair.get("candidate")}
                or not set(arms) <= launch_arms.keys()
            ):
                raise PinnedTestUnavailable("paired_launch_unavailable: two distinct sealed CUDA arms are required")
            if launch_arms and not set(arms) <= launch_arms.keys():
                raise PinnedTestUnavailable("sealed_launch_unavailable: test names an undeclared launch arm")
            if policy not in {"bit_exact", "quality_non_inferiority"}:
                raise PinnedTestUnavailable("unsupported_gate_policy: the compiled test has an unknown gate")
            if screening_stage is not None and (
                len(arms) != 2 or not native_x86 or not cuda or not (gpu or {}).get("device_uuid")
            ):
                raise PinnedTestUnavailable("screening_launch_unavailable: screening requires a paired test "
                                           "on a pinned physical Bluezone GPU")
            if screening_stage is not None:
                performance_panel(contract_doc, pins, screening_stage)
            prepared = _compiled_test_requests(contract_doc, release_doc, test, benchmark_sha256,
                                               screening_stage=screening_stage)
            request_ids = [request["id"] for request in prepared]
            if request_ids != task_test.get("requests", []) or len(set(request_ids)) != len(request_ids):
                raise PinnedTestUnavailable("compiled_test_manifest_invalid: task requests differ from the sealed workload")
            if task_test.get("repeats") != test["repeats"]:
                raise PinnedTestUnavailable("compiled_test_manifest_invalid: task repeats differ from the sealed test")
            screening_context = None
            if screening_stage is not None:
                screening_context = max(spec["expect"]["rendered_prompt_tokens"] + spec["payload"]["n_predict"]
                                        for spec in prepared) + 32
                if screening_context > 32768:
                    raise PinnedTestUnavailable("screening_workload_invalid: the panel exceeds the worker context limit")
                for spec in prepared:
                    spec["payload"]["return_tokens"] = True
            exact = len(arms) == 2 and policy == "bit_exact"
            if exact:
                for spec in prepared:
                    if spec["payload"].get("temperature") != 0:
                        raise PinnedTestUnavailable("bit_exact requires a sealed greedy workload")
                    spec["payload"]["return_tokens"] = True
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
        test_runs = {}
        executions = {}
        try:
            screening = {
                "screening_stage": screening_stage,
                "screening_context": screening_context,
                "sealed_gpu_launch": True,
            } if screening_stage is not None else {}
            for arm_index, arm in enumerate(arms, start=1):
                log_path = files_dir / f"llama-server-test-{index}-arm-{arm_index}.log"
                if native_x86:
                    with TemporaryDirectory(prefix="lab-runtime-", dir=files_dir.parent) as directory:
                        if pair and arm == pair["base"] and (stock_sha := comparison.get("baseline", {}).get("executable_sha256")):
                            binary = _checked_binary(os.environ.get("FACTORY_LAB_STOCK_BINARY"), stock_sha)
                        else:
                            binary = _native_candidate(release_doc, Path(directory), cuda=cuda,
                                                       pinned_gpu=screening_stage is not None)
                        if screening_stage == "stage2b" and policy != "bit_exact":
                            from jiuwenswarm.factory.bluezone_runtime import engine_libraries
                            from jiuwenswarm.factory.release import digest_of as runtime_digest
                            libraries_sha = runtime_digest(engine_libraries(binary[0]))
                        live, execution = run_native_x86_engine(
                            release_doc, request_id, model_path, [], 0, 99 if cuda else 0, log_path,
                            binaries={None: binary}, pinned_requests=prepared, arm_name=arm, cuda=cuda, gpu=gpu,
                            **screening,
                        )
                        if screening_stage == "stage2b" and policy != "bit_exact":
                            if libraries_sha != runtime_digest(engine_libraries(binary[0])):
                                raise ValueError("Stage 2B runtime libraries changed during screening")
                            execution["libraries_sha256"] = libraries_sha
                else:
                    launch = {"arm_name": arm} if launch_arms else {}
                    live, execution = run_docker_oci_engine(
                        release_doc, request_id, model_path, [], 0, ngl, log_path, pinned_requests=prepared, **launch,
                    )
                if set(live.get("requests", {})) != {request["id"] for request in prepared}:
                    raise RuntimeError("The benchmark did not return the sealed requests")
                if screening_stage is not None:
                    peak = execution.get("peak_memory_bytes")
                    observed_gpu = execution.get("native_gpu") or {}
                    if (execution.get("peak_memory_boundary") != "nvidia_smi_sampled_process_vram"
                            or type(peak) is not int or peak <= 0
                            or observed_gpu.get("device_uuid") != gpu["device_uuid"]
                            or not observed_gpu.get("offloaded_layers") or not execution.get("model_member")):
                        raise RuntimeError("Screening requires observed CUDA offload and positive process VRAM "
                                           "measurements on the pinned GPU")
                    if executions and execution["model_member"] != next(iter(executions.values()))["model_member"]:
                        raise RuntimeError("Screening requires the same admitted model member in both arms")
                for spec in prepared:
                    observations = live["requests"][spec["id"]]
                    if len(observations.get("completions", [])) != spec["repeats"]:
                        raise RuntimeError(f"The benchmark returned the wrong repeat count for {spec['id']!r}")
                    if problem := _decode_threshold_failure(observations, min_decode_tps):
                        failures.append(f"{test_id}/{arm}/{spec['id']}: {problem}")
                test_runs[arm] = live
                executions[arm] = execution
                for field in ("image_id", "pack_dir_mounted", "peak_memory_boundary"):
                    if value := execution.get(field):
                        meta[field] = value
            if exact:
                for spec in prepared:
                    rid = spec["id"]
                    base, candidate = [test_runs[pair[role]]["requests"][rid] for role in ("base", "candidate")]
                    parity = [int(a["token_ids"] == b["token_ids"])
                              for a, b in zip(base["completions"], candidate["completions"], strict=True)]
                    base["bit_exact_parity"] = [1] * len(parity)
                    candidate["bit_exact_parity"] = parity
                    if not all(parity):
                        failures.append(f"{test_id}/{rid}: bit_exact token parity failed")
            runs[test_id] = test_runs
            test_meta.update(status="observed", gate_policy=policy, arms=executions)
            if len(arms) == 1:
                test_meta["execution"] = executions[arms[0]]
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
    request_plans: list[dict] | None = None,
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
    def benchmark(port, alive, _logs, snapshot):
        return benchmark_server(
            port, prompts, n_predict, alive,
            stream=stream, diagnostic_tests=diagnostic_tests, context=context,
            request_plans=request_plans, snapshot_baseline_memory=snapshot,
        )

    live, _, _ = _run_llama_process(cmd, port, log_path, env, benchmark)
    live.update(model=str(model_path), binary=str(llama_bin))
    return live


def _run_llama_process(argv, port, log_path, env, benchmark, *, cuda=False):
    def read_logs():
        return (log_path.read_text(encoding="utf-8", errors="replace"),)

    with log_path.open("wb") as log:
        with subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT, env=env) as process:
            def check_alive():
                if process.poll() is not None:
                    raise RuntimeError(f"llama-server exited early with code {process.returncode}")

            stop = Event()
            sampled_peak = None

            def sample_memory():
                nonlocal sampled_peak
                while not stop.is_set():
                    if (memory := _gpu_process_memory(process.pid)) is not None:
                        sampled_peak = max(memory, sampled_peak or 0)
                    stop.wait(0.25)

            sampler = Thread(target=sample_memory) if cuda else None
            if sampler:
                sampler.start()
            try:
                live = benchmark(port, check_alive, read_logs, lambda: _read_proc_vmhwm(process.pid))
                check_alive()
                if sampler:
                    final_memory = _gpu_process_memory(process.pid)
                    stop.set()
                    sampler.join()
                    peak = sampled_peak
                    if final_memory is not None:
                        peak = max(final_memory, peak or 0)
                else:
                    peak, _ = _read_proc_vmhwm(process.pid)
                return live, process.pid, peak
            finally:
                if sampler:
                    stop.set()
                    sampler.join()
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


def _native_candidate(document, directory, fallback=None, *, cuda=False, pinned_gpu=False):
    from jiuwenswarm.factory.blobstore import BlobStore

    engine = document.get("engine") or {}
    platform = engine.get("platform") or {}
    if platform and (platform.get("os"), platform.get("architecture")) != ("linux", "amd64"):
        raise ValueError("Native x86-64 requires a linux/amd64 release")
    if not cuda and (engine.get("requires") or {}).get("cuda"):
        raise ValueError("Native x86-64 requires a CPU engine")
    executable = engine.get("executable") or {}
    expected = executable.get("sha256")
    if pinned_gpu and (
        (platform.get("os"), platform.get("architecture")) != ("linux", "amd64")
        or not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected)
    ):
        raise ValueError("Native Bluezone GPU execution requires a sealed linux/amd64 executable SHA-256")
    direct = os.environ.get("FACTORY_LAB_NATIVE_BINARY")
    if direct and (not cuda or not engine.get("layers")):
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
                    if path.parent != wanted.parent and not (cuda and path.parent == wanted.parent / "lib"):
                        continue
                    relative = path.relative_to(wanted.parent).as_posix()
                    if relative in files:
                        raise ValueError("Duplicate file in the native runtime directory")
                    files[relative] = member
                if wanted.name not in files:
                    if ".wh." + wanted.name in files or ".wh..wh..opq" in files:
                        break
                    continue
                for name, member in files.items():
                    path = directory / name
                    if member.isfile() and not path.name.startswith(".wh."):
                        path.parent.mkdir(exist_ok=True)
                        with archive.extractfile(member) as source, path.open("xb") as dest:
                            shutil.copyfileobj(source, dest)
                binary = directory / wanted.name
                binary.chmod(0o700)
                return _checked_binary(binary, expected)
        except tarfile.TarError as exc:
            raise ValueError("Could not unpack the sealed native runtime layer") from exc
    raise ValueError("The sealed executable is unavailable. Supply FACTORY_LAB_NATIVE_BINARY for a reference release")


def _native_bluezone_gpu():
    """Verify the worker's selected physical GPU and locally available CUDA runtime."""
    import ctypes

    from jiuwenswarm.factory.gui_wave_isolation import GPU_UUID

    device = os.environ.get("FACTORY_LAB_NATIVE_GPU_DEVICE", "")
    if not GPU_UUID.fullmatch(device):
        raise ValueError("FACTORY_LAB_NATIVE_GPU_DEVICE must pin a single physical NVIDIA GPU UUID")
    library_path = os.environ.get("FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH")
    if not library_path or not Path(library_path).is_absolute():
        raise ValueError("FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH must pin an absolute CUDA library directory")
    library_dir = Path(library_path).resolve(strict=True)
    library = (library_dir / "libcudart.so").resolve(strict=True)
    if library.parent != library_dir or not library.is_file():
        raise ValueError("The pinned CUDA library directory must contain libcudart.so and its target")
    observed = subprocess.check_output([
        "nvidia-smi", "--id", device, "--query-gpu=uuid,compute_cap,driver_version",
        "--format=csv,noheader,nounits",
    ], text=True, timeout=3)
    fields = [field.strip() for field in observed.strip().split(",")]
    if len(fields) != 3 or fields[0] != device or fields[1] != "8.9" or not re.fullmatch(r"\d+(?:\.\d+)+", fields[2]):
        raise ValueError("The configured native Bluezone GPU did not report its pinned UUID, SM89 and driver")
    runtime = ctypes.CDLL(str(library))
    version = ctypes.c_int()
    if runtime.cudaRuntimeGetVersion(ctypes.byref(version)) != 0 or version.value <= 0:
        raise ValueError("Could not verify the configured CUDA runtime version")
    return {
        "device_uuid": device, "compute_capability": fields[1], "driver_version": fields[2],
        "library_dir": str(library_dir), "runtime_library": library.name, "runtime_version_code": version.value,
        "cuda_series": f"{version.value // 1000}.{version.value % 1000 // 10}",
    }


def _prepare_native_gpu(expected_series, *, native_gpu):
    if expected_series is not None and (
        not native_gpu or os.environ.get("FACTORY_LAB_EXECUTION_MODE") != "native_x86_64"
    ):
        raise ValueError("The sealed Bluezone CUDA runtime requires an explicitly configured native_x86_64 GPU worker")
    if not native_gpu:
        return None
    gpu = _native_bluezone_gpu()
    if expected_series is not None and gpu["cuda_series"] != expected_series:
        raise ValueError(f"The sealed Bluezone runtime requires CUDA {expected_series}; worker loaded {gpu['cuda_series']}")
    return gpu


def _legacy_bluezone_gpus():
    """Resolve the operator's PCI-ordered CUDA device selection into physical UUIDs."""
    from jiuwenswarm.factory.gui_wave_isolation import GPU_UUID

    observed = subprocess.check_output([
        "nvidia-smi", "--query-gpu=uuid,pci.bus_id,compute_cap", "--format=csv,noheader,nounits",
    ], text=True, timeout=3)
    inventory = [tuple(field.strip() for field in row.split(",")) for row in observed.splitlines()]
    if not inventory or any(
        len(row) != 3 or not GPU_UUID.fullmatch(row[0])
        or not re.fullmatch(r"[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]", row[1])
        for row in inventory
    ):
        raise ValueError("Could not enumerate physical Bluezone GPUs by PCI address")
    inventory.sort(key=lambda row: int(re.sub(r"[:.]", "", row[1]), 16))
    available = {device: capability for device, _, capability in inventory}
    selection = os.environ.get("CUDA_VISIBLE_DEVICES")
    if selection is None:
        selection = ",".join(device for device, _, _ in inventory[:2])
    devices = []
    for entry in selection.split(","):
        if re.fullmatch(r"0|[1-9][0-9]*", entry) and len(entry) < 10 and int(entry) < len(inventory):
            entry = inventory[int(entry)][0]
        if entry in devices or available.get(entry) != "8.9":
            raise ValueError("CUDA_VISIBLE_DEVICES must select distinct physical Bluezone SM89 GPUs")
        devices.append(entry)
    return {"device_uuids": devices}


def _bluezone_devices(gpu):
    return [gpu["device_uuid"]] if "device_uuid" in gpu else gpu["device_uuids"]


def _bluezone_cuda_environment(env, gpu):
    env["CUDA_VISIBLE_DEVICES"] = ",".join(_bluezone_devices(gpu))
    env["CUDA_DEVICE_ORDER"] = "PCI_BUS_ID"
    for key in ("LD_PRELOAD", "LD_AUDIT", "NVIDIA_VISIBLE_DEVICES"):
        env.pop(key, None)


# A subprocess keeps CUDA in a fresh process with only the leased GPUs visible.
# cudaFree(NULL) initializes a primary context on the selected runtime device.
_CUDA_INITIALIZATION_PROBE = """
import ctypes
import sys

runtime = ctypes.CDLL(sys.argv[1])
count = ctypes.c_int()
status = runtime.cudaGetDeviceCount(ctypes.byref(count))
if status != 0 or count.value != int(sys.argv[2]):
    sys.exit(f"cudaGetDeviceCount returned {status} with {count.value} visible devices")
for device in range(count.value):
    status = runtime.cudaSetDevice(device)
    if status != 0:
        sys.exit(f"cudaSetDevice({device}) returned {status}")
    status = runtime.cudaFree(ctypes.c_void_p())
    if status != 0:
        sys.exit(f"CUDA context initialization on device {device} returned {status}")
"""


def _check_cuda_initialization(gpu):
    env = dict(os.environ)
    _bluezone_cuda_environment(env, gpu)
    if "device_uuid" in gpu:
        library_dir = Path(gpu["library_dir"])
        library = str(library_dir / gpu["runtime_library"])
        env["LD_LIBRARY_PATH"] = str(library_dir)
    else:
        library = "libcudart.so"
        paths = [str(BLUEZONE_CUDA_LIB)] if BLUEZONE_CUDA_LIB.is_dir() else []
        if inherited := os.environ.get("LD_LIBRARY_PATH"):
            paths.append(inherited)
        env["LD_LIBRARY_PATH"] = os.pathsep.join(paths)
    result = subprocess.run(
        [sys.executable, "-I", "-c", _CUDA_INITIALIZATION_PROBE, library, str(len(_bluezone_devices(gpu)))],
        env=env, capture_output=True, text=True, timeout=5,
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()
        raise ValueError(f"CUDA initialization failed: {detail[-1] if detail else result.returncode}")


@contextmanager
def _bluezone_execution(expected_series, *, stage1, preflight=False):
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    if stage1 or expected_series is not None or "FACTORY_LAB_NATIVE_GPU_DEVICE" in os.environ:
        gpu = _prepare_native_gpu(expected_series, native_gpu=True)
    else:
        gpu = _legacy_bluezone_gpus()
    with gpu_locks(_bluezone_devices(gpu)):
        if preflight:
            _check_cuda_initialization(gpu)
        yield gpu


def prepare_native_pair(document, baseline_image=None, *, directory, native_gpu=False, gpu=None):
    expected_series = ((document.get("engine") or {}).get("requires") or {}).get("native_cuda_series")
    if gpu is None:
        gpu = _prepare_native_gpu(expected_series, native_gpu=native_gpu)
    binaries = {}
    if baseline_image is not None:
        stock = os.environ.get("FACTORY_LAB_STOCK_BINARY")
        if not stock:
            raise ValueError("Paired native verification requires FACTORY_LAB_STOCK_BINARY")
        binaries[baseline_image] = _checked_binary(stock, baseline_image.removeprefix("sha256:"))
    candidate = _native_candidate(document, directory, cuda=native_gpu, pinned_gpu=native_gpu)
    if baseline_image is not None and binaries[baseline_image][1] == candidate[1]:
        raise ValueError("Stock and candidate must identify distinct native executables")
    binaries[None] = candidate
    return partial(run_native_x86_engine, binaries=binaries, gpu=gpu, sealed_gpu_launch=native_gpu)


def run_native_x86_engine(document, request_id, model_path, prompts, n_predict, ngl, log_path, *,
                          binaries, arm_name=None, env_override=None, pinned_image=None, benchmark=None,
                          warmed_context=None, pinned_requests=None, stream=False,
                          diagnostic_tests=None, context=2048, request_plans=None, cuda=False, gpu=None,
                          sealed_gpu_launch=False, screening_stage=None, screening_context=None,
                          profile_spec=None):
    cuda = cuda or gpu is not None
    if cuda and gpu is None:
        raise ValueError("Native Bluezone CUDA execution requires a physical GPU selection")
    pinned_gpu = gpu is not None and "device_uuid" in gpu
    port = free_port()
    arms = (document.get("launch") or {}).get("arms") or {}
    arm_name = arm_name or ("candidate" if "candidate" in arms else next(iter(arms), None))
    if arms.get(arm_name, {}).get("limits"):
        raise ValueError("Native x86-64 launch does not support container resource limits")
    _, env_flags, args, meta = _resolve_launch_spec(
        document, model_path, ngl, port, arm_name=arm_name, env_override=env_override,
        warmed_context=warmed_context, native=True, native_cuda=cuda, pinned_gpu=sealed_gpu_launch,
        screening_context=screening_context)
    binary, sha = _checked_binary(*binaries.get(pinned_image, binaries[None]))
    env = {key: value for key, value in os.environ.items()
           if not key.startswith("LLAMA_ARG_") and key != "FACTORY_LAB_STOCK_WARMED_CACHE"}
    env.update(flag.split("=", 1) for flag in env_flags[1::2])
    env["LD_LIBRARY_PATH"] = str(binary.parent)
    gpu_evidence = {}
    if pinned_gpu:
        library_paths = [gpu["library_dir"], str(binary.parent)]
        if (binary.parent / "lib").is_dir():
            library_paths.append(str(binary.parent / "lib"))
        env["LD_LIBRARY_PATH"] = os.pathsep.join(library_paths)
        gpu_evidence = dict(gpu)
    elif cuda:
        lib_paths = [binary.parent, binary.parent / "lib", BLUEZONE_CUDA_LIB]
        env["LD_LIBRARY_PATH"] = os.pathsep.join([str(path) for path in lib_paths if path.is_dir()] +
                                                 ([inherited] if (inherited := os.environ.get("LD_LIBRARY_PATH")) else []))
    if cuda:
        _bluezone_cuda_environment(env, gpu)
        for key in ("LLAMA_ARG_N_GPU_LAYERS", "LLAMA_ARG_HOST", "LLAMA_ARG_PORT", *NATIVE_MODEL_ENV_OVERRIDES):
            env.pop(key, None)
        meta["cuda_visible_devices"] = env["CUDA_VISIBLE_DEVICES"]
    if profile_spec is not None:
        from jiuwenswarm.factory.kernel_profile import collect
        return collect(profile_spec["context"], profile_spec["tier"], [str(binary), *args], env,
                       f"http://127.0.0.1:{port}", pinned_requests[0]["payload"], profile_spec["expected"],
                       workspace=log_path.parent)
    launched = time.monotonic()

    def measure(port, alive, logs, snapshot):
        if pinned_gpu:
            await_server(port, alive)
            loaded = re.search(r"\boffloaded\s+(\d+)/(\d+)\s+layers to GPU\b", "\n".join(logs()))
            if loaded is None or not 0 < int(loaded[1]) <= int(loaded[2]):
                raise ValueError("Native Bluezone inference did not confirm positive CUDA layer offload")
            gpu_evidence["offloaded_layers"] = int(loaded[1])
        if benchmark is not None:
            return benchmark(port, alive, logs)
        if pinned_requests is not None:
            return _benchmark_pinned_server(port, pinned_requests, alive, launched,
                                            screening_stage=screening_stage)
        return benchmark_server(
            port, prompts, n_predict, alive,
            stream=stream, diagnostic_tests=diagnostic_tests, context=context,
            request_plans=request_plans, snapshot_baseline_memory=snapshot,
        )

    if warmed_context is None:
        live, pid, peak = _run_llama_process([str(binary), *args], port, log_path, env, measure, cuda=cuda)
    else:
        # Pinned llama-server enables all slot actions, including erase, only with a save directory.
        with TemporaryDirectory(prefix=".slot-cache-", dir=log_path.parent) as directory:
            args.extend(["--slot-save-path", directory])
            live, pid, peak = _run_llama_process([str(binary), *args], port, log_path, env, measure, cuda=cuda)
    if cuda:
        live.pop("peak_memory", None)
        live["peak_memory_boundary"] = "nvidia_smi_sampled_process_vram" if peak is not None else "unavailable"
        if peak is not None:
            live["peak_memory"] = [peak]
    elif "peak_memory_boundary" in live:
        peak = next(iter(live.get("peak_memory", [])), None)
    elif peak is not None:
        live["peak_memory"] = [peak]
    return live, dict(meta, execution_mode="native_bluezone_cuda" if cuda else "native_x86_64",
                      executable_sha256=sha, pid=pid, port=port,
                      teardown="reaped", peak_memory_bytes=peak,
                      peak_memory_boundary=live.get("peak_memory_boundary",
                                                    "process_rss_hwm" if peak is not None else "unavailable"),
                      **({"native_gpu": gpu_evidence} if gpu_evidence else {}))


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


def _compiled_metric_samples(metric: str, data: dict) -> list:
    alias = {"decode_rate": "decode_tokens_per_second", "prefill_rate": "prefill_tokens_per_second",
             "ttft_ms": "client_ttft_ms"}.get(metric, metric)
    return data.get(alias) or []


def _is_compiled_delivery(package):
    return bool((package.get("origin") or {}).get("v2_request_id")
                or "factory.lab-package-v2" in ((package.get("lab_task") or {}).get("extensions") or {}))


def _is_bluezone_ifbench_import(package, extensions):
    if PAIRED_VERIFICATION_EXTENSION in extensions:
        return False
    if extensions.get("factory.sol-execbench") is not None:
        raise ValueError("Live SOL-ExecBench does not use the Bluezone GPU lease")
    if _is_compiled_delivery(package):
        return False
    ifbench = extensions.get("factory.ifbench")
    if not isinstance(ifbench, dict):
        return False
    if ifbench.get("bundle"):
        return True
    if ifbench.get("config"):
        raise ValueError("Live IFBench config does not use the Bluezone GPU lease")
    return False


def preflight(package_path: Path) -> int:
    from jiuwenswarm.factory.lab_agent import lab_profile
    from jiuwenswarm.factory.lab_source_models import SourceModelError, native_source_subject, resolve_source_model

    try:
        package = json.loads(package_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("Could not read the Lab package for preflight", file=sys.stderr)
        return 2
    extensions = package["contract"]["document"].get("extensions") or {}
    stage1 = PAIRED_VERIFICATION_EXTENSION in extensions
    screening = _is_compiled_delivery(package) and _screening_stage(package) is not None
    target_profile = os.environ.get("FACTORY_LAB_PROFILE") or lab_profile(package)
    release_doc = (package.get("release") or {}).get("document") or {}
    expected_series = ((release_doc.get("engine") or {}).get("requires") or {}).get("native_cuda_series")
    if target_profile == "bluezone-sm89" or stage1:
        try:
            if target_profile == "bluezone-sm89":
                if _is_bluezone_ifbench_import(package, extensions):
                    return 0
                # Check the same physical devices and lease set as the runtime command.
                with _bluezone_execution(expected_series, stage1=stage1 or screening, preflight=True):
                    pass
            else:
                _prepare_native_gpu(expected_series, native_gpu=False)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            print(f"native_gpu_not_ready: {exc}")
            return 3
        if stage1:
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
    from jiuwenswarm.factory.lab_agent import lab_profile

    package = json.loads(pkg_path.read_text(encoding="utf-8"))
    target_profile = os.environ.get("FACTORY_LAB_PROFILE") or lab_profile(package) or "spark-gb10"
    extensions = package["contract"]["document"].get("extensions") or {}
    if target_profile == "bluezone-sm89" and not _is_bluezone_ifbench_import(package, extensions):
        release_doc = (package.get("release") or {}).get("document") or {}
        expected_series = ((release_doc.get("engine") or {}).get("requires") or {}).get("native_cuda_series")
        stage1 = PAIRED_VERIFICATION_EXTENSION in extensions
        screening = _is_compiled_delivery(package) and _screening_stage(package) is not None
        with _bluezone_execution(expected_series, stage1=stage1 or screening) as gpu:
            return _run_package(package, pkg_path, out_dir, payloads_path, target_profile, gpu=gpu)
    return _run_package(package, pkg_path, out_dir, payloads_path, target_profile)


def _profile_package(package, request_id, out_dir, gpu):
    """Only an independently sealed diagnostic may re-use an admitted native image."""
    from jiuwenswarm.factory import kernel_delivery, kernel_profile as kp

    spec, pin = kernel_delivery.validate_child(package)
    document = package["release"]["document"]
    admitted = json.loads(Path(os.environ["FACTORY_LAB_RELEASE"]).read_text(encoding="utf-8"))
    if (admitted["document"] != document or admitted["digest"] != package["release"]["digest"]
            or not document["engine"].get("manifest") or not gpu
            or list(_bluezone_devices(gpu)) != [spec["context"]["gpu_uuid"]]):
        raise ValueError("Diagnostic requires the original GPU and admitted release")
    prepared = _compiled_test_requests(package["contract"]["document"], document, pin, kp.file_digest(__file__))
    with TemporaryDirectory(prefix="profile-runtime-", dir=out_dir) as directory:
        root = Path(directory)
        binary = _native_candidate(document, root, cuda=True)
        doc = run_native_x86_engine(
            document, request_id, None, [], 0, 99, root / "profile.log", binaries={None: binary},
            arm_name=spec["arm"], pinned_requests=prepared, cuda=True, gpu=gpu, profile_spec=spec,
        )
    note = f"GPU diagnostics only. Timing {doc['tier3a']['status']}, counters {doc['tier3b']['status']}."
    report = dict(kernel_delivery.report_fields(spec, doc), summary=note,
                  setup={"profile": "bluezone-sm89", "runner": "spark_command_adapter.py"},
                  limits=[], sections={"profiling": note})
    tmp = out_dir / ".kernel-profile.tmp"
    tmp.write_text(json.dumps(doc, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(out_dir / "files" / kp.FILE)
    (out_dir / "report.json").write_text(json.dumps(report) + "\n", encoding="utf-8")
    return 0


def _run_package(package, pkg_path, out_dir, payloads_path, target_profile, *, gpu=None):
    from jiuwenswarm.factory.targets import uses_native_x86

    files_dir = out_dir / "files"
    files_dir.mkdir(parents=True, exist_ok=True)
    contract_doc = package["contract"]["document"]
    lab_task = package["lab_task"]
    extensions = contract_doc.get("extensions") or {}
    engine = ((package.get("release") or {}).get("document") or {}).get("engine")
    native_x86 = uses_native_x86(target_profile, engine)
    bluezone = target_profile == "bluezone-sm89"
    native_cuda_required = ((engine or {}).get("requires") or {}).get("native_cuda_series") is not None
    compiled_delivery = _is_compiled_delivery(package)
    screening_stage = _screening_stage(package) if compiled_delivery else None

    if PAIRED_VERIFICATION_EXTENSION in extensions:
        from deploy.lab_agent.activation_parity_prefix import run

        with TemporaryDirectory(prefix="lab-runtime-", dir=out_dir) as directory:
            prepare = partial(
                prepare_native_pair, directory=Path(directory), native_gpu=bluezone, gpu=gpu,
            ) if native_x86 or native_cuda_required else None
            run(package, pkg_path.parent.name, out_dir, await_server, run_docker_oci_engine, ensure_oci_image_loaded,
                prepare_native=prepare)
        return 0
    if native_cuda_required and (not bluezone or screening_stage is None):
        raise ValueError("The sealed Bluezone CUDA runtime requires a Stage 1 or screening performance contract")
    if "factory.kernel-profile" in lab_task.get("extensions", {}):
        if not (compiled_delivery and bluezone and native_x86) or native_cuda_required:
            raise ValueError("Unsupported diagnostic target")
        return _profile_package(package, pkg_path.parent.name, out_dir, gpu)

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
            profile_set_name=ifb_ext.get("profile_set"),
        )
        return 0

    loop_ext = extensions.get("factory.lab-loop") if isinstance(extensions.get("factory.lab-loop"), dict) else {}
    llama_bin = Path(loop_ext.get("llama_server") or os.environ.get("FACTORY_LAB_STOCK_LLAMA_SERVER")
                     or "~/llama.cpp/build/bin/llama-server").expanduser()
    model_name = None
    request_plans = [] if compiled_delivery else _resolve_request_plans(contract_doc, lab_task, loop_ext)
    if compiled_delivery:
        n_predict = 0
    else:
        n_predict = int(request_plans[0]["n_predict"]) if request_plans else _resolve_n_predict_default(contract_doc, loop_ext)
    ngl = int(loop_ext.get("ngl", 99))
    context = int(loop_ext.get("context", 2048)) if not isinstance(loop_ext.get("context"), bool) and isinstance(loop_ext.get("context", 2048), (int, str)) and str(loop_ext.get("context", 2048)).lstrip("-").isdigit() else 2048
    stream = any(bool(p.get("stream")) for p in request_plans)
    min_decode_tps = loop_ext.get("min_decode_tps")
    simulate_failure = not compiled_delivery and bool(loop_ext.get("simulate_failure", False))
    prompts = [] if compiled_delivery else ([p for plan in request_plans for p in plan["prompts"]] or list(_DEFAULT_PROMPTS))
    diagnostic_tests = [] if compiled_delivery else _normalize_diagnostic_specs(loop_ext)
    server_diagnostics = [d for d in diagnostic_tests if d["id"] != "nsys_profile"]
    nsys_spec = next((d for d in diagnostic_tests if d["id"] == "nsys_profile"), None)
    want_nsys = nsys_spec is not None

    release_env = os.environ.get("FACTORY_LAB_RELEASE")
    release_wrapper = json.loads(Path(release_env).read_text(encoding="utf-8")) if release_env and Path(release_env).is_file() else None
    release_doc = (release_wrapper or {}).get("document")
    has_oci_engine = bool(release_doc and isinstance(release_doc.get("engine"), dict) and release_doc["engine"].get("manifest"))
    request_id = pkg_path.parent.name

    started_at = utc_now()
    pre_gpu = {"status": "unavailable", "reason": "CPU execution"} if native_x86 and not bluezone else gpu_telemetry()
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
    compiled_runs, compiled_skips = {}, {}

    builds = {}
    payloads = json.loads(payloads_path.read_text()) if payloads_path else {}
    source = {name: row for name, row in payloads.items() if row.get("format") == "source-bundle"}
    declared_source = any((row.get("payload") or {}).get("format") == "source-bundle"
                          for row in (package.get("subjects") or {}).values())
    native_source = bool(source or declared_source) and not has_oci_engine and not compiled_delivery
    model_path: Path | None = None
    if not native_source:
        model_path = Path(loop_ext.get("model_path") or os.environ.get("FACTORY_LAB_STOCK_MODEL")
                          or "~/ifbench/models/qwen2.5-1.5b-instruct/qwen2.5-1.5b-instruct-q8_0.gguf").expanduser()
        if not (has_oci_engine and release_doc.get("pack") is not None):
            model_name = model_path.name
    smoke_ran = False
    if compiled_delivery:
        compiled_runs, compiled_skips, failure_reasons, exec_meta = _evaluate_compiled_tests(
            package, release_doc, request_id, model_path, ngl, files_dir, min_decode_tps,
            native_x86=native_x86, cuda=bluezone, gpu=gpu,
        )
        exec_meta["release_digest"] = (release_wrapper or {}).get("digest")
        model_name = exec_meta.get("pack_dir_mounted")
        live_data = {"compiled_tests": {test: next(iter(arms.values())) if len(arms) == 1 else {"arms": arms}
                                       for test, arms in compiled_runs.items()}}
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
            if gpu is not None:
                _bluezone_cuda_environment(env, gpu)
            active_llama_bin = app / "llama-server"
            active_model_path = model.path
            active_extra = model.launch_args
            active_env = env
            live_data = run_local_llama_server(
                model.path,
                active_llama_bin,
                prompts,
                n_predict,
                0 if native_x86 else ngl,
                server_log,
                context=context,
                extra=model.launch_args,
                env=env,
                stream=stream,
                diagnostic_tests=server_diagnostics,
                request_plans=request_plans,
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
            if native_x86:
                with TemporaryDirectory(prefix="lab-runtime-", dir=out_dir) as directory:
                    document = release_doc or {}
                    fallback = os.environ.get("FACTORY_LAB_STOCK_BINARY") or llama_bin
                    binary = _native_candidate(document, Path(directory), fallback, cuda=bluezone)
                    live_data, exec_meta = run_native_x86_engine(
                        document, request_id, model_path, prompts, n_predict, 99 if bluezone else 0, server_log,
                        binaries={None: binary}, cuda=bluezone, gpu=gpu,
                        stream=stream, diagnostic_tests=server_diagnostics, context=context,
                        request_plans=request_plans)
                    if release_wrapper:
                        exec_meta["release_digest"] = release_wrapper.get("digest")
                    model_name = exec_meta.get("pack_dir_mounted") or model_name
            elif has_oci_engine:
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
                    request_plans=request_plans,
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
                    request_plans=request_plans,
                )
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

    diagnostics_results: dict[str, dict] = dict(live_data.get("diagnostics") or {})
    if want_nsys and nsys_spec is not None and not simulate_failure and not failure_reasons:
        try:
            nsys_params = nsys_spec.get("params") if isinstance(nsys_spec.get("params"), dict) else {}
            nsys_n_predict = max(1, min(int(nsys_params.get("n_predict", 16)), 256))
            nsys_prompt = str(nsys_params.get("prompt") or prompts[0])
            nsys_stream = bool(nsys_params["stream"]) if "stream" in nsys_params else stream
            diagnostics_results["nsys_profile"] = _run_nsys_profile_diagnostic(
                llama_bin=active_llama_bin,
                model_path=active_model_path,
                prompt=nsys_prompt,
                n_predict=nsys_n_predict,
                ngl=ngl,
                context=context,
                extra=active_extra,
                env=active_env,
                files_dir=files_dir,
                stream=nsys_stream,
            )
        except Exception as exc:
            diagnostics_results["nsys_profile"] = {
                "id": "nsys_profile", "status": "failed", "reason": str(exc), "metrics": {},
            }
    if diagnostics_results:
        live_data["diagnostics"] = diagnostics_results

    post_gpu = pre_gpu if native_x86 and not bluezone else gpu_telemetry()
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
        "p99_tail_latency_ms": "ms",
        "bit_exact_parity": "ratio",
        "peak_memory": "bytes",
        "load_seconds": "s",
    }
    peak_boundary = exec_meta.get("peak_memory_boundary") or live_data.get("peak_memory_boundary") or "container_cgroup_memory_peak"
    peak_source = {
        "container_cgroup_memory_peak": "container_cgroup_v2",
        "container_cgroup_memory_current": "container_cgroup_v2",
        "container_cgroup_docker_stats": "docker_stats",
        "host_process_vmhwm": "proc_status_vmhwm",
        "process_rss_hwm": "proc_status_vmhwm",
    }.get(peak_boundary)
    def _ttft_semantics_for(sources: list[str], req_stream: bool) -> dict:
        if sources and all(s == "client_stream_first_token" for s in sources):
            return {
                "unified_term": "ttft",
                "unit": "ms",
                "timing_source": "client_stream_first_token",
                "boundary": "client_request_to_first_token",
                "memory_pool": None,
            }
        if sources and all(s == "server_timings.prompt_ms" for s in sources):
            return {
                "unified_term": "ttft",
                "unit": "ms",
                "timing_source": "server_timings.prompt_ms",
                "boundary": "server_prompt_eval_ms",
                "memory_pool": None,
            }
        if sources and all(s == "client_whole_request_fallback" for s in sources):
            return {
                "unified_term": "whole_request_latency",
                "unit": "ms",
                "timing_source": "client_whole_request_fallback",
                "boundary": "client_whole_request_elapsed_ms",
                "memory_pool": None,
            }
        if sources:
            return {
                "unified_term": "whole_request_latency",
                "unit": "ms",
                "timing_source": "mixed_server_prompt_and_client_whole_request",
                "boundary": "mixed_server_prompt_and_client_whole_request_ms",
                "memory_pool": None,
            }
        return {
            "unified_term": "ttft",
            "unit": "ms",
            "timing_source": "client_stream_first_token" if req_stream else None,
            "boundary": "client_request_to_first_token" if req_stream else "server_prompt_eval_ms",
            "memory_pool": None,
        }

    ttft_sem_global = _ttft_semantics_for(live_data.get("ttft_sources") or [], stream)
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
        "ttft_ms": ttft_sem_global,
        **STREAMING_MEASUREMENT_SEMANTICS,
        "p99_tail_latency_ms": {
            "unified_term": "p99_tail_latency",
            "unit": "ms",
            "timing_source": ttft_sem_global.get("timing_source"),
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
            "load_seconds": {"unit": "s", "timing_source": "client_request_wall_clock",
                             "boundary": "container_launch_to_server_ready"},
        })
    if screening_stage is not None:
        client_decode = {
            **measurement_semantics["decode_tokens_per_second"],
            "timing_source": "client_stream_token_arrival",
            "boundary": "client_first_to_last_output_token",
        }
        measurement_semantics.update(decode_tokens_per_second=client_decode, decode_rate=client_decode)

    by_request_live = live_data.get("by_request") if isinstance(live_data.get("by_request"), dict) else {}
    plan_by_id = {str(p["request_id"]): p for p in request_plans if p.get("request_id") is not None}

    def _bucket_for_request(req_id: str | None) -> tuple[dict, bool]:
        if req_id is not None and str(req_id) in by_request_live:
            b = by_request_live[str(req_id)]
            return b, bool(b.get("stream", False))
        if req_id is not None and str(req_id) in plan_by_id:
            return {}, bool(plan_by_id[str(req_id)].get("stream", False))
        return live_data, stream

    workload_tool = ((contract_doc.get("workload") or {}).get("tool")) or ""
    measurement_records = []
    emitted_timing_sources: set[tuple[str, str, str | None, str | None]] = set()
    primary_arm = "candidate"
    native_checks_skipped = native_source and not smoke_ran
    check_verdict = "not_run" if native_checks_skipped else ("fail" if failure_reasons else "pass")

    from deploy.lab_agent.sol_lab import is_sol_test
    for test in lab_task.get("tests", []):
        if is_sol_test(test):
            continue
        test_id = test["id"]
        arms = test.get("arms") or ["candidate"]
        if arms:
            primary_arm = arms[0]
        requests = test.get("requests") or [None]
        if compiled_delivery and "check" in test and test_id not in compiled_skips:
            not_run.append({"test_id": test_id, "reason": f"unsupported_check: no runner is bound to {test['check']!r}"})
        if "check" in test and not compiled_delivery:
            verdict = check_verdict
            if test["check"] != "smoke":
                verdict = "not_run"
                not_run.append({"test_id": test_id, "reason":
                                f"The native Spark inference adapter does not implement check {test['check']}"})
            for arm in arms:
                checks.append({
                    "test_id": test_id,
                    "check": test["check"],
                    "arm": arm,
                    "verdict": verdict,
                })
        for metric in dict.fromkeys(test.get("measure", [])):
            metric_requests = [None] if compiled_delivery and metric in {"peak_memory", "load_seconds"} else requests
            m_info = metrics_cfg.get(metric) if isinstance(metrics_cfg, dict) else None
            unit = (m_info.get("unit") if isinstance(m_info, dict) else None) or default_units.get(metric, "unit")
            for arm in arms:
                for req_id in metric_requests:
                    sem = measurement_semantics.get(metric) or {}
                    incomplete = False
                    if compiled_delivery:
                        test_run = compiled_runs.get(test_id, {}).get(arm, {})
                        if metric in {"peak_memory", "load_seconds"}:
                            case_data = test_run
                        else:
                            case_data = (test_run.get("requests") or {}).get(req_id) or {}
                        samples = _compiled_metric_samples(metric, case_data)
                        incomplete = bool(case_data) and req_id is not None and len(samples) != test["repeats"]
                        if metric == "peak_memory":
                            execution = exec_meta["compiled_tests"].get(test_id, {}).get("arms", {}).get(arm, {})
                            boundary = execution.get("peak_memory_boundary")
                            source = {"container_cgroup_memory_peak": "container_cgroup_v2",
                                      "container_cgroup_memory_current": "container_cgroup_v2",
                                      "container_cgroup_docker_stats": "docker_stats",
                                      "nvidia_smi_sampled_process_vram": "nvidia_smi"}.get(boundary)
                            sem = {**sem, "timing_source": source, "boundary": boundary,
                                   "memory_pool": "vram" if source == "nvidia_smi" else None}
                    else:
                        req_bucket, req_stream = _bucket_for_request(req_id)
                        if metric == "peak_memory":
                            samples = live_data.get("peak_memory") or []
                        elif metric == "p99_tail_latency_ms":
                            samples = req_bucket.get(metric) or req_bucket.get("ttft_ms") or []
                        else:
                            samples = req_bucket.get(metric) or (
                                req_bucket.get("decode_tokens_per_second") if metric == "decode_rate" else []
                            )
                        if metric == "ttft_ms":
                            sem = _ttft_semantics_for(req_bucket.get("ttft_sources") or [], req_stream)
                        elif metric == "p99_tail_latency_ms":
                            sem = {**sem, "timing_source": _ttft_semantics_for(
                                req_bucket.get("ttft_sources") or [], req_stream
                            ).get("timing_source")}
                    unified_metric = sem.get("unified_term") or metric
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
                    aggregation = "max" if metric == "peak_memory" else ("single" if len(samples) == 1 else "median")
                    val = int(max(samples)) if metric == "peak_memory" else round(float(statistics.median(samples)), 4)
                    if metric == "p99_tail_latency_ms":
                        aggregation = "p99"
                        ordered_samples = sorted(float(x) for x in samples)
                        p99_idx = max(0, min(len(ordered_samples) - 1, int(round(0.99 * (len(ordered_samples) - 1)))))
                        val = round(ordered_samples[p99_idx], 4)
                    rounded_samples = [int(x) if metric == "peak_memory" else round(float(x), 4) for x in samples]
                    if compiled_delivery and metric in {"decode_tokens_per_second", "client_ttft_ms"}:
                        # RSI checks the reported median against the exact published samples.
                        aggregation = "median"
                        middle = len(rounded_samples) // 2
                        ordered = sorted(rounded_samples)
                        val = ordered[middle] if len(ordered) % 2 else ordered[middle - 1] / 2 + ordered[middle] / 2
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
        # per-request measurements in measurement-record.json (and SQLite index) even when lab_task only asks for ttft_ms.
        if test.get("measure") and not simulate_failure and live_data.get("completions"):
            for arm in arms:
                for req_id in requests:
                    req_bucket, req_stream = _bucket_for_request(req_id)
                    wl = f"{workload_tool}:{req_id}" if workload_tool and req_id else (req_id or workload_tool or None)
                    companion_metrics = [
                        ("client_ttft_ms", req_bucket.get("client_ttft_ms") or []),
                        ("total_request_duration_ms", req_bucket.get("total_request_duration_ms") or []),
                        ("server_prompt_eval_ms", req_bucket.get("server_prompt_eval_ms") or []),
                    ]
                    for comp_metric, comp_samples in companion_metrics:
                        if comp_metric == "client_ttft_ms" and not req_stream:
                            continue
                        if not comp_samples:
                            continue
                        sem = measurement_semantics[comp_metric]
                        key = (test_id, arm, wl, sem.get("timing_source"))
                        if key in emitted_timing_sources:
                            continue
                        emitted_timing_sources.add(key)
                        comp_agg = "single" if len(comp_samples) == 1 else "median"
                        comp_val = round(float(statistics.median(comp_samples)), 4)
                        comp_rounded = [round(float(x), 4) for x in comp_samples]
                        pointer = (
                            f"/files/summary.json#/live/by_request/{req_id}/{comp_metric}"
                            if req_id is not None and str(req_id) in by_request_live
                            else f"/files/summary.json#/live/{comp_metric}"
                        )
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
                            "report_pointer": pointer,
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
            # A probe can retain some observed timings and still lack another required value.
            if diag_entry.get("status") != "completed":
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

        diagnostics_document = {
            "schema": "factory.lab-diagnostics/1",
            "requested": [d["id"] for d in diagnostic_tests],
            "diagnostics": diagnostics_results,
        }
        if "diagnostic_source" in loop_ext:
            diagnostics_document["source"] = loop_ext["diagnostic_source"]
        (files_dir / "diagnostics.json").write_text(
            json.dumps(diagnostics_document, indent=2) + "\n", encoding="utf-8",
        )

    sol_summary = ""
    sol_spec = extensions.get("factory.sol-execbench")
    if sol_spec is not None:
        from deploy.lab_agent.sol_lab import execute as execute_sol
        sol = execute_sol(sol_spec, out_dir / "sol-execbench", files_dir, lab_task)
        results.extend(sol["results"])
        checks.extend(sol["checks"])
        not_run.extend(sol["not_run"])
        measurement_records.extend(sol["measurements"])
        limits.extend(sol["limits"])
        if sol["failed"]:
            failure_reasons.append(sol["result"].get("reason") or "SOL-ExecBench correctness/evaluation failed")
        sol_summary = ", " + sol["summary"]
        post_gpu, ended_at = gpu_telemetry(), utc_now()

    outcome = "failed" if failure_reasons else ("partial" if not_run else "completed")
    mode_label = exec_meta.get("execution_mode", "local_llama_server")
    peak_val = exec_meta.get("peak_memory_bytes") or (live_data["peak_memory"][0] if live_data.get("peak_memory") else None)
    peak_str = f", peak_memory={peak_val} B ({peak_boundary})" if peak_val else ""
    decode_samples = live_data.get("decode_tokens_per_second") or []
    decode_summary = f"{statistics.median(decode_samples):.2f} tok/s" if decode_samples else "unavailable"
    ttft_samples = live_data.get("client_ttft_ms" if stream else "ttft_ms") or []
    ttft_summary = f"{statistics.median(ttft_samples):.2f} ms" if ttft_samples else "unavailable"
    diag_pairs = ",".join(f"{k}:{v.get('status')}" for k, v in diagnostics_results.items())
    diag_suffix = f", diagnostics={diag_pairs}" if diag_pairs else ""
    completion = "partially completed" if outcome == "partial" else "completed"
    if failure_reasons:
        summary_text = f"FAILED ({mode_label}): " + "; ".join(failure_reasons)
    elif compiled_delivery:
        summary_text = (f"{target_profile} ran {len(compiled_runs)} of {len(lab_task.get('tests', []))} sealed tests on "
                        f"{socket.gethostname()}. See per-test evidence for the measured or unavailable results.")
    else:
        summary_text = (f"Live {target_profile} {mode_label} run {completion} on {socket.gethostname()}: "
                        f"decode={decode_summary}, {'client_ttft' if stream else 'ttft'}={ttft_summary}{peak_str}{diag_suffix}")

    summary_text += sol_summary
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
            "setup": (f"host={socket.gethostname()}, physical_device_id={phys_device_id}, mode={mode_label}, "
                      f"profile={target_profile}, model={model_name if model_name is not None else 'unobserved'}, ngl={ngl}"
                      + ("" if compiled_delivery else f", n_predict={n_predict}, stream={stream}")),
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
