"""Acquire held-out quality evidence from managed IFBench GSM8K and llama.cpp."""

import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import subprocess

from .bundle import digest
from .engine import LLAMACPP_RUNTIME_ENV_PREFIXES


_SHA = re.compile(r"[0-9a-f]{64}")
_BENCHMARK = re.compile(r"gsm8k(?:_[a-zA-Z0-9-]+)*")
_STRICT = "strict-match"
_IGNORE = [",", r"\$", r"(?s).*#### ", r"\.$"]
_FLOAT = r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
_PPL_WINDOW = re.compile(r"perplexity: calculating perplexity over (\d+) chunks, n_ctx=(\d+), batch_size=(\d+), n_seq=(\d+)")
_PPL_FINAL = re.compile(rf"Final estimate: PPL = ({_FLOAT}) \+/- ({_FLOAT})(?=\s|$)")


def _hashed_bytes(path, expected):
    result = path.read_bytes()
    if not isinstance(expected, str) or hashlib.sha256(result).hexdigest() != expected:
        raise ValueError(f"Artifact digest mismatch for {path.name}")
    return result


def _unique_file(directory, pattern):
    paths = [path for path in directory.rglob(pattern)
             if path.is_file() and path.resolve().is_relative_to(directory.resolve())]
    if len(paths) != 1:
        raise ValueError(f"Need exactly one retained {pattern} file")
    return paths[0]


def _sha_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical_sha(value):
    return _sha_text(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))


def _scored_row(row):
    parts = [row["doc_hash"], row["prompt_hash"], row["target_hash"]]
    observed = [
        _sha_text(json.dumps(row["doc"], ensure_ascii=False, indent=2)),
        _sha_text(row["arguments"]["gen_args_0"]["arg_0"]),
        _sha_text(row["target"]),
    ]
    if parts != observed or type(row["doc_id"]) is not int or row["doc_id"] < 0:
        raise ValueError("GSM8K sample content does not match the retained case pins")
    return parts


def _scorer_metadata(result):
    config = dict(result["configs"]["gsm8k"])
    config.pop("metadata", None)  # Includes the runner's host, path and model alias.
    exact = [item for item in config["metric_list"] if item.get("metric") == "exact_match"]
    filters = [item["filter"] for item in config["filter_list"] if item["name"] == _STRICT]
    if (len(exact) != 1 or exact[0].get("regexes_to_ignore") != _IGNORE or exact[0].get("ignore_case") is not True
            or exact[0].get("ignore_punctuation") is not False or exact[0].get("ignore_numbers")
            or config.get("dataset_path") != "openai/gsm8k" or config.get("dataset_name") != "main"
            or config.get("test_split") != "test" or len(filters) != 1
            or not result.get("lm_eval_version")):
        raise ValueError("Unsupported GSM8K dataset or strict-match scorer configuration")
    return {
        "lm_eval_version": result["lm_eval_version"], "task": config, "filter": _STRICT,
        "task_version": result["versions"]["gsm8k"], "fewshot": result["n-shot"]["gsm8k"],
    }


def _normalize_answer(answer):
    for pattern in _IGNORE:
        answer = re.sub(pattern, "", answer)
    return answer.lower()


