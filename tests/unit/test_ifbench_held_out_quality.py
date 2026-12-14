import json
import shlex
import subprocess

import pytest

from benchmarks.ifbench import quality
from benchmarks.ifbench.bundle import digest
from jiuwenswarm.factory.release import digest_of, launch_section, make, pack_section


def _dump(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    return digest(path)


@pytest.fixture
def acquired_arm(tmp_path):
    model = tmp_path / "granite.gguf"
    model.write_bytes(b"GGUF fixture")
    corpus = tmp_path / "held-out.txt"
    corpus.write_text("held-out text", encoding="utf-8")
    executable = tmp_path / "llama-perplexity"
    executable.write_bytes(b"perplexity executable fixture")
    pack, _ = pack_section(files=[model])
    launch = launch_section({"engine": {"argv": ["-ctk", "q8_0"], "env": {"FACTORY_FIXTURE": "1"}}})
    engine_sha = "e" * 64
    release, release_sha = make(
        pack=pack, launch=launch, engine={"manifest": {"digest": "sha256:" + "c" * 64},
                                         "executable": {"path": "/bin/llama-server", "sha256": engine_sha}},
    )
    release_file = tmp_path / "release.json"
    release_pin = _dump(release_file, {"document": release, "digest": release_sha})
    argv = ["llama-server", "-m", str(model), "--host", "127.0.0.1", "-ctk", "q8_0"]
    run = tmp_path / "run"
    bench = run / "bench/gsm8k_sample"
    bench.mkdir(parents=True)
    manifest = {
        "run_id": "held-out", "release_digest": release_sha,
        "engine": {"command": argv, "executable_sha256": engine_sha,
                   "sealed_launch_environment_sha256": digest_of({"FACTORY_FIXTURE": "1"})},
        "checkpoint": {"files": [str(model)], "sha256": {model.name: digest(model)}},
    }
    pins = {
        "manifest": _dump(run / "manifest.json", manifest),
        "report": _dump(run / "report.json", {
            "run_id": "held-out", "status": "completed", "comparable": True,
            "benchmarks": [{"benchmark": "gsm8k_sample", "outcome": "ok", "returncode": 0,
                            "scores": {"gsm8k exact_match,strict-match": 0.5}}],
        }),
        "release": release_pin,
    }
    (run / "server.log").write_text(f"$ {shlex.join(argv)}\n", encoding="utf-8")
    pins["server_log"] = digest(run / "server.log")
    rows = []
    for number, answer in enumerate(("18", "20")):
        document = {"question": f"Case {number}", "answer": "#### 18"}
        question, target = f"Question {number}", document["answer"]
        rows.append({
            "doc_id": number, "doc": document, "target": target, "filter": "strict-match",
            "arguments": {"gen_args_0": {"arg_0": question}}, "filtered_resps": [answer],
            "doc_hash": quality._sha_text(json.dumps(document, ensure_ascii=False, indent=2)),
            "prompt_hash": quality._sha_text(question), "target_hash": quality._sha_text(target),
            "metrics": ["exact_match"], "exact_match": int(answer == "18"),
        })
    sample_path = bench / "samples_gsm8k_fixture.jsonl"
    sample_path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
    pins["samples"] = digest(sample_path)
    pins["results"] = _dump(bench / "results_fixture.json", {
        "results": {"gsm8k": {"exact_match,strict-match": 0.5}}, "n-samples": {"gsm8k": {"effective": 2}},
        "lm_eval_version": "0.4.13", "versions": {"gsm8k": 3}, "n-shot": {"gsm8k": 5},
        "configs": {"gsm8k": {
            "dataset_path": "openai/gsm8k", "dataset_name": "main", "test_split": "test",
            "metric_list": [{"metric": "exact_match", "regexes_to_ignore": quality._IGNORE,
                             "ignore_case": True, "ignore_punctuation": False}],
            "filter_list": [{"name": "strict-match", "filter": [{"function": "regex", "regex_pattern": r"#### (\d+)"}]}],
        }},
        "task_hashes": {"gsm8k": quality._sha_text("".join(
            row[key] for row in rows for key in ("doc_hash", "prompt_hash", "target_hash")
        ))},
    })
    task, _ = quality.gsm8k_accuracy(run, "gsm8k_sample", pins)
    plan = {
        "candidate": {"candidate_id": "arm-fixture", "engine_sha256": engine_sha,
                      "model_sha256": digest(model), "launch_sha256": digest_of(launch["arms"]["engine"])},
        "dataset_sha256": task["dataset_sha256"], "scorer_sha256": task["scorer_sha256"],
        "case_ids": [row["id"] for row in task["cases"]], "corpus_sha256": digest(corpus), "corpus_token_count": 62,
    }
    args = dict(run=run, benchmark="gsm8k_sample", pins=pins, release_path=release_file, arm_id="engine",
                model=model, corpus=corpus, executable=executable, executable_sha256=digest(executable),
                context=64, perplexity_log=tmp_path / "perplexity.log")
    return plan, args, sample_path


@pytest.mark.parametrize("failure", [None, "tokens", "digest", "score", "launch", "extra_runtime_environment"])
def test_acquisition_verifies_retained_cases_and_actual_perplexity_output(acquired_arm, monkeypatch, failure):
    plan, args, samples = acquired_arm
    if failure == "tokens":
        plan["corpus_token_count"] += 1
    if failure == "digest":
        samples.write_text("{}\n", encoding="utf-8")
    if failure == "score":
        rows = [json.loads(line) for line in samples.read_text().splitlines()]
        rows[0]["exact_match"] = 0
        samples.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")
        args["pins"]["samples"] = digest(samples)
    if failure == "launch":
        args["pins"]["server_log"] = "0" * 64
    if failure == "extra_runtime_environment":
        path = args["run"] / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest["engine"]["sealed_launch_environment_sha256"] = digest_of({
            "FACTORY_FIXTURE": "1", "GGML_CUDA_DISABLE_GRAPHS": "1",
        })
        args["pins"]["manifest"] = _dump(path, manifest)

    monkeypatch.setenv("LLAMA_ARG_N_GPU_LAYERS", "0")
    monkeypatch.setenv("GGML_CUDA_DISABLE_GRAPHS", "1")

    def execute(argv, *, env, stdout, stderr, timeout, check):
        assert argv[-2:] == ["-ctk", "q8_0"]
        assert env["FACTORY_FIXTURE"] == "1" and stderr == subprocess.STDOUT and check
        assert "LLAMA_ARG_N_GPU_LAYERS" not in env and "GGML_CUDA_DISABLE_GRAPHS" not in env
        stdout.write("perplexity: calculating perplexity over 2 chunks, n_ctx=64, batch_size=64, n_seq=1\n")
        stdout.write("Final estimate: PPL = 7.0123 +/- 0.12345\n")

    monkeypatch.setattr(quality.subprocess, "run", execute)
    expected = {"tokens": "token count", "digest": "Artifact digest", "score": "inconsistent",
                "launch": "Artifact digest", "extra_runtime_environment": "runtime environment"}.get(failure)
    if expected:
        with pytest.raises(ValueError, match=expected):
            quality.acquire_quality_evidence(plan, "candidate", **args)
        return
    evidence = quality.acquire_quality_evidence(plan, "candidate", **args)
    assert evidence["identity"] == plan["candidate"]
    assert evidence["cases"] == [{"id": "gsm8k:0", "correct": True}, {"id": "gsm8k:1", "correct": False}]
    assert evidence["perplexity"] == {"value": 7.0123, "token_count": 62}
