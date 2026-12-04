"""Fixed client image entry point. Only called in the private execution network."""

import argparse
import asyncio
import base64
import hashlib
import json
import math
from http.client import HTTPException
from pathlib import Path
import shutil
import sys
import time
from urllib.error import HTTPError
from urllib.request import Request, build_opener, ProxyHandler


async def infer_check(cfg, base, evidence):
    from importlib.metadata import version

    if version("infer-check") != "0.2.6":
        raise ValueError("unsupported infer-check")
    from infer_check.backends.openai_compat import OpenAICompatBackend
    from infer_check.runner import TestRunner
    from infer_check.types import Prompt

    backend = OpenAICompatBackend(base_url=base, model_id="lab-engine", chat=False, disable_thinking=False)
    samples = []

    async def capture(response):
        response.raise_for_status()
        body = json.loads(await response.aread())
        prompt = json.loads(response.request.content)["prompt"]
        sample = {
            "text": body["choices"][0]["text"],
            "model_id": body["model"],
            "prompt_wire": prompt,
            "usage": body.get("usage"),
        }
        with (evidence / "samples.jsonl").open("a", encoding="utf-8") as stream:
            print(json.dumps(sample), file=stream)
        samples.append(sample)

    backend._client.event_hooks["response"].append(capture)
    try:
        prompt = Prompt(id=cfg["case"], text=cfg["prompt"], max_tokens=cfg["max_tokens"])
        results = await TestRunner(cache_dir=evidence / "cache").determinism(
            backend, [prompt], num_runs=cfg["runs"]
        )
        doc = {
            "prompt": cfg["prompt"],
            "samples": samples,
            "summary": results[0].model_dump(mode="json") if len(results) == 1 else None,
        }
        (evidence / "determinism.json").write_text(json.dumps(doc), encoding="utf-8")
    finally:
        await backend._client.aclose()


def completion_params(package):
    """Return the native parameters for one sealed llama-server completion."""
    contract = package["contract"]["document"]
    workload = contract["workload"]
    requests = workload.get("requests", [])
    task = package["lab_task"]
    if (workload.get("tool") != "llama-server" or len(requests) != 1 or len(task["arms"]) != 1
            or not any(test.get("check") == "tokens_present" for test in task.get("tests", []))):
        raise ValueError("capture requires one contracted llama-server request and arm with a token check")
    params = requests[0].get("params", {})
    if (set(params) != {"prompt", "seed", "temperature", "n_predict"}
            or not isinstance(params["prompt"], str) or not params["prompt"]
            or type(params["seed"]) is not int or type(params["n_predict"]) is not int or params["n_predict"] < 1
            or type(params["temperature"]) not in (int, float) or not math.isfinite(params["temperature"])
            or params["temperature"] < 0):
        raise ValueError("capture requires explicit supported prompt, seed, temperature and generation limit")
    return params


