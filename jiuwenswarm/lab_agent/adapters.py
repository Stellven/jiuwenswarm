"""Static adapter contracts and independent validation of bounded saved observations."""

from __future__ import annotations

import base64
import json
import math
import re
from pathlib import Path
from statistics import fmean
from . import gsm8k
from .token_evidence import token_evidence_errors

VERSIONS = {
    "smoke": "1",
    "llama-benchy": "0.4.0",
    "nsys": "1",
    "infer-check": "0.2.6",
    "gsm8k": gsm8k.VERSION,
}
HTTP_METRICS = {"latency_s": "s", "input_tokens": "tokens", "output_tokens": "tokens"}
BENCHY_METRICS = {
    "prefill_tok_s": ("pp_throughput", "tokens/s"),
    "decode_tok_s": ("tg_throughput", "tokens/s"),
    "ttft_ms": ("e2e_ttft", "ms"),
}
BENCHY_FILES = ["benchy.json", "progress.jsonl", "prompts.jsonl"]


def catalog():
    entries = {}
    for name, version in VERSIONS.items():
        speed = name == "llama-benchy"
        entries[name] = {
            "version": version,
            "available": False,
            "reason": "requires configured and verified local images",
            "metrics": list(BENCHY_METRICS if speed else HTTP_METRICS),
            "checks": [] if speed else ["exact_text"],
            "artifacts": BENCHY_FILES.copy()
            if speed
            else ["response.json"] + (["trace.nsys-rep"] if name == "nsys" else []),
            "inputs": ["model", "tokenizer", "corpus"] if speed else ["model"],
            "ranges": {"pp": [1, 4096], "tg": [1, 512], "runs": [1, 10]}
            if speed
            else {"max_tokens": [1, 256], "prompt_utf8_bytes": [1, 4096]},
        }
    entries["smoke"]["checks"].append("tokens_present")
    entries["infer-check"].update(
        metrics=["determinism_score"],
        checks=["identical_outputs"],
        artifacts=["determinism.json"],
        ranges={"runs": [2, 10], "max_tokens": [1, 256], "prompt_utf8_bytes": [1, 4096]},
    )
    entries["gsm8k"].update(
        metrics=["accuracy"],
        checks=["accuracy_threshold"],
        artifacts=["gsm8k.jsonl"],
        inputs=["model", "dataset"],
        ranges={"max_tokens": [1, 512], "sample_count": [1, gsm8k.MAX_ROWS], "min_accuracy": [0, 1]},
    )
    return entries


def validate_case(case):
    name, cfg = case["adapter"], case["config"]
    if name not in VERSIONS or case["version"] != VERSIONS[name] or not isinstance(cfg, dict):
        raise ValueError("unsupported adapter version or configuration")
    schema = catalog()[name]
    if name == "gsm8k":
        gsm8k.validate(cfg)
        if (
            not isinstance(case.get("dataset"), str)
            or not re.fullmatch("[0-9a-f]{64}", case["dataset"])
            or any(case[k] != schema[k] for k in ("metrics", "checks", "artifacts"))
        ):
            raise ValueError(
                "GSM8K requires pinned dataset, accuracy, accuracy_threshold and per-example evidence"
            )
    elif name == "llama-benchy":
        if set(cfg) != {"pp", "tg", "runs", "corpus"} or not re.fullmatch(
            r"[a-f0-9]{64}", str(cfg["corpus"])
        ):
            raise ValueError("benchy requires pinned corpus and pp/tg/runs")
        if case.get("dataset", cfg["corpus"]) != cfg["corpus"]:
            raise ValueError("benchy corpus and dataset must match")
        if cfg["tg"] == 1 and "decode_tok_s" in case["metrics"]:
            raise ValueError("decode_tok_s requires at least two generated tokens")
    elif name == "infer-check":
        if (
            set(cfg) != {"prompt", "runs", "max_tokens"}
            or not isinstance(cfg["prompt"], str)
            or not 1 <= len(cfg["prompt"].encode()) <= 4096
        ):
            raise ValueError("infer-check requires one bounded prompt, runs and max_tokens")
    else:
        fields = {"prompt", "expected", "max_tokens"}
        if case["checks"] == ["tokens_present"] and "expected" not in cfg:
            fields.remove("expected")
        if set(cfg) != fields:
            raise ValueError("smoke and diagnostic tests require prompt, expected and max_tokens")
        for key in fields - {"max_tokens"}:
            if not isinstance(cfg[key], str) or not 1 <= len(cfg[key].encode()) <= 4096:
                raise ValueError(f"invalid {key}")
    for field, (low, high) in schema["ranges"].items():
        if field == "prompt_utf8_bytes" or name == "gsm8k":
            continue
        if type(cfg[field]) is not int or not low <= cfg[field] <= high:
            raise ValueError(f"{field} outside supported workload range")
    for field in ("metrics", "checks", "artifacts"):
        if any(value not in schema[field] for value in case[field]) or len(case[field]) != len(
            set(case[field])
        ):
            raise ValueError(f"unknown or duplicate {field}")


