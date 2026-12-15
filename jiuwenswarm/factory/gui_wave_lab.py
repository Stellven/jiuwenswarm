"""Bluezone's paired, two-tier greedy parity and throughput measurements."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
from functools import lru_cache
import json
import math
import os
import socket
import struct
from statistics import mean, median
import subprocess
import sys
import time
from threading import Event, Thread
from urllib.request import Request
from pathlib import Path

from .capability_capsules.cuda_op_timer.run import HTTP, _fetch
from .gui_wave_isolation import gpu_locks, lab_python

PORT = 5175
_LONG_CONTEXT_DOC = "\n".join(
    f"[Section {i:02d}] Subsystem Telemetry & Kernel Scheduling Note {i}: "
    f"On Ada Lovelace (sm_89, 736 GB/s GDDR6X, 64 MiB L2), hybrid Mamba2 + GQA + sparse MoE inference "
    f"transitions from compute-bound prefill at batch sizes >= 512 tokens to memory-bandwidth-bound decode "
    f"at batch size 1. Layer {i} routes each token to top-K=6 experts out of 64 (active weight footprint "
    f"~1.0B parameters) while maintaining a fixed-size recurrent Mamba2 state tensor alongside grouped-query "
    f"attention KV blocks. Quantizing KV caches from FP16 to Q8_0 cuts attention bandwidth by ~48% but "
    f"requires Flash Attention kernels to avoid dequantization stalls. Speculative decoding via ngram-cache "
    f"achieves 1.4x-2.2x effective decode throughput on repetitive code or structured schemas only when "
    f"Mamba2 recurrent state supports exact sequence-position rollback on rejected draft tokens."
    for i in range(1, 8)
)

WORKLOADS = [
    {
        "id": "code_gen",
        "name": "Code Generation (C++/CUDA)",
        "tier": 1,
        "n_predict": 192,
        "prompt": (
            "Write a clean, self-contained CUDA C++ kernel and host launcher for a fused RMSNorm + SiLU-gated "
            "epilogue operating on FP16 activations with float32 accumulation, using warp shuffle reductions "
            "and vectorized half2 loads. Include boundary checks and brief inline comments."
        ),
    },
    {
        "id": "reasoning_long",
        "name": "Systems Reasoning (256 tok)",
        "tier": 1,
        "n_predict": 256,
        "prompt": (
            "A hybrid Mamba2 + sparse MoE model with 1.0B active parameters runs on an RTX 4080 SUPER "
            "(736 GB/s GDDR6X, 16 GiB VRAM). Step by step, derive the Roofline decode throughput ceiling "
            "for Q4_K_M vs Q2_K weights, explain why CUDA Graph capture matters for 40+ hybrid layers, "
            "and list the top three remaining bottlenecks once MoE FFN and Mamba2 scan are fused."
        ),
    },
    {
        "id": "long_ctx_rag",
        "name": "Long-Context RAG (~1.5k prefill)",
        "tier": 2,
        "n_predict": 192,
        "prompt": (
            f"{_LONG_CONTEXT_DOC}\n\n"
            "Question: Based strictly on the telemetry sections above, summarize (1) the exact memory-bandwidth "
            "tradeoff of Q8_0 KV caching and its required runtime flag, and (2) the exact prerequisite for "
            "speculative decoding to avoid parity regressions on hybrid Mamba2 layers."
        ),
    },
    {
        "id": "structured_json",
        "name": "Structured JSON Tool-Call",
        "tier": 2,
        "n_predict": 192,
        "prompt": (
            "Convert the following deployment spec into a single strict JSON object with keys "
            "`target_id`, `gpu_arch`, `vram_mib`, `bandwidth_gb_s`, `quant_options`, `runtime_flags`, "
            "and `acceptance_gates`: Target bluezone-sm89 uses two RTX 4080 SUPER GPUs (sm_89, 16376 MiB each, "
            "736 GB/s) evaluating Q4_K_M and Q2_K weights with cuda_graph, flash_attn, and spec_mamba_rollback, "
            "requiring bit-exact greedy parity and <= 16376 MiB VRAM."
        ),
    },
]


def _client_timings(endpoint, payload, expected):
    request = Request(endpoint + '/completion', data=json.dumps(dict(payload, stream=True)).encode(),
                      headers={'Content-Type': 'application/json'})
    started = time.monotonic()
    arrivals = []
    text = []
    with HTTP.open(request, timeout=110) as response:
        for line in response:
            if time.monotonic() - started > 110:
                raise ValueError('Streaming completion exceeded its time budget')
            if not line.startswith(b'data: '):
                continue
            event = json.loads(line[6:])
            if event.get('stop') is True:
                break
            if event.get('tokens'):
                arrivals.append(time.monotonic())
            text.append(event['content'])
        else:
            raise ValueError('Streaming completion ended without a stop receipt')
    if (len(arrivals) < 2 or ''.join(text) != expected['content']
            or event.get('stop_type') != expected['stop_type'] or event.get('truncated')):
        raise ValueError('Streaming timing run differs from the exact completion')
    intervals = sorted((right - left) * 1000 for left, right in zip(arrivals, arrivals[1:]))
    return {'ttft_ms': (arrivals[0] - started) * 1000,
            'itl_p95_ms': intervals[math.ceil(.95 * len(intervals)) - 1],
            'client_decode_tok_s': (len(arrivals) - 1) / (arrivals[-1] - arrivals[0])}


def _payload(workload, warmup=False):
    return {
        'prompt': workload['prompt'], 'n_predict': 16 if warmup else workload['n_predict'], 'temperature': 0, 'seed': 42,
        'cache_prompt': False, 'return_tokens': True, 'stream': False,
    }


def _completion(endpoint, workload, *, warmup=False):
    name = workload['id']
    payload = _payload(workload, warmup)
    report = _fetch(endpoint + '/completion', payload, timeout=110)
    ids = report.get('tokens')
    speed = (report.get('timings') or {}).get('predicted_per_second')
    if (not isinstance(ids, list) or not 0 < len(ids) <= payload['n_predict']
            or any(type(token) is not int or token < 0 for token in ids)
            or not isinstance(report.get('content'), str) or not report['content'].strip()
            or not isinstance(report.get('stop_type'), str)
            or report.get('stop') is not True or report.get('truncated')
            or type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0):
        raise ValueError(f'{name} returned no valid token stream or decode timing')
    timings = {} if warmup else _client_timings(endpoint, payload, report)
    return {'tokens': ids, 'text': report['content'], 'stop_type': report['stop_type'],
            'decode_tok_s': timings.get('client_decode_tok_s', speed), 'server_decode_tok_s': speed, **timings}


def _server(binary, inputs, gpu, host):
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(CUDA_VISIBLE_DEVICES=gpu, LD_LIBRARY_PATH=f'{binary.parent}:{inputs["cuda"] / "lib64"}')
    command = [str(binary), '-m', str(inputs['model']), '-ngl', '99', '-c', '4096', '-np', '1',
               '-ctk', 'f16', '-ctv', 'f16', '--host', host, '--port', str(PORT)]
    return command, env


def _measure(binary, inputs, gpu, host, tier):
    command, env = _server(binary, inputs, gpu, host)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, PORT))
    endpoint = f'http://{host}:{PORT}'
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as engine:
        try:
            deadline = time.monotonic() + 75
            while time.monotonic() < deadline and engine.poll() is None:
                try:
                    if _fetch(endpoint + '/health').get('status') == 'ok':
                        break
                except OSError:
                    pass
                time.sleep(0.2)
            else:
                raise RuntimeError(f'llama-server did not become healthy on {host}:{PORT}')
            _completion(endpoint, WORKLOADS[0], warmup=True)
            return {workload['id']: [_completion(endpoint, workload) for _ in range(tier)]
                    for workload in WORKLOADS if workload['tier'] <= tier}
        finally:
            if engine.poll() is None:
                engine.terminate()
                try:
                    engine.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    engine.kill()
                    engine.wait()


def _signature(sample):
    return sample['tokens'], sample['text'], sample['stop_type']


def _rates(samples):
    return mean(median(sample['decode_tok_s'] for sample in repeats)
                for repeats in samples.values())


def _parity(samples, control):
    return all(_signature(sample) == _signature(control[workload][0])
               for workload, repeats in samples.items() for sample in repeats)


@lru_cache(maxsize=1024)
def _runtime_file_sha256(path, stamp):
    from .gui_wave_executor import _file_stamp
    from .lab_build import sha256_file

    digest = sha256_file(path)
    if _file_stamp(path) != stamp:
        raise ValueError('Lab runtime changed while it was being measured')
    return digest


def _runtime(binary, *, staged=None):
    """Identify the x86-64 launcher and the libraries available beside it."""
    from .gui_wave_executor import _file_stamp

    libraries = sorted(path for path in binary.parent.iterdir() if '.so' in path.suffixes)
    if staged is not None and (binary.name not in staged or any(path.name not in staged for path in libraries)):
        raise ValueError('Lab runtime has unrecorded staged files')
    files = {}
    for path in (binary, *libraries):
        stamp = _file_stamp(path)
        with path.open('rb') as stream:
            header = stream.read(64)
        if (len(header) != 64 or header[:7] != b'\x7fELF\x02\x01\x01'
                or struct.unpack_from('<H', header, 18)[0] != 62
                or struct.unpack_from('<H', header, 16)[0] not in ({2, 3} if path == binary else {3})
                or (path == binary and not stamp[-1] & 0o111)):
            raise ValueError(f'Lab runtime file {path.name} has an invalid x86-64 ELF ABI')
        files[path.name] = _runtime_file_sha256(path, stamp)
    executable = files.pop(binary.name)
    return dict(abi='linux-x86_64-elf', executable_sha256=executable, libraries=files)


def built_runtime(cache, build):
    """Join the staged app to the isolated builder's content-addressed manifest."""
    from . import build_cache, lab_build
    from .gui_wave_executor import _file_stamp, _wave_file, read_object

    key = build.get('build_key')
    if (build.get('schema') != lab_build.BUILD or build.get('status') != 'succeeded'
            or build.get('recipe') != 'source-only' or not isinstance(key, str) or not build_cache.KEY.fullmatch(key)):
        raise ValueError('Winner lacks a successful source-only build manifest')
    manifest = read_object(_wave_file(cache, f'receipts/{key}.json'))
    app = Path(build['app'])
    if (manifest.get('format') != build_cache.FORMAT or manifest.get('key') != key
            or manifest.get('receipt') != {k: v for k, v in build.items() if k != 'source_bundle_sha256'}
            or app != cache / 'apps' / key[:32]):
        raise ValueError('Lab build differs from the isolated build manifest')
    artifacts = manifest['artifacts']
    if (app.resolve(strict=True) != app or set(artifacts) != set(build['files'])
            or {path.name for path in app.iterdir()} != set(artifacts)):
        raise ValueError('Lab staged runtime does not match the build file inventory')
    paths = {name: _wave_file(cache, app.relative_to(cache) / name) for name in artifacts}
    binary = app / 'llama-server'
    runtime = _runtime(binary, staged=artifacts)
    if build.get('executable_sha256') != runtime['executable_sha256']:
        raise ValueError('Winner executable differs from its build receipt')
    observed = dict(runtime['libraries'], **{binary.name: runtime['executable_sha256']})
    for name, artifact in artifacts.items():
        path = paths[name]
        stamp = _file_stamp(path)
        if (artifact['path'] != str(path) or artifact['size'] != stamp[2]
                or artifact['sha256'] != (observed.get(name) or _runtime_file_sha256(path, stamp))):
            raise ValueError('Lab staged runtime differs from the isolated build manifest')
    return binary, runtime