def gsm8k_accuracy(run_directory, benchmark, pins, *, certify=False):
    """Verify retained lm-eval rows and reconstruct the exact ordered case and scorer identity."""
    run = Path(run_directory).resolve(strict=True)
    if not isinstance(benchmark, str) or not _BENCHMARK.fullmatch(benchmark):
        raise ValueError("Quality evidence requires a retained GSM8K benchmark")
    manifest = json.loads(_hashed_bytes(run / "manifest.json", pins["manifest"]))
    report = json.loads(_hashed_bytes(run / "report.json", pins["report"]))
    observed = [row for row in report["benchmarks"] if row["benchmark"] == benchmark]
    if (report["status"] != "completed" or report.get("comparable") is not True or manifest.get("profiler")
            or report.get("profile") is not None or report["run_id"] != manifest["run_id"]
            or len(observed) != 1 or observed[0].get("outcome") != "ok" or observed[0].get("returncode") != 0
            or observed[0].get("reused_from_run")):
        raise ValueError("GSM8K run must be complete, unprofiled, comparable and successful")
    directory = run / "bench" / benchmark
    result = json.loads(_hashed_bytes(_unique_file(directory, "results_*.json"), pins["results"]))
    sample_data = _hashed_bytes(_unique_file(directory, "samples_gsm8k_*.jsonl"), pins["samples"])
    scorer = _scorer_metadata(result)
    cases, dataset, task_hashes, seen = [], [], [], set()
    strict_rows = []
    for raw in sample_data.splitlines():
        row = json.loads(raw)
        parts = _scored_row(row)
        task_hashes.extend(parts)
        if row["filter"] != _STRICT:
            continue
        case_id = f"gsm8k:{row['doc_id']}"
        answer, = row["filtered_resps"]
        correct = _normalize_answer(answer) == _normalize_answer(row["target"])
        score = row.get("exact_match")
        if (case_id in seen or "exact_match" not in row["metrics"]
                or type(score) not in (int, float) or score != int(correct)):
            raise ValueError(f"Ambiguous or inconsistent strict-match score for {case_id}")
        strict_rows.append(row)
        seen.add(case_id)
        dataset.append({"id": case_id, "doc_sha256": parts[0], "prompt_sha256": parts[1], "target_sha256": parts[2]})
        cases.append({"id": case_id, "correct": correct})
    headline = result["results"]["gsm8k"]["exact_match,strict-match"]
    count = result["n-samples"]["gsm8k"]["effective"]
    if (not cases or type(count) is not int or count != len(cases)
            or _sha_text("".join(task_hashes)) != result["task_hashes"]["gsm8k"]
            or type(headline) not in (int, float)
            or not math.isclose(headline, sum(row["correct"] for row in cases) / count, abs_tol=1e-10)
            or (observed[0].get("scores") or {}).get("gsm8k exact_match,strict-match") != round(headline, 4)):
        raise ValueError("GSM8K retained samples do not reconcile with the successful tool report")
    evidence = {"dataset_sha256": _canonical_sha(dataset), "scorer_sha256": _canonical_sha(scorer), "cases": cases}
    if certify:
        from .quality_audit import verify_requests
        audit = report.get('requests_sha256')
        if not audit or pins.get('requests', audit) != audit:
            raise ValueError('Missing or inconsistent request audit pin')
        verify_requests(_hashed_bytes(run / 'requests.jsonl', audit), manifest, report.get('managed_server'),
                        benchmark, strict_rows, next(item['filter'] for item in scorer['task']['filter_list']
                                                     if item['name'] == _STRICT))
        evidence['requests_sha256'] = audit
    return evidence, manifest


def _managed_launch(manifest, run, expected_release, expected_server_log):
    engine = manifest["engine"]
    argv = engine["command"]
    if isinstance(argv, str):
        argv = shlex.split(argv)
    observed = _hashed_bytes(run / "server.log", expected_server_log).decode("utf-8").splitlines()[0]
    if (not argv or not observed.startswith("$ ") or shlex.split(observed[2:]) != argv
            or manifest.get("release_digest") != expected_release):
        raise ValueError("IFBench lacks a managed launch matching the sealed release")
    return argv[1:]


# These are the common llama.cpp options whose semantics are known in both tools.
# HTTP serving settings and the quality protocol's own model/context are supplied separately.
_RUNTIME_OPTIONS = {
    "-ngl": "-ngl", "--gpu-layers": "-ngl", "--n-gpu-layers": "-ngl",
    "-ctk": "-ctk", "--cache-type-k": "-ctk", "-ctv": "-ctv", "--cache-type-v": "-ctv",
    "-fa": "-fa", "--flash-attn": "-fa", "-ub": "-ub", "--ubatch-size": "-ub",
    "-t": "-t", "--threads": "-t", "--threads-batch": "--threads-batch",
    "--device": "--device", "-dev": "--device",
    "--n-cpu-moe": "--n-cpu-moe", "-ncmoe": "--n-cpu-moe",
}
_SERVING_VALUES = {"-m", "--model", "-c", "--ctx-size", "-b", "--batch-size",
                   "--host", "--port", "--alias", "-np", "--parallel", "-lv", "--log-verbosity"}