def _number(x, positive=False):
    if type(x) not in (int, float) or not math.isfinite(x) or x < 0 or (positive and x == 0):
        raise ValueError("invalid numeric observation")
    return x


def _bounded_json(path):
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("summary exceeds 1 MiB")
    return json.loads(data)


def _rows(path):
    with path.open("rb") as stream:
        while line := stream.readline(65537):
            if len(line) > 65536:
                raise ValueError("oversized sample record")
            yield json.loads(line)


def _matches_counts(record, expected):
    # JSON booleans and fractional numbers must not compare equal to integer counts.
    return all(type(record.get(key)) is int and record[key] == value for key, value in expected.items())


def _speed(directory, cfg, metrics=BENCHY_METRICS):
    data = _bounded_json(directory / "benchy.json")
    if data["version"] != "0.4.0" or len(data["benchmarks"]) != 1:
        raise ValueError("benchy version or configuration count differs")
    row = data["benchmarks"][0]
    sizes = {"prompt_size": cfg["pp"], "response_size": cfg["tg"]}
    if row.get("is_context_prefill_phase") is not False or not _matches_counts(
        row, {**sizes, "context_size": 0, "concurrency": 1}
    ):
        raise ValueError("benchy workload mismatch")
    starts, ends, prompt_ids = set(), set(), set()
    header = complete = False
    for event in _rows(directory / "progress.jsonl"):
        if complete or event["schema"] != "llama-benchy-progress.v1":
            raise ValueError("invalid benchmark event ordering/version")
        kind = event["type"]
        if not header and kind != "header":
            raise ValueError("missing progress header")
        if kind == "header":
            if header or event["llama_benchy_version"] != "0.4.0":
                raise ValueError("invalid progress header")
            header = True
        if kind in ("request_start", "request_end"):
            group = starts if kind == "request_start" else ends
            key = event["request_id"]
            if type(key) is not int or key in group or len(group) >= cfg["runs"]:
                raise ValueError("invalid request identity or cardinality")
            if kind == "request_start" and not _matches_counts(event, sizes):
                raise ValueError("unexpected submitted work")
            if kind == "request_end":
                if (
                    key not in starts
                    or event.get("error")
                    or type(event.get("total_tokens")) is not int
                    or not 1 <= event["total_tokens"] <= cfg["tg"]
                    or type(event.get("prompt_tokens")) is not int
                    or event["prompt_tokens"] <= 0
                ):
                    raise ValueError("incomplete generation")
                if "decode_tok_s" in metrics and event["total_tokens"] < 2:
                    raise ValueError("missing benchmark samples for decode_tok_s: only one token generated")
            group.add(key)
        if kind == "bench_complete":
            if event["status"] != "ok":
                raise ValueError("benchmark incomplete")
            complete = True
    for p in _rows(directory / "prompts.jsonl"):
        if (
            type(p.get("request_id")) is not int
            or p["request_id"] in prompt_ids
            or p["request_id"] not in starts
            or not isinstance(p.get("sha256"), str)
            or not re.fullmatch("[0-9a-f]{64}", p["sha256"])
        ):
            raise ValueError("missing or duplicate prompt identity")
        prompt_ids.add(p["request_id"])
    if not header or not complete or starts != ends or starts != prompt_ids or len(ends) != cfg["runs"]:
        raise ValueError("missing request outcomes")
    scores = {}
    for metric in metrics:
        key, unit = BENCHY_METRICS[metric]
        summary = row.get(key)
        if not isinstance(summary, dict) or not isinstance(summary.get("values"), list):
            raise ValueError(f"missing benchmark samples for {metric}")
        values = summary["values"]
        if len(values) != cfg["runs"]:
            raise ValueError(f"incomplete benchmark sample coverage for {metric}")
        mean = fmean(_number(v, positive=True) for v in values)
        if not math.isclose(mean, _number(summary["mean"]), rel_tol=1e-8, abs_tol=1e-9):
            raise ValueError(f"{key} summary differs from raw samples")
        scores[metric] = (mean, unit)
    return scores