def stories_response(cfg, base, http):
    """Capture one native completion inside the supervisor's already admitted private runtime."""
    params = completion_params(cfg["package"])
    if not isinstance(cfg["invocation_id"], str) or not cfg["invocation_id"] or not 0 < cfg["timeout"] < float("inf"):
        raise ValueError("capture requires the supervisor invocation ID and remaining timeout")
    payload = dict(params, return_tokens=True, n_probs=1)
    result = dict(invocation_id=cfg["invocation_id"], request=payload)
    req = Request(base + "/completion", json.dumps(payload).encode(), {"Content-Type": "application/json"})
    # An ambiguous transport error must never trigger another completion.
    try:
        try:
            response = http.open(req, timeout=cfg["timeout"])
        except HTTPError as exc:
            response = exc  # Preserve the engine error body as evidence.
        with response:
            result["http_status"] = response.getcode()
            body = response.read(524289)
        if len(body) > 524288:
            result["error"] = "engine response exceeds the 524288-byte capture limit"
            return result
        result["response_body_base64"] = base64.b64encode(body).decode("ascii")
        try:
            result["response"] = json.loads(body)
        except (UnicodeError, ValueError):
            result["error"] = "engine returned non-JSON bytes"
            return result
        if result["http_status"] != 200:
            result["error"] = f"completion HTTP status {result['http_status']}"
    except (HTTPException, OSError, ValueError) as exc:
        result["error"] = f"Completion transport or decoding failed ({type(exc).__name__})"
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=["health", "smoke", "stories", "llama-benchy", "infer-check"])
    parser.add_argument("hostname")
    args = parser.parse_args()
    base = f"http://{args.hostname}:8080"
    http = build_opener(ProxyHandler({}))
    if args.mode == "health":
        with http.open(base + "/health", timeout=2) as response:
            if json.loads(response.read(4096)).get("status") != "ok":
                raise ValueError("engine not ready")
        return
    cfg = json.load(sys.stdin)
    if args.mode == "stories":
        package = cfg["package"]
        completion_params(package)
        arm, = package["lab_task"]["arms"]
        argv = package["release"]["document"]["launch"]["arms"][arm]["argv"]
        port = int(argv[argv.index("--port") + 1])
        if not 1 <= port <= 65535:
            raise ValueError("invalid contracted completion port")
        print(json.dumps(stories_response(cfg, f"http://{args.hostname}:{port}", http), ensure_ascii=True))
        return
    if args.mode == "infer-check":
        raw = Path("/work") / cfg["case"]
        raw.mkdir()
        asyncio.run(infer_check(cfg, base, raw))
        return
    if args.mode == "smoke":
        payload = dict(
            prompt=cfg["prompt"],
            n_predict=cfg["max_tokens"],
            temperature=0,
            seed=1234,
            stream=False,
            cache_prompt=False,
        )
        if cfg.get("native_tokens"):
            payload.update(return_tokens=True, n_probs=1)
        req = Request(
            base + "/completion", json.dumps(payload).encode(), {"Content-Type": "application/json"}
        )
        start = time.monotonic()
        with http.open(req, timeout=cfg["timeout"]) as response:
            raw = response.read(524289)
        elapsed = time.monotonic() - start
        if len(raw) > 524288:
            raise ValueError("response exceeds limit")
        record = dict(request=payload, response=json.loads(raw), latency_s=elapsed)
        if cfg.get("native_tokens"):
            record["response_body_base64"] = base64.b64encode(raw).decode("ascii")
        print(json.dumps(record))
        return

    benchy(cfg, base, Path("/work"))


def benchy(cfg, base, workdir):
    from importlib.metadata import version
    import numpy as np
    from llama_benchy.corpus import LightweightTokenizer
    from llama_benchy.client import LLMClient
    from llama_benchy.__main__ import main as run_benchy

    if version("llama-benchy") != "0.4.0":
        raise ValueError("unsupported llama-benchy")
    # Stock 0.4.0 keys the UTF-8 book cache by the MD5 of its book URL.
    book_url = "https://operator.invalid/approved-corpus"
    target = Path.home() / ".cache" / "llama-benchy"
    target.mkdir(parents=True, exist_ok=True)
    cached = target / (hashlib.md5(book_url.encode(), usedforsecurity=False).hexdigest() + ".txt")
    shutil.copyfile(cfg["corpus_path"], cached)
    # Reject a broken tokenizer before upstream can fall back to an approximation.
    LightweightTokenizer.from_pretrained(cfg["tokenizer_path"])
    np.random.seed(1234)  # Native 0.4.0 selects each corpus offset with NumPy.
    raw = workdir / cfg["case"]
    raw.mkdir()
    # Record content identity before upstream starts its per-request timing.
    upstream = LLMClient.run_generation

    async def record(self, session, **params):
        if params.get("request_id") is not None:
            text = json.dumps(
                [params["context_text"], self._non_empty_user_content(params["prompt_text"])],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            with (raw / "prompts.jsonl").open("a", encoding="utf-8") as stream:
                print(
                    json.dumps(
                        {
                            "request_id": params["request_id"],
                            "sha256": hashlib.sha256(text.encode()).hexdigest(),
                        }
                    ),
                    file=stream,
                )
        return await upstream(self, session, **params)

    LLMClient.run_generation = record
    original_argv = sys.argv
    sys.argv = [
        "llama-benchy",
        "--base-url",
        base + "/v1",
        "--model",
        "lab-engine",
        "--book-url",
        book_url,
        "--tokenizer",
        cfg["tokenizer_path"],
        "--pp",
        str(cfg["pp"]),
        "--tg",
        str(cfg["tg"]),
        "--depth",
        "0",
        "--runs",
        str(cfg["runs"]),
        "--no-warmup",
        "--no-adapt-prompt",
        "--skip-coherence",
        "--format",
        "json",
        "--emit-progress",
        str(raw / "progress.jsonl"),
        "--save-result",
        str(raw / "benchy.json"),
    ]
    try:
        run_benchy()
    finally:
        LLMClient.run_generation = upstream
        sys.argv = original_argv


if __name__ == "__main__":
    main()
