"""One-slot, sequential prompt retention experiment using exact token IDs."""
import hashlib
import json
import math
from pathlib import Path
import time

from .compact_workloads import _tokenize_prompt
from .engine import _post, stream_completion
from .telemetry import get_json


FIXTURE = "ifbench.cache-retention/1"
CASES = ("unrelated", "immediate", "paused", "pressure", "rewrite")
FACT = "\nThe access number is seven.\nWrite only the digit for the access number.\nAnswer:"
QUESTION = "\nRepeat the access number using one digit.\nAnswer:"
EXPECTED = "7"


def settings(cfg):
    """Resolve the complete bounded schedule before starting the engine."""
    opts = {"prefix_tokens": 512, "pause_s": 12, "pressure_requests": 2, "max_tokens": 2}
    supplied = cfg.get("cache_retention", {})
    if supplied.keys() - opts.keys():
        raise ValueError("Unknown cache_retention setting")
    opts.update(supplied)
    for key, low, high in (("prefix_tokens", 128, 8192), ("pressure_requests", 1, 8), ("max_tokens", 1, 32)):
        if type(opts[key]) is not int or not low <= opts[key] <= high:
            raise ValueError(f"cache_retention.{key} must be an integer in [{low}, {high}]")
    pause = opts["pause_s"]
    if type(pause) not in (int, float) or not 0.1 <= pause <= 300:
        raise ValueError("cache_retention.pause_s must be in [0.1, 300]")
    if not cfg["checkpoint"].get("hash", True):
        raise ValueError("cache_retention requires a hashed checkpoint")
    generation = cfg["generation"]
    if generation.get("temperature") != 0 or type(generation.get("seed")) is not int:
        raise ValueError("cache_retention requires temperature = 0 and an integer seed")
    if generation.keys() - {"temperature", "seed"}:
        raise ValueError("cache_retention accepts only temperature and seed in generation")
    return dict(opts, fixture=FIXTURE, model=cfg["server"]["model"], slot=0,
                tokenizer="engine /tokenize", template="raw completion token IDs",
                warmup_requests=1, reset="cache_prompt=false on every prime",
                stop=["\n", "."], expected=EXPECTED, timeout_s=120, gap_tolerance_s=0.05)


def _digest(value):
    return hashlib.sha256(json.dumps(value, separators=(",", ":")).encode()).hexdigest()


def _prompts(base, opts):
    """Only the first segment may include BOS. The appended IDs are identical for every arm."""
    def encode(text, special=False):
        with _post(base + "/tokenize", {"content": text, "add_special": special}, opts["timeout_s"]) as response:
            ids = json.load(response)["tokens"]
        if not isinstance(ids, list) or not ids or any(type(i) is not int or i < 0 for i in ids):
            raise ValueError("Invalid token IDs from /tokenize")
        return ids

    fact, question = encode(FACT), encode(QUESTION)
    length = opts["prefix_tokens"] - len(fact)
    if length < 1:
        raise ValueError("Prefix is too short for the fixture")

    def history(seed):
        return _tokenize_prompt(base, seed, length, opts["timeout_s"]) + fact

    prime = history("Orchards grow beside the river.")
    control = history("Maps show railway stations and roads.") + question
    summary = encode("Summary." + FACT, True)
    pressure = [history(f"{i} cargo ships crossed the ocean.") for i in range(opts["pressure_requests"])]
    if len(summary) >= len(prime) or any(ids[:length] == prime[:length] for ids in [control, *pressure]):
        raise ValueError("Tokenizer did not produce distinct matched controls and a shorter rewrite")
    return {"warmup": summary, "prime": prime, "unrelated": control,
            "followup": prime + question, "rewrite": summary + question, "traffic": pressure}


def _cached(response, length):
    """Only prefill hits count. Slot occupancy after generation includes new output."""
    usage = response.get("usage") or {}
    timings = response.get("timings") or {}
    details = usage.get("prompt_tokens_details") or {}
    if not isinstance(details, dict):
        raise ValueError("Invalid prompt token details")
    counts = [n for n in (details.get("cached_tokens"), timings.get("cache_n")) if n is not None]
    if not counts:
        return None
    if any(type(n) is not int or not 0 <= n < length or n != counts[0] for n in counts):
        raise ValueError("Invalid or conflicting cached prompt counts")
    processed = timings.get("prompt_n")
    if processed is not None and (type(processed) is not int or processed + counts[0] != length):
        raise ValueError("Cached and processed token counts do not match the prompt")
    return counts[0]