def native_token_errors(raw, config, *, exact_count=None):
    """Recheck the captured completion against the request sent by the native smoke client."""
    expected = dict(prompt=config["prompt"], n_predict=config["max_tokens"], seed=1234, temperature=0,
                    stream=False, cache_prompt=False, return_tokens=True, n_probs=1)
    if not isinstance(raw, dict) or json.dumps(raw.get("request"), sort_keys=True) != json.dumps(expected, sort_keys=True):
        return ["native token request differs from the approved prompt or generation settings"]
    answer = raw.get("response")
    try:
        wire = json.loads(base64.b64decode(raw["response_body_base64"], validate=True))
        if json.dumps(wire, sort_keys=True, allow_nan=False) != json.dumps(answer, sort_keys=True, allow_nan=False):
            raise ValueError("different parsed body")
    except (KeyError, ValueError, TypeError, RecursionError):
        return ["captured HTTP body does not establish the native token response"]
    if not isinstance(answer, dict):
        return ["missing native completion object"]
    settings = answer.get("generation_settings")
    if (not isinstance(settings, dict) or type(settings.get("seed")) is not int
            or type(settings.get("n_predict")) is not int or type(settings.get("temperature")) not in (int, float)
            or any(settings.get(key) != expected[key] for key in ("seed", "n_predict", "temperature"))
            or answer.get("error") or answer.get("truncated") is not False):
        return ["native completion failed or its effective settings do not match the approved request"]
    return token_evidence_errors(answer, config["max_tokens"], exact_count=exact_count)