def _measurement_context(wave, pipeline, candidate=None):
    from .gui_wave_executor import _source_pin

    context = dict(wave=wave, batches=[ref['batch_receipt'] for ref in pipeline])
    if candidate is not None:
        batch = candidate['factory_batch']
        ref = pipeline[batch - 1]
        context.update(factory_batch=batch, task_id=ref['task_id'], run_id=ref['run_id'],
                       source=_source_pin(candidate))
    return context


def verify_measurements(directory, handoff, board, winner, executable, runtime, wave, pipeline, source):
    from .gui_wave_executor import _speed, _wave_file, read_object

    gpus = handoff.get('gpu_ids') or []
    inputs = read_object(_wave_file(directory, 'lab/inputs.json'))
    pins = inputs['sha256']
    context = _measurement_context(wave, pipeline)
    stock_runtime = inputs['stock_runtime']
    if (len(gpus) != 2 or len(set(gpus)) != 2 or inputs.get('gpu_ids') != gpus
            or inputs.get('provenance') != context or stock_runtime == runtime
            or stock_runtime.get('executable_sha256') != pins.get('stock') or any(
                not isinstance(pins.get(key), str) or len(pins[key]) != 64
                or any(char not in '0123456789abcdef' for char in pins[key]) for key in ('model', 'stock'))):
        raise ValueError('Lab inputs do not identify an independent stock and model on the paired devices')

    stock, = [row for row in board['results'] if row.get('id') == 'stock-q2-k' and row.get('role') == 'baseline']
    for tier in (1, 2):
        expected = {workload['id']: workload['n_predict'] for workload in WORKLOADS if workload['tier'] <= tier}
        tier_key = f'tier{tier}'
        reference = None
        for row, digest, expected_runtime, provenance in (
                (stock, pins['stock'], stock_runtime, context),
                (winner, executable, runtime, _measurement_context(wave, pipeline, source))):
            receipt = read_object(_wave_file(directory, f"lab/{row['id']}-{tier_key}.json"))
            rows = receipt['results']
            samples = receipt['samples']
            if (receipt.get('executable_sha256') != digest or receipt.get('model_sha256') != pins['model']
                    or rows != row['gpu_results'][tier_key] or len(rows) != len(gpus)
                    or {sample.get('gpu') for sample in rows} != set(gpus) or set(samples) != set(gpus)):
                raise ValueError('Lab receipt differs from the linked executable, model or leaderboard')
            if (receipt.get('schema') != 'factory.gui-wave-measurement/1' or receipt.get('provenance') != provenance
                    or receipt.get('candidate_id') != row['id'] or receipt.get('tier') != tier
                    or receipt.get('runtime') != expected_runtime):
                raise ValueError('Lab receipt differs from the owning wave, candidate, tier or staged runtime')
            for sample in rows:
                gpu = sample['gpu']
                workloads = samples[gpu]
                if set(workloads) != set(expected) or any(len(repeats) != tier for repeats in workloads.values()):
                    raise ValueError('Lab receipt is missing expected workloads or repeats')
                for workload, repeats in workloads.items():
                    for result in repeats:
                        tokens, content, stop = _signature(result)
                        if (not isinstance(tokens, list) or not 0 < len(tokens) <= expected[workload]
                                or any(type(token) is not int or token < 0 for token in tokens)
                                or not isinstance(content, str) or not content.strip()
                                or not isinstance(stop, str) or not stop.strip()
                                or any(not _speed(result.get(key)) for key in ('decode_tok_s', 'ttft_ms', 'itl_p95_ms'))):
                            raise ValueError('Lab receipt contains an empty or invalid model completion')
                if (sample.get('parity') is not True or not _parity(workloads, reference[gpu] if reference else workloads)
                        or not _speed(sample.get('decode_tok_s'))
                        or not math.isclose(sample['decode_tok_s'], _rates(workloads), rel_tol=1e-6)):
                    raise ValueError('Lab samples do not establish exact parity and the reported decode rate')
            reference = samples



