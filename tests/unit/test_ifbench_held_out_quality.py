import json
from pathlib import Path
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
    server = dict(run_id='held-out', upstream='http://127.0.0.1:8080', pid=22, socket='47',
                  executable_sha256=engine_sha)
    events = []
    for row in rows:
        text = '#### ' + row['filtered_resps'][0]
        row['resps'] = [[text]]
        events.append(dict(benchmark='gsm8k_sample', request_id=str(row['doc_id']), ok=True, http_status=200,
                           endpoint='/v1/completions', managed_server=server, upstream=server['upstream'],
                           request={'prompt': row['arguments']['gen_args_0']['arg_0']}, text=text))
    audit = run / "requests.jsonl"
    audit.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
    report = json.loads((run / "report.json").read_bytes())
    pins["report"] = _dump(run / "report.json", dict(report, managed_server=server, requests_sha256=digest(audit)))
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
        "protocol": dict(version="ifbench-ppl/2", context=64, batch=64, chunks=2,
                         candidate=dict(perplexity_sha256=digest(executable))),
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
        assert argv[-4:] == ["--chunks", "2", "-ctk", "q8_0"]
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


@pytest.mark.parametrize("observed", [["-c", "2048", "--jinja"], ["--ctx-size=8192", "--no-jinja"]])
def test_changed_server_settings_do_not_inherit_the_sealed_launch(acquired_arm, observed, monkeypatch):
    plan, args, _ = acquired_arm
    release = json.loads(args["release_path"].read_bytes())["document"]
    arm = release["launch"]["arms"]["engine"]
    arm["argv"].extend(["-c", "8192", "--jinja"])
    release["launch"] = launch_section({"engine": arm})
    plan["candidate"]["launch_sha256"] = digest_of(arm)
    pins = args["pins"]
    pins["release"] = _dump(args["release_path"], dict(document=release, digest=digest_of(release)))
    manifest_path = args["run"] / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["release_digest"] = digest_of(release)
    command = manifest["engine"]["command"]
    command.extend(observed)
    pins["manifest"] = _dump(manifest_path, manifest)
    log = args["run"] / "server.log"
    log.write_text("$ " + shlex.join(command) + "\n", encoding="utf-8")
    pins["server_log"] = digest(log)
    monkeypatch.setattr(quality.subprocess, "run", lambda *a, **kw: pytest.fail("must reject before scoring"))
    with pytest.raises(ValueError, match="differ from the sealed launch"):
        quality.acquire_quality_evidence(plan, "candidate", **args)


def test_managed_launch_hash_preserves_budget_probe_config(acquired_arm, tmp_path, monkeypatch):
    from benchmarks.ifbench import run as bench

    _, args, _ = acquired_arm
    cfg = tmp_path / "budget.toml"
    cfg.write_text("""reuse_probe_for_budget = true
portable_paths = true
[server]
command = ["llama-server"]
base_url = "http://127.0.0.1:5175"
[checkpoint]
path = "test.gguf"
[generation]
[sets.compact]
time_budget_min = 60
budget = {}
benchmarks = []
""", encoding="utf-8")
    (tmp_path / "test.gguf").write_bytes(b"GGUF fixture")
    monkeypatch.setenv("FACTORY_LAB_RELEASE", str(args["release_path"]))
    monkeypatch.setattr(bench, "sh", lambda *a, **kw: "fixture")
    monkeypatch.setattr(bench, "meminfo_gib", lambda: {})
    monkeypatch.setattr(bench, "machine_static", lambda *a, **kw: [])

    def cache_lookup(*args, **kwargs):
        raise RuntimeError("reached the budget probe")

    monkeypatch.setattr(bench, "matching_probe", cache_lookup)
    monkeypatch.setattr(bench.Server, "start", lambda *a: pytest.fail("must query budget before server start"))
    with pytest.raises(RuntimeError, match="reached the budget probe"):
        bench.run(str(cfg), "compact", str(tmp_path))


@pytest.mark.parametrize("change", ["other_endpoint", "different_pid", "missing", "duplicate", "answer",
                                     "tool", "context", "old_plan", "settings"])
def test_archive_must_match_managed_server_and_approved_protocol(acquired_arm, change, monkeypatch):
    plan, args, _ = acquired_arm
    run = args['run']
    audit = run / 'requests.jsonl'
    events = [json.loads(line) for line in audit.read_bytes().splitlines()]
    if change == 'other_endpoint':
        events[0]['upstream'] = 'http://127.0.0.1:1234'
    if change == 'different_pid':
        events[0]['managed_server']['pid'] += 1
    if change == 'missing':
        events.pop()
    if change == 'duplicate':
        events.append(events[0])
    if change == 'answer':
        events[0]['text'] = '#### 12345'
    if change == 'tool':
        args['executable'].write_bytes(b'other')
        args['executable_sha256'] = digest(args['executable'])
    if change == 'context':
        args['context'] = 4  # 62 chunks at context 4 could produce the same token count.
    if change == 'old_plan':
        del plan['protocol']
    if change == 'settings':
        plan['protocol']['batch'] = 32
    audit.write_text(''.join(json.dumps(event) + '\n' for event in events))
    report = json.loads((run / 'report.json').read_bytes())
    args['pins']['report'] = _dump(run / 'report.json', dict(report, requests_sha256=digest(audit)))
    monkeypatch.setattr(quality.subprocess, 'run', lambda *a, **kw: pytest.fail('unexpected scoring'))
    with pytest.raises(ValueError):
        quality.acquire_quality_evidence(plan, 'candidate', **args)


def test_audit_records_the_actual_managed_listener_and_completion(tmp_path):
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import os
    import sys
    import threading
    from urllib.request import Request, urlopen

    from benchmarks.ifbench import proxy, quality_audit

    if sys.platform != 'linux':
        pytest.skip('Native Bluezone listener check')

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"choices":[{"text":"#### 18"}]}')

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        port = server.server_port
        upstream = f'http://127.0.0.1:{port}'
        manifest = dict(run_id='real-listener', engine=dict(command=[sys.executable, '--port', str(port)]))
        binding = quality_audit.managed_server(manifest, os.getpid(), upstream)
        assert binding['executable_sha256'] == digest(Path(sys.executable))
        assert quality_audit.managed_server(manifest, os.getpid(), upstream + '0') is None
        assert quality_audit.managed_server(manifest, os.getppid(), upstream) is None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        path = tmp_path / 'requests.jsonl'
        relay, url = proxy.start(upstream, {}, capture_path=path, managed_server=binding)
        try:
            relay.benchmark = 'gsm8k'
            request = Request(url + '/v1/completions', data=b'{"prompt":"Question"}',
                              headers={'Content-Type': 'application/json'})
            with urlopen(request, timeout=5) as result:
                assert json.loads(result.read())['choices'][0]['text'] == '#### 18'
            row = json.loads(path.read_bytes())
            assert row['managed_server'] == binding and row['upstream'] == upstream
            assert row['text'] == '#### 18' and row['benchmark'] == 'gsm8k'
        finally:
            relay.shutdown()
            relay.server_close()
            server.shutdown()