def score_case(request, case, evidence_dir, started_utc, finished_utc):
    """Reparse one case; all metrics/checks link back to native or client evidence."""
    validate_case(case)
    adapter, cfg = case["adapter"], case["config"]
    rel = Path(case["arm"], case["id"])
    directory = evidence_dir / rel
    base = {
        "request_id": request["request_id"],
        "attempt_id": request["attempt_id"],
        "case": case["id"],
        "arm": case["arm"],
        "phase": "diagnostic" if adapter == "nsys" else "case",
        "scope": "client request",
        "source": adapter,
        "definition_version": case["version"],
        "aggregation": "mean" if adapter == "llama-benchy" else "single",
        "sampling_window": {"started_utc": started_utc, "finished_utc": finished_utc},
        "comparability": "diagnostic_only" if adapter == "nsys" else "same_contract_only",
        "sample_count": cfg.get("runs", 1),
    }
    checks = []
    if adapter == "llama-benchy":
        base["raw_artifact"] = str(rel / "benchy.json")
        scores = _speed(directory, cfg, case["metrics"])
    elif adapter == "gsm8k":
        base.update(
            raw_artifact=str(rel / "gsm8k.jsonl"),
            scope="selected GSM8K test examples",
            sample_count=len(cfg["samples"]),
            aggregation="fraction_correct",
        )
        accuracy = gsm8k.score(_rows(directory / "gsm8k.jsonl"), cfg)
        scores = {"accuracy": (accuracy, "fraction")}
        checks = [
            {
                **base,
                "check": "accuracy_threshold",
                "status": "pass" if accuracy >= cfg["min_accuracy"] else "fail",
            }
        ]
    elif adapter == "infer-check":
        base["raw_artifact"] = str(rel / "determinism.json")
        raw = _bounded_json(directory / "determinism.json")
        samples = raw["samples"]
        # The upstream tool reports the requested num_runs even after a failed
        # HTTP call. Count actual responses before accepting its score.
        if (
            raw["prompt"] != cfg["prompt"]
            or len(samples) != cfg["runs"]
            or any(
                not isinstance(s["text"], str)
                or not s["text"]
                or s["model_id"] != "lab-engine"
                or s["prompt_wire"] != cfg["prompt"]
                or type(s["usage"].get("prompt_tokens")) is not int
                or s["usage"]["prompt_tokens"] < 1
                or type(s["usage"].get("completion_tokens")) is not int
                or not 1 <= s["usage"]["completion_tokens"] <= cfg["max_tokens"]
                for s in samples
            )
        ):
            raise ValueError("missing responses or inconsistent repeated prompt")
        same = sum(s["text"] == samples[0]["text"] for s in samples)
        score = same / len(samples)
        summary = raw["summary"]
        if (
            summary["prompt_id"] != case["id"]
            or not _matches_counts(summary, {"identical_count": same, "num_runs": len(samples)})
            or not math.isclose(_number(summary["determinism_score"]), score, abs_tol=1e-10)
        ):
            raise ValueError("infer-check score/coverage differs from native responses")
        scores = {"determinism_score": (score, "fraction")}
        base.update(scope="repeated model responses", aggregation="fraction_identical_to_first")
        checks = [{**base, "check": k, "status": "pass" if score == 1 else "fail"} for k in case["checks"]]
    else:
        base["raw_artifact"] = str(rel / "response.json")
        raw = _bounded_json(directory / "response.json")
        response = raw["response"]
        if (
            raw["request"]["prompt"] != cfg["prompt"]
            or not _matches_counts(raw["request"], {"n_predict": cfg["max_tokens"]})
            or not isinstance(response["content"], str)
            or not response["content"]
            or response.get("truncated") is not False
        ):
            raise ValueError("incomplete or mismatched prediction")
        inp, out = response["tokens_evaluated"], response["tokens_predicted"]
        if type(inp) is not int or inp < 1 or type(out) is not int or not 1 <= out <= cfg["max_tokens"]:
            raise ValueError("invalid token counters")
        scores = dict(
            latency_s=(_number(raw["latency_s"], positive=True), "s"),
            input_tokens=(inp, "tokens"),
            output_tokens=(out, "tokens"),
        )
        for name in case["checks"]:
            check = {**base, "check": name}
            if name == "tokens_present":
                errors = native_token_errors(raw, cfg)
                check["status"] = "unavailable" if errors else "pass"
                if errors:
                    check.update(reason="; ".join(errors), value=None)
            else:
                check["status"] = "pass" if response["content"] == cfg["expected"] else "fail"
            checks.append(check)
        if adapter == "nsys":
            capture = _bounded_json(directory / "capture.json")
            with (directory / "trace.nsys-rep").open("rb") as stream:
                signature = stream.read(29)
            if (
                signature != b"NVIDIA Tegra Profiler Report "
                or type(capture.get("cuda_kernels")) is not int
                or capture["cuda_kernels"] <= 0
                or not capture.get("profiler_version")
                or not re.fullmatch("[0-9a-f]{64}", str(capture.get("profiled_object")))
            ):
                raise ValueError("missing Nsight engine CUDA capture")
    observations = [
        {**base, "metric": k, "status": "available", "value": scores[k][0], "unit": scores[k][1]}
        for k in case["metrics"]
    ]
    return observations, checks