_SERVING_SWITCHES = {"--metrics", "--slots", "--no-slots", "--jinja", "--no-jinja", "--warmup", "--no-warmup"}


def _runtime_args(argv):
    # Bind every inference-affecting server flag even when perplexity has no
    # corresponding switch. Only the transport address and port are local.
    runtime, models, server = [], [], []
    aliases = {"-c": "--ctx-size", "-b": "--batch-size", "-np": "--parallel", "-lv": "--log-verbosity"}
    args = iter(argv)
    for arg in args:
        option, equal, value = arg.partition("=")
        if option in _RUNTIME_OPTIONS or option in _SERVING_VALUES:
            value = value if equal else next(args, "")
            if not value or value.startswith("--"):
                raise ValueError(f"Missing llama.cpp flag value for {option}")
            if option in ("-m", "--model"):
                models.append(value)
            elif option in _RUNTIME_OPTIONS:
                runtime.extend([_RUNTIME_OPTIONS[option], value])
            elif option not in ("--host", "--port"):
                server.extend([aliases.get(option, option), value])
        elif option in ("--cpu-moe", "-cmoe") and not equal:
            runtime.append("--cpu-moe")
        elif option not in _SERVING_SWITCHES or equal:
            raise ValueError(f"Cannot reproduce llama.cpp setting {arg!r} for held-out perplexity")
        else:
            server.append(option)
    return runtime, models, server