def _measure_on_gpu(binary, inputs, gpu, device, tier, vram_limit):
    done = Event()
    usage = []
    errors = []

    def sample_memory():
        while True:
            try:
                reading = subprocess.check_output(
                    ['nvidia-smi', f'--id={gpu}', '--query-gpu=memory.used', '--format=csv,noheader,nounits'],
                    timeout=5, text=True,
                )
                usage.append(int(reading.strip()))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                errors.append(exc)
                return
            if done.wait(0.5):
                return

    monitor = Thread(target=sample_memory)
    monitor.start()
    try:
        samples = lab_python(
            'jiuwenswarm.factory.gui_wave_lab', ('measure', binary, inputs['model'], inputs['cuda'], gpu, tier),
            readonly=(binary.parent, inputs['model'], inputs['cuda']),
            devices=(f'/dev/nvidia{device}', '/dev/nvidiactl', '/dev/nvidia-uvm'), timeout=2100,
        )
    finally:
        done.set()
        monitor.join()
    if errors or len(usage) < 2 or max(usage) > vram_limit:
        raise ValueError('Bluezone VRAM sampling failed or exceeded the target budget')
    return samples, max(usage)

def benchmark(directory, inputs, gpus, contenders, vram_limit, wave, pipeline):
    from .gui_wave_executor import _file_stamp, write_json

    if len(set(gpus)) != 2:
        raise ValueError('The paired lab requires two distinct GPUs')
    evidence = directory / 'lab'
    evidence.mkdir()
    stock_runtime = _runtime(inputs['stock'])
    model_stamp = _file_stamp(inputs['model'])
    pins = dict(stock=stock_runtime['executable_sha256'], model=_runtime_file_sha256(inputs['model'], model_stamp))
    context = _measurement_context(wave, pipeline)
    write_json(evidence / 'inputs.json', {'sha256': pins, 'gpu_ids': list(gpus),
                                         'provenance': context, 'stock_runtime': stock_runtime})

    def measure_pair(pool, candidate, tier, stock=None):
        binary = candidate['binary']
        runtime = candidate['runtime']
        if _runtime(binary) != runtime:
            raise ValueError('Lab runtime changed before paired measurement')
        pending = [pool.submit(_measure_on_gpu, binary, inputs, gpu, device, tier, vram_limit)
                   for gpu, device in gpus.items()]
        rows, samples = [], {}
        for gpu, future in zip(gpus, pending, strict=True):
            try:
                samples[gpu], peak = future.result()
                observed = [sample for repeats in samples[gpu].values() for sample in repeats]
                rows.append({'gpu': gpu, 'decode_tok_s': _rates(samples[gpu]), 'vram_peak_mib': peak,
                             'ttft_p95_ms': sorted(s['ttft_ms'] for s in observed)[math.ceil(.95 * len(observed)) - 1],
                             'itl_p95_ms': max(s['itl_p95_ms'] for s in observed),
                             'parity': _parity(samples[gpu], stock[gpu] if stock else samples[gpu])})
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                rows.append({'gpu': gpu, 'parity': False, 'error': str(exc)})
        if _runtime(binary) != runtime:
            raise ValueError('Lab runtime changed during paired measurement')
        candidate_id = candidate['id']
        write_json(evidence / f"{candidate_id}-tier{tier}.json", {
            'schema': 'factory.gui-wave-measurement/1', 'candidate_id': candidate_id, 'tier': tier,
            'results': rows, 'samples': samples, 'model_sha256': pins['model'],
            'executable_sha256': runtime['executable_sha256'], 'runtime': runtime,
            'provenance': context if stock is None else _measurement_context(wave, pipeline, candidate),
        })
        return rows, samples

    stock = {'id': 'stock-q2-k', 'binary': inputs['stock'], 'runtime': stock_runtime}
    candidates = {row['id']: row for row in contenders}
    with gpu_locks(gpus), ThreadPoolExecutor(max_workers=2) as pool:
        stock1, reference1 = measure_pair(pool, stock, 1)
        if not all(row['parity'] for row in stock1):
            raise RuntimeError('Tier-1 stock measurements failed on the GPU pair')
        results = []
        for candidate in contenders:
            rows, _ = measure_pair(pool, candidate, 1, reference1)
            passed = all(row['parity'] for row in rows)
            results.append({'id': candidate['id'], 'quant': 'Q2_K', 'stage1_ok': passed,
                            'parity': False, 'gpu_results': {'tier1': rows}})
        finalists = sorted((row for row in results if row['stage1_ok']),
                           key=lambda row: -mean(sample['decode_tok_s'] for sample in row['gpu_results']['tier1']))[:4]
        if finalists:
            stock2, reference2 = measure_pair(pool, stock, 2)
            if not all(row['parity'] for row in stock2):
                raise RuntimeError('Tier-2 stock measurements failed on the GPU pair')
            stock_rate = mean(row['decode_tok_s'] for row in stock2)
            for row in finalists:
                pair, _ = measure_pair(pool, candidates[row['id']], 2, reference2)
                row['gpu_results']['tier2'] = pair
                row['parity'] = all(sample['parity'] for sample in pair)
                if row['parity']:
                    row['decode_tok_s'] = mean(sample['decode_tok_s'] for sample in pair)
                    row['ttft_ms_p95'] = max(sample['ttft_p95_ms'] for sample in pair)
                    row['itl_ms_p95'] = max(sample['itl_p95_ms'] for sample in pair)
                    row['vram_peak_mib'] = max(sample['vram_peak_mib'] for sample in pair)
                    row['speedup_vs_same_quant'] = row['decode_tok_s'] / stock_rate
            results.append({'id': stock['id'], 'role': 'baseline', 'quant': 'Q2_K', 'parity': True,
                            'stage1_ok': True, 'decode_tok_s': stock_rate,
                            'gpu_results': {'tier1': stock1, 'tier2': stock2}})
    if _file_stamp(inputs['model']) != model_stamp:
        raise ValueError('Lab model changed during paired measurement')
    return results


