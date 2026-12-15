"""Native, paired GSM8K and perplexity measurements for admitted Bluezone arms."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import socket
import subprocess
import time
from urllib.request import build_opener, ProxyHandler, Request

from jiuwenswarm.factory.release import digest_of
from jiuwenswarm.lab_agent import gsm8k
from .bundle import digest
from .engine import LLAMACPP_RUNTIME_ENV_PREFIXES
from .quality import _perplexity, _runtime_args


def panel(settings):
    """Freeze question identities and the full scoring protocol before either launch."""
    indices = settings['indices']
    limit = settings['max_tokens']
    if (not isinstance(indices, list) or not 1 <= len(indices) <= gsm8k.TOTAL_ROWS
            or len(set(indices)) != len(indices) or type(limit) is not int or not 1 <= limit <= 2048):
        raise ValueError('Supply distinct GSM8K test indices and a bounded generation limit')
    dataset = Path(settings['dataset'])
    rows = []
    for start in range(0, len(indices), gsm8k.MAX_ROWS):
        batch = indices[start:start + gsm8k.MAX_ROWS]
        rows.extend(gsm8k.selected(dataset, batch))
    samples = [dict(index=i, row_sha256=gsm8k.row_identity(row)) for i, row in zip(indices, rows, strict=True)]
    context, chunks = settings['context'], settings['chunks']
    if (type(context) is not int or context % 2 or not 32 <= context <= 8192
            or type(chunks) is not int or not 2 <= chunks <= 1024):
        raise ValueError('Expected a bounded even perplexity context and at least two chunks')
    corpus = Path(settings['corpus'])
    if digest(corpus) != settings['corpus_sha256']:
        raise ValueError('Wrong held-out corpus')
    scorer = dict(version=gsm8k.VERSION, source=digest(Path(gsm8k.__file__)), max_tokens=limit,
                  adapter=digest(Path(__file__)),
                  context=context, chunks=chunks, perplexity=settings['perplexity_sha256'])
    pins = dict(case_ids=[f'gsm8k:{i}' for i in indices], dataset_sha256=digest_of(samples),
                scorer_sha256=digest_of(scorer), corpus_sha256=settings['corpus_sha256'],
                corpus_token_count=chunks * (context // 2 - 1))
    return pins, list(zip(samples, rows, strict=True))


def _bounded(deadline, seconds):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Quality measurement deadline expired')
    return min(seconds, remaining)


@contextmanager
def _server(binary, model, argv, env, log, deadline):
    # A single local inference process, with no web UI and no external proxy.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    opener = build_opener(ProxyHandler({}))
    command = [str(binary), '-m', str(model), *argv, '--host', '127.0.0.1', '--port', str(port), '--no-webui']
    with log.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(command) + '\n')
        stream.flush()
        proc = subprocess.Popen(command, stdout=stream, stderr=subprocess.STDOUT, env=env)
        try:
            ready = min(deadline, time.monotonic() + 180)
            while True:
                if proc.poll() is not None:
                    raise RuntimeError(f'Quality server exited with code {proc.returncode}')
                timeout = _bounded(ready, 2)
                try:
                    with opener.open(url + '/health', timeout=timeout) as response:
                        if response.status == 200 and proc.poll() is None:
                            break
                except OSError:
                    time.sleep(0.2)

            devices = subprocess.check_output(
                ['nvidia-smi', '--query-compute-apps=pid,gpu_uuid', '--format=csv,noheader,nounits'],
                timeout=_bounded(deadline, 15), text=True)
            actual = {gpu.strip() for line in devices.splitlines() if ',' in line
                      for pid, gpu in [line.split(',', 1)] if pid.strip() == str(proc.pid)}
            if actual != {env['CUDA_VISIBLE_DEVICES']}:
                raise RuntimeError('Quality server was not observed on the selected physical GPU')
            print(json.dumps(dict(pid=proc.pid, gpu_uuid=env['CUDA_VISIBLE_DEVICES'])), file=stream, flush=True)

            def complete(payload):
                if proc.poll() is not None:
                    raise RuntimeError('Quality server stopped')
                req = Request(url + '/completion', data=json.dumps(payload).encode(),
                              headers={'Content-Type': 'application/json'})
                with opener.open(req, timeout=_bounded(deadline, 120)) as response:
                    result = json.loads(response.read(4 << 20))
                if proc.poll() is not None or result.get('error'):
                    raise RuntimeError('Quality completion failed')
                return result

            yield complete
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def measure(settings, arm, model, identity, directory, deadline):
    """Run the exact admitted launch. Never derive scores from throughput or prefix parity."""
    pins, questions = panel(settings)
    launch = arm['launch']
    binary = Path(arm['server'])
    tool = Path(settings['perplexity'])
    if (digest_of(launch) != identity['launch_sha256'] or digest(binary) != identity['engine_sha256']
            or digest(tool) != settings['perplexity_sha256'] or digest(model) != identity['model_sha256']):
        raise ValueError('Native quality inputs changed after admission')
    mounts = launch.get('mounts', [])
    if (set(launch) - {'argv', 'env', 'mounts'} or len(mounts) > 1
            or any(mount.get('role') != 'pack' or mount.get('readonly') is not True for mount in mounts)):
        raise ValueError('Native quality supports only the admitted read-only model pack')
    argv = launch['argv']
    runtime, models, _ = _runtime_args(argv)
    if models or any(a.split('=')[0] in ('--host', '--port') for a in argv):
        raise ValueError('The native adapter owns the admitted model and loopback address')
    env = {k: v for k, v in os.environ.items() if not k.startswith(LLAMACPP_RUNTIME_ENV_PREFIXES)}
    if any(not k.startswith(LLAMACPP_RUNTIME_ENV_PREFIXES) for k in launch['env']):
        raise ValueError('Native quality launch accepts only llama.cpp runtime variables')
    env.update(launch['env'], CUDA_VISIBLE_DEVICES=settings['gpu_uuid'])
    cases = []
    with _server(binary, model, argv, env, directory / 'server.log', deadline) as complete:
        with (directory / 'samples.jsonl').open('x', encoding='utf8') as samples:
            for sample, row in questions:
                payload = gsm8k.payload(row['question'], settings['max_tokens'])
                response = complete(payload)
                record = dict(index=sample['index'], reference=row, request=payload, response=response)
                score = gsm8k.evaluate(record, sample, settings)
                cases.append(dict(id=f"gsm8k:{sample['index']}", correct=score['correct']))
                samples.write(json.dumps(dict(record, score=score), ensure_ascii=False) + '\n')
                samples.flush()
    context = settings['context']
    cmd = [str(tool), '-m', str(model), '-f', settings['corpus'], '-c', str(context), '-b', str(context),
           '--chunks', str(settings['chunks']), *runtime]
    log = directory / 'perplexity.log'
    with log.open('x', encoding='utf8') as stream:
        print(json.dumps(cmd), file=stream, flush=True)
        subprocess.run(cmd, env=env, stdout=stream, stderr=subprocess.STDOUT,
                       timeout=_bounded(deadline, 3600), check=True)
    perplexity = _perplexity(log.read_text(encoding='utf8'), context)
    if (perplexity['token_count'] != pins['corpus_token_count']
            or digest(Path(settings['corpus'])) != pins['corpus_sha256']):
        raise ValueError('Perplexity does not cover the pinned corpus and token count')
    return dict(identity=identity, cases=cases, perplexity=perplexity, gpu_uuid=settings['gpu_uuid'],
                files={name: digest(directory / name) for name in ('samples.jsonl', 'perplexity.log', 'server.log')},
                **{name: pins[name] for name in ('dataset_sha256', 'scorer_sha256', 'corpus_sha256')})