def _perplexity(log, context):
    windows = _PPL_WINDOW.findall(log)
    finals = _PPL_FINAL.findall(log)
    if len(windows) != 1 or len(finals) != 1:
        raise ValueError("llama-perplexity did not produce one completed estimate")
    chunks, reported_context, batch, sequences = map(int, windows[0])
    value, error = map(float, finals[0])
    if (chunks < 2 or reported_context != context or batch != context or sequences != 1
            or not math.isfinite(value) or value < 1 or not math.isfinite(error) or error < 0):
        raise ValueError("llama-perplexity result does not match the pinned single-sequence protocol")
    # Stock llama.cpp's non-strided mode scores next tokens in the second half of each chunk.
    return {"value": value, "token_count": chunks * (context - context // 2 - 1)}


def acquire_quality_evidence(plan, arm, run, benchmark, pins, release_path, arm_id, model, corpus,
                             executable, executable_sha256, context, perplexity_log, *, timeout=3600):
    """Import scored cases and run real perplexity from one arm's custody-pinned inputs."""
    from jiuwenswarm.factory.release import digest_of, problems_of

    if arm not in ("reference", "candidate") or type(context) is not int or context < 4 or context % 2:
        raise ValueError("Specify the planned arm and a positive even context for llama-perplexity")
    task, manifest = gsm8k_accuracy(run, benchmark, pins, certify=True)
    envelope = json.loads(_hashed_bytes(Path(release_path), pins["release"]))
    document = envelope["document"]
    release_digest = digest_of(document)
    if envelope["digest"] != release_digest or problems_of(document):
        raise ValueError("Invalid sealed release for quality evidence")
    launch = document["launch"]["arms"][arm_id]
    expected = plan[arm]
    engine_sha = document["engine"]["executable"]["sha256"]
    model = Path(model).resolve(strict=True)
    ggufs = [row for row in document["pack"]["members"] if row["name"].endswith(".gguf")]
    if len(ggufs) != 1:
        raise ValueError("Initial held-out adapter requires one sealed GGUF per arm")
    model_sha = ggufs[0]["sha256"]
    if (engine_sha != expected["engine_sha256"] or engine_sha != manifest["engine"].get("executable_sha256")
            or model_sha != expected["model_sha256"] or model.stat().st_size != ggufs[0]["size"]
            or list(manifest["checkpoint"]["sha256"].values()) != [model_sha] or digest(model) != model_sha
            or digest_of(launch) != expected["launch_sha256"]):
        raise ValueError("The model, executable or launch differs from the sealed quality arm")
    runtime, models, server = _runtime_args(_managed_launch(manifest, Path(run), release_digest, pins["server_log"]))
    sealed = launch["argv"]
    if sealed and Path(sealed[0]).name == "llama-server":
        sealed = sealed[1:]
    sealed_runtime, sealed_models, sealed_server = _runtime_args(sealed)
    checkpoint = manifest["checkpoint"]
    if (runtime != sealed_runtime or server != sealed_server or len(models) != 1 or models != checkpoint["files"]
            or Path(models[0]).name not in checkpoint["sha256"] or len(sealed_models) > 1
            or any(Path(path).name != Path(ggufs[0]["name"]).name for path in sealed_models)):
        raise ValueError("Observed IFBench model or runtime arguments differ from the sealed launch")
    launch_env = launch.get("env") or {}
    observed_env = manifest["engine"].get("sealed_launch_environment_sha256")
    if digest_of(launch_env) != observed_env:
        raise ValueError("IFBench launch runtime environment differs from its sealed evidence")
    if (any(task[field] != plan[field] for field in ("dataset_sha256", "scorer_sha256"))
            or [row["id"] for row in task["cases"]] != plan["case_ids"]):
        raise ValueError("IFBench scored cases or scorer differ from the held-out plan")

    from jiuwenswarm.factory.lab_quality import ARCHIVE_PROTOCOL
    protocol = plan.get('protocol') or {}
    chunks = protocol.get('chunks')
    if (protocol.get('version') != ARCHIVE_PROTOCOL or protocol.get('context') != context
            or protocol.get('batch') != context or type(chunks) is not int or chunks < 2
            or protocol.get(arm, {}).get('perplexity_sha256') != executable_sha256):
        raise ValueError("Perplexity tool or scoring settings differ from the approved plan")
    corpus = Path(corpus).resolve(strict=True)
    executable = Path(executable).resolve(strict=True)
    if digest(corpus) != plan["corpus_sha256"] or not _SHA.fullmatch(executable_sha256) or digest(executable) != executable_sha256:
        raise ValueError("Perplexity corpus or executable differs from its pin")
    env = {key: value for key, value in os.environ.items() if not key.startswith(LLAMACPP_RUNTIME_ENV_PREFIXES)}
    env.update(launch_env)
    args = [str(executable), "-m", str(model), "-f", str(corpus), "-c", str(context), "-b", str(context),
            "--chunks", str(chunks), *runtime]
    log = Path(perplexity_log)
    with log.open("x", encoding="utf-8") as stream:
        subprocess.run(args, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout, check=True)
    perplexity = _perplexity(log.read_text(encoding="utf-8"), context)
    if perplexity["token_count"] != plan["corpus_token_count"] or perplexity["token_count"] != chunks * (context // 2 - 1):
        raise ValueError("Perplexity scored token count differs from the held-out plan")
    return {"identity": expected, "protocol_sha256": digest_of(protocol), **task,
            "corpus_sha256": plan["corpus_sha256"], "perplexity": perplexity}


def acquire_quality_pair(plan, sources, output):
    """Acquire both arms with one corpus and context before producing normalized inputs."""
    from jiuwenswarm.factory.lab_quality import normalize_quality_plan

    plan = normalize_quality_plan(plan)
    output = Path(output)
    if output.exists():
        raise FileExistsError(output)
    logs = {arm: output.with_name(f"{output.stem}.{arm}.perplexity.log") for arm in ("reference", "candidate")}
    if any(log.exists() for log in logs.values()):
        raise ValueError("Select a new output name to retain both perplexity logs")
    result = {
        arm: acquire_quality_evidence(
            plan, arm, **sources[arm], corpus=sources["corpus"], context=sources["context"],
            perplexity_log=logs[arm], timeout=sources.get("timeout", 3600),
        )
        for arm in logs
    }
    with output.open("x", encoding="utf-8") as stream:
        json.dump(result, stream, indent=2, allow_nan=False)
        stream.write("\n")
    return result