def _build(bundle, cache, cuda):
    from .lab_build import RECIPES, assemble

    recipe = RECIPES['llama-server-cpu']
    recipe = dict(recipe, machine=('x86_64',), library_roots=[str(cuda)], flags=[
        *recipe['flags'], '-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=89-real',
        f'-DCMAKE_CUDA_COMPILER={cuda / "bin/nvcc"}',
    ], env={'PATH': f'{cuda / "bin"}:{{PATH}}'})
    return assemble(bundle, cache, recipes={'source-only': recipe}, image=False,
                    build_env=dict(os.environ, LD_LIBRARY_PATH=str(cuda / 'lib64')))


if __name__ == '__main__':
    # Prevent candidate descendants from opening the trusted driver's /proc PID file descriptors.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), 'Unable to protect the isolated lab driver')
    action, *args = sys.argv[1:]
    if action == 'build':
        result = _build(*map(Path, args))
    elif action == 'profile':
        from .gui_kernel_profile import isolated
        result = isolated(*args)
    elif action == 'measure':
        binary, model, cuda, gpu, tier = args
        result = _measure(Path(binary), {'model': Path(model), 'cuda': Path(cuda)}, gpu, '127.0.0.2', int(tier))
    else:
        raise ValueError('Unknown isolated lab operation')
    print(json.dumps(result))