def _request(base, opts, generation, sampler, case, role, ids):
    use_cache = role != "prime" and role != "warmup"
    started = time.time()
    response = stream_completion(base, opts["model"], ids, opts["max_tokens"],
                                 dict(generation, id_slot=opts["slot"], stop=opts["stop"]),
                                 cache_prompt=use_cache, read_timeout_s=opts["timeout_s"], strict_stream=True)
    end = time.time()
    samples = [(sample.get("proc_mem") or {}).get("rss") for sample in sampler.window(started, end)]
    peak = max((rss for rss in samples if rss is not None), default=None)
    row = dict(case=case, role=role, cache_prompt=use_cache, input_sha256=_digest(ids),
               input_tokens=len(ids), output_tokens=response.get("output_tokens"),
               ttft_ms=response.get("ttft_ms"), total_ms=response.get("total_ms"),
               text=response.get("text"), finish_reason=response.get("finish_reason"),
               correct=None, error=None, cached_prompt_tokens=None, cache_status="unavailable",
               peak_rss_gib=peak, memory_status="sampled" if peak is not None else "unavailable")
    try:
        if not response.get("ok"):
            raise ValueError(response.get("error") or "Incomplete completion stream")
        row["correct"] = response["text"].strip() == opts["expected"]
        cached = _cached(response, len(ids))
        reported = (response.get("usage") or {}).get("prompt_tokens")
        if reported is None and cached is not None:
            # llama.cpp timings.prompt_n counts just the newly evaluated tokens.
            processed = (response.get("timings") or {}).get("prompt_n")
            if processed is not None:
                reported = processed + cached
        if type(reported) is not int or reported != len(ids):
            raise ValueError("Missing or mismatched prompt length")
        if type(row["output_tokens"]) is not int or not 0 < row["output_tokens"] <= opts["max_tokens"]:
            raise ValueError("Missing or invalid generated token count")
        if cached is not None:
            row.update(cached_prompt_tokens=cached, cache_status="reported")
            if not use_cache and cached:
                raise ValueError("Cold request reused cached tokens")
        if not row["correct"]:
            raise ValueError("Incorrect answer")
    except ValueError as exc:
        row["error"] = str(exc)
    return row


def _compare(rows, opts):
    probes = {r["case"]: r for r in rows if r["role"] == "probe"}
    primes = {r["case"]: r for r in rows if r["role"] == "prime"}
    result = {"reuse_observed": None, "pressure_changed_reuse": None, "rewrite_input_delta": None,
              "rewrite_ttft_delta_ms": None, "rewrite_total_delta_ms": None}
    if any(r["error"] for r in rows):
        return result
    immediate, rewrite = probes["immediate"], probes["rewrite"]
    result.update(rewrite_input_delta=rewrite["input_tokens"] - immediate["input_tokens"],
                  rewrite_ttft_delta_ms=rewrite["ttft_ms"] - immediate["ttft_ms"],
                  rewrite_total_delta_ms=rewrite["total_ms"] - immediate["total_ms"])

    def hits(case):
        if primes[case]["cached_prompt_tokens"] == 0 and probes[case]["cache_status"] == "verified":
            return probes[case]["cached_prompt_tokens"]
        return None

    shared = hits("immediate")
    if shared is not None:
        result["reuse_observed"] = shared == opts["prefix_tokens"]
    idle, busy = hits("paused"), hits("pressure")
    matched = all(math.isclose(probes[c]["gap_s"], opts["pause_s"], abs_tol=opts["gap_tolerance_s"])
                  for c in ("paused", "pressure"))
    result["pause_matched"] = matched
    if matched and idle is not None and busy is not None:
        result["pressure_changed_reuse"] = busy != idle
        result["pressure_delta_tokens"] = busy - idle
    return result


