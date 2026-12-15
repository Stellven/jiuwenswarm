"""Native, paired GSM8K and perplexity measurements for admitted Bluezone arms."""

from contextlib import contextmanager
from io import BytesIO
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler, Request

from .bundle import digest
from .engine import LLAMACPP_RUNTIME_ENV_PREFIXES
from .quality import _perplexity, _runtime_args


def panel(settings):
    """Freeze question identities and the full scoring protocol before either launch."""
    from jiuwenswarm.factory.lab_quality import NATIVE_PROTOCOL
    from jiuwenswarm.factory.release import digest_of
    from jiuwenswarm.lab_agent import gsm8k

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
    protocol = dict(version=NATIVE_PROTOCOL, gpu_uuid=settings['gpu_uuid'], context=context,
                    chunks=chunks, batch=context, max_tokens=limit)
    for role in ('reference', 'candidate'):
        arm = settings[role]
        protocol[role] = dict(perplexity_sha256=arm['perplexity_sha256'], libraries=arm['libraries'])
    scorer = _scorer(protocol, limit)
    pins = dict(protocol=protocol, case_ids=[f'gsm8k:{i}' for i in indices], dataset_sha256=digest_of(samples),
                scorer_sha256=digest_of(scorer), corpus_sha256=settings['corpus_sha256'],
                corpus_token_count=chunks * (context // 2 - 1))
    return pins, list(zip(samples, rows, strict=True))


def _scorer(protocol, limit):
    from jiuwenswarm.lab_agent import gsm8k

    return dict(version=gsm8k.VERSION, source=digest(Path(gsm8k.__file__)), max_tokens=limit,
                adapter=digest(Path(__file__)), protocol=protocol)


def _launch_args(argv, first):
    """Keep the sealed launch intact for hashing. The adapter supplies the admitted path once."""
    flags, models, _ = _runtime_args(argv)
    if any(arg.partition('=')[0] in ('--host', '--port') for arg in argv):
        raise ValueError('The native adapter owns the loopback address')
    model_flags = [i for i, arg in enumerate(argv) if arg.partition('=')[0] in ('-m', '--model')]
    if model_flags:
        index = model_flags[0]
        if (len(model_flags) != 1 or models != ['{pack}/' + first]
                or argv[index:index + 2] != ['-m', models[0]]):
            raise ValueError('The native launch must pin only the admitted pack model')
        argv = argv[:index] + argv[index + 2:]
    return argv, flags


def _perplexity_command(tool, model, corpus, protocol, flags):
    context = str(protocol['context'])
    return [str(tool), '-m', str(model), '-f', str(corpus), '-c', context, '-b', context,
            '--chunks', str(protocol['chunks']), *flags]


def _server_command(binary, model, argv, port):
    return [str(binary), '-m', str(model), *argv, '--host', '127.0.0.1', '--port', str(port), '--no-webui']


def _verify_samples(data, plan, cases):
    from jiuwenswarm.factory.release import digest_of
    from jiuwenswarm.lab_agent import gsm8k

    protocol = plan['protocol']
    limit = protocol.get('max_tokens')
    if (type(limit) is not int or not 1 <= limit <= 2048
            or digest_of(_scorer(protocol, limit)) != plan['scorer_sha256']):
        raise ValueError('Unverified native GSM8K scoring configuration')
    samples = []
    for line, case_id, case in zip(BytesIO(data), plan['case_ids'], cases, strict=True):
        row = json.loads(line)
        sample = dict(index=row['index'], row_sha256=gsm8k.row_identity(row['reference']))
        score = gsm8k.evaluate(row, sample, protocol)
        if (case_id != f"gsm8k:{sample['index']}" or row['score'] != score
                or case != dict(id=case_id, correct=score['correct'])):
            raise ValueError('Native GSM8K case or score differs from the raw response')
        samples.append(sample)
    if digest_of(samples) != plan['dataset_sha256']:
        raise ValueError('Native GSM8K references differ from the pinned panel')


def _log_command(data):
    line, _, body = data.partition(b'\n')
    cmd = json.loads(line)
    if not isinstance(cmd, list) or not cmd or not all(isinstance(arg, str) and arg for arg in cmd):
        raise ValueError('Expected a native command in the measurement log')
    return cmd, body.decode('utf-8')


def verify_logs(plan, evidence, launch, first, logs):
    """Replay scoring from the collected bytes without reading any worker paths."""
    protocol = plan['protocol']
    argv, flags = _launch_args(launch['argv'], first)
    server, output = _log_command(logs['server.log'])
    tool, results = _log_command(logs['perplexity.log'])
    if len(server) < 8 or len(tool) < 5 or not server[-2].isdigit() or not 0 < int(server[-2]) <= 65535:
        raise ValueError('Incomplete native command log')
    model = server[2]
    if (Path(model).name != first or server != _server_command(server[0], model, argv, server[-2])
            or tool != _perplexity_command(tool[0], model, tool[4], protocol, flags)):
        raise ValueError('Native measurement commands differ from the admitted launch')
    devices = [json.loads(line) for line in output.splitlines() if line.startswith('{"pid":')]
    if (len(devices) != 1 or devices[0].get('gpu_uuid') != protocol['gpu_uuid']
            or type(devices[0].get('pid')) is not int or devices[0]['pid'] <= 0):
        raise ValueError('Missing native server GPU observation')
    measured = _perplexity(results, protocol['context'])
    if measured != evidence['perplexity'] or measured['token_count'] != plan['corpus_token_count']:
        raise ValueError('Native perplexity differs from the raw measurement')
    _verify_samples(logs['samples.jsonl'], plan, evidence['cases'])


def _bounded(deadline, seconds):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise TimeoutError('Quality measurement deadline expired')
    return min(seconds, remaining)


# Set PR_SET_PDEATHSIG in a fresh interpreter, never in a threaded Manager's preexec_fn.
# The descriptor also holds the flock across exec and until the child actually exits.
_EXEC = """
import ctypes, os, signal, sys
if ctypes.CDLL(None).prctl(1, signal.SIGKILL, 0, 0, 0) or os.getppid() != int(sys.argv[1]):
    sys.exit(125)
os.execv(sys.argv[2], sys.argv[2:])
"""


def _check_stop(settings):
    stop = settings.get('_stop')
    if stop is not None and stop.is_set():
        raise InterruptedError('Quality worker stopping')


@contextmanager
def _child(command, env, stream, settings):
    _check_stop(settings)
    leases = settings['_leases']
    if not leases:
        raise ValueError('Quality process needs an active GPU lease')
    proc = subprocess.Popen([sys.executable, '-I', '-S', '-c', _EXEC, str(os.getpid()), *command],
                            stdout=stream, stderr=subprocess.STDOUT, env=env,
                            pass_fds=leases, start_new_session=True)
    try:
        yield proc
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        proc.wait()


def _on_gpu(proc, expected, deadline):
    devices = subprocess.check_output(
        ['nvidia-smi', '--query-compute-apps=pid,gpu_uuid', '--format=csv,noheader,nounits'],
        timeout=_bounded(deadline, 15), text=True)
    actual = {gpu.strip() for line in devices.splitlines() if ',' in line
              for pid, gpu in [line.split(',', 1)] if pid.strip() == str(proc.pid)}
    if actual and actual != {expected}:
        raise RuntimeError('Quality process used a different physical GPU')
    return bool(actual)


def _environment(settings, arm):
    from jiuwenswarm.factory import bluezone_runtime as runtime

    binary, tool = (Path(arm[key]).resolve(strict=True) for key in ('server', 'perplexity'))
    cuda = Path(settings['cuda_root']).resolve(strict=True)
    app = binary.parent
    if tool.parent != app:
        raise ValueError('Each quality tool must use its own admitted runtime directory')
    libs = arm['libraries']
    runtime.verify_libraries(binary, {k: v for k, v in libs.items() if not k.startswith('cuda/')}, include_lib=True)
    if runtime.cuda_library_manifest(cuda) != {k: v for k, v in libs.items() if k.startswith('cuda/')}:
        raise ValueError('Quality runtime differs from the admitted manifest')
    launch_env = arm['launch']['env']
    if any(not k.startswith(LLAMACPP_RUNTIME_ENV_PREFIXES) or k.startswith('LLAMA_ARG_') for k in launch_env):
        raise ValueError('Native quality launch accepts only llama.cpp runtime variables')
    env = {k: v for k, v in os.environ.items() if not k.startswith((*LLAMACPP_RUNTIME_ENV_PREFIXES, 'LD_'))
           and k != 'NVIDIA_VISIBLE_DEVICES'}
    paths = [cuda / 'lib64', app, app / 'lib']
    env.update(launch_env, CUDA_VISIBLE_DEVICES=settings['gpu_uuid'], CUDA_DEVICE_ORDER='PCI_BUS_ID',
               LD_LIBRARY_PATH=os.pathsep.join(str(path) for path in paths if path.is_dir()))
    return env


@contextmanager
def _server(binary, model, argv, env, log, deadline, settings, observe):
    # A single local inference process, with no web UI and no external proxy.
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    url = f'http://127.0.0.1:{port}'
    opener = build_opener(ProxyHandler({}))
    command = _server_command(binary, model, argv, port)
    with log.open('x', encoding='utf-8') as stream:
        stream.write(json.dumps(command) + '\n')
        stream.flush()
        with _child(command, env, stream, settings) as proc:
            ready = min(deadline, time.monotonic() + 180)
            while True:
                _check_stop(settings)
                if proc.poll() is not None:
                    raise RuntimeError(f'Quality server exited with code {proc.returncode}')
                timeout = _bounded(ready, 2)
                try:
                    with opener.open(url + '/health', timeout=timeout) as response:
                        if response.status == 200 and proc.poll() is None:
                            break
                except OSError:
                    time.sleep(0.2)

            from .quality_audit import listener
            listener(proc.pid, port)
            if not _on_gpu(proc, settings['gpu_uuid'], deadline):
                raise RuntimeError('Quality server was not observed on the selected physical GPU')
            observe(proc, 'server')
            print(json.dumps(dict(pid=proc.pid, gpu_uuid=env['CUDA_VISIBLE_DEVICES'])), file=stream, flush=True)

            def complete(payload):
                _check_stop(settings)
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
            listener(proc.pid, port)
            observe(proc, 'server')


def measure(settings, arm, model, identity, directory, deadline):
    """Run the exact admitted launch. Never derive scores from throughput or prefix parity."""
    from jiuwenswarm.factory import bluezone_runtime as runtime
    from jiuwenswarm.factory.release import digest_of
    from jiuwenswarm.lab_agent import gsm8k

    pins, questions = panel(settings)
    launch = arm['launch']
    binary = Path(arm['server']).resolve(strict=True)
    tool = Path(arm['perplexity']).resolve(strict=True)
    if (digest_of(launch) != identity['launch_sha256'] or digest(binary) != identity['engine_sha256']
            or digest(tool) != arm['perplexity_sha256'] or digest(model) != identity['model_sha256']):
        raise ValueError('Native quality inputs changed after admission')
    mounts = launch.get('mounts', [])
    if (set(launch) - {'argv', 'env', 'mounts'} or len(mounts) > 1
            or any(mount.get('role') != 'pack' or mount.get('readonly') is not True for mount in mounts)):
        raise ValueError('Native quality supports only the admitted read-only model pack')
    argv, flags = _launch_args(launch['argv'], model.name)
    env = _environment(settings, arm)
    traces, digests = {}, {}

    def observe(proc, kind):
        path, sha = (binary, identity['engine_sha256']) if kind == 'server' else (tool, arm['perplexity_sha256'])
        trace = runtime.loaded_libraries(proc.pid, path, Path(settings['cuda_root']), arm['libraries'], digests=digests)
        runtime.verify_trace(trace, arm['libraries'], sha)
        traces.setdefault(kind, {}).update(trace)

    cases = []
    with _server(binary, model, argv, env, directory / 'server.log', deadline, settings, observe) as complete:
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
    cmd = _perplexity_command(tool, model, settings['corpus'], pins['protocol'], flags)
    log = directory / 'perplexity.log'
    with log.open('x', encoding='utf8') as stream:
        print(json.dumps(cmd), file=stream, flush=True)
        with _child(cmd, env, stream, settings) as proc:
            while proc.poll() is None:
                _check_stop(settings)
                _bounded(deadline, 3600)
                if 'perplexity' not in traces and _on_gpu(proc, settings['gpu_uuid'], deadline):
                    observe(proc, 'perplexity')
                time.sleep(0.1)
            if proc.returncode:
                raise subprocess.CalledProcessError(proc.returncode, cmd)
            if 'perplexity' not in traces:
                raise RuntimeError('No verified GPU runtime for the perplexity process')
    perplexity = _perplexity(log.read_text(encoding='utf8'), context)
    if (perplexity['token_count'] != pins['corpus_token_count']
            or digest(Path(settings['corpus'])) != pins['corpus_sha256']):
        raise ValueError('Perplexity does not cover the pinned corpus and token count')
    return dict(identity=identity, cases=cases, runtime=traces, protocol_sha256=digest_of(pins['protocol']),
                perplexity=perplexity, gpu_uuid=settings['gpu_uuid'],
                files={name: digest(directory / name) for name in ('samples.jsonl', 'perplexity.log', 'server.log')},
                **{name: pins[name] for name in ('dataset_sha256', 'scorer_sha256', 'corpus_sha256')})