def run(cfg, opts, run_dir, sampler):
    """Use one fresh prime per case. Competing requests consume the same idle interval."""
    base = cfg["server"]["base_url"].rstrip("/")
    started = time.monotonic()
    path = Path(run_dir) / "cache_retention.jsonl"
    rows = []
    result = dict(benchmark="cache_retention", prompt_cache="controlled", outcome="incomplete",
                  settings=opts, requests_file=path.name, requests=rows)

    previous = []

    def send(case, role, ids):
        nonlocal previous
        row = _request(base, opts, cfg["generation"], sampler, case, role, ids)
        # A reported hit is attributable only up to the exact input prefix
        # verified against the last completed request in this slot (#141).
        count = row["cached_prompt_tokens"]
        if count is not None and not row["error"]:
            matched = previous[:count] == ids[:count]
            row["cache_status"] = "verified" if matched else "unattributed"
        previous = ids if not row["error"] else []
        row["sequence"] = len(rows) + 1
        rows.append(row)
        return row

    try:
        props = get_json(base + "/props")
        if not isinstance(props, dict):
            raise ValueError("Engine /props is unavailable")
        result["engine"] = {k: props.get(k) for k in ("build_info", "model_alias", "total_slots")}
        if type(props.get("total_slots")) is not int or props["total_slots"] != 1:
            raise ValueError("cache_retention needs a dedicated one-slot engine verified through /props")
        if props.get("model_alias") and props["model_alias"] != opts["model"]:
            raise ValueError("Engine model alias differs from the configured model")
        prompts = _prompts(base, opts)
        result["fixture_sha256"] = _digest(prompts)
        send("warmup", "warmup", prompts["warmup"])
        for case in CASES:
            send(case, "prime", prompts["prime"])
            start = time.monotonic()
            if case == "pressure":
                for prompt in prompts["traffic"]:
                    send(case, "traffic", prompt)
            if case in ("paused", "pressure"):
                time.sleep(max(0.0, opts["pause_s"] - (time.monotonic() - start)))
            gap = time.monotonic() - start
            prompt = prompts[case] if case in ("unrelated", "rewrite") else prompts["followup"]
            send(case, "probe", prompt)["gap_s"] = gap
        comparison = result["comparison"] = _compare(rows, opts)
        if any(r["error"] for r in rows):
            result["reason"] = "One or more requests failed or answered incorrectly"
        elif not comparison["pause_matched"]:
            result["reason"] = "Pause overrun. Increase pause_s or reduce pressure_requests"
        else:
            result["outcome"] = "ok"
    except (ValueError, OSError, KeyError) as exc:
        result["reason"] = str(exc)
    result["minutes"] = round((time.monotonic() - started) / 60, 3)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))
    return result


def markdown(result):
    def show(value):
        if value is None:
            return "unavailable"
        return f"{value:.3f}" if isinstance(value, float) else str(value)

    lines = ["## Prompt cache retention", "",
             "| Follow-up | Gap (s) | TTFT (ms) | Total (ms) | Input | Cached | Evidence | Output | Peak RSS (GiB) | Correct |",
             "|---|---:|---:|---:|---:|---:|---|---:|---:|---|"]
    for row in result["requests"]:
        if row["role"] == "probe":
            lines.append("| " + " | ".join(show(row[k]) for k in (
                "case", "gap_s", "ttft_ms", "total_ms", "input_tokens", "cached_prompt_tokens",
                "cache_status", "output_tokens", "peak_rss_gib", "correct")) + " |")
    summary = result.get("comparison", {})
    lines.extend(["", f"- Full prefix reuse observed — {show(summary.get('reuse_observed'))}",
                  f"- Change under pressure (cached tokens) — {show(summary.get('pressure_delta_tokens'))}",
                  f"- Rewrite vs immediate (input tokens) — {show(summary.get('rewrite_input_delta'))}",
                  f"- Rewrite vs immediate (TTFT ms) — {show(summary.get('rewrite_ttft_delta_ms'))}", "",
                  f"All requests including primes and traffic are in `{result['requests_file']}`.", ""])
    return lines
