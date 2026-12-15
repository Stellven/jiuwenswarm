"""Bluezone's paired, two-tier greedy parity and throughput measurements."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import json
import math
import os
import socket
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
            or not isinstance(report.get('content'), str) or not isinstance(report.get('stop_type'), str)
            or report.get('stop') is not True or report.get('truncated')
            or type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0):
        raise ValueError(f'{name} returned no valid token stream or decode timing')
    timings = {} if warmup else _client_timings(endpoint, payload, report)
    return {'tokens': ids, 'text': report['content'], 'stop_type': report['stop_type'],
            'decode_tok_s': timings.get('client_decode_tok_s', speed), 'server_decode_tok_s': speed, **timings}


KV = {'k': 'f16', 'v': 'f16'}


def _server(binary, inputs, gpu, host, runtime=None):
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(CUDA_VISIBLE_DEVICES=gpu, LD_LIBRARY_PATH=f'{binary.parent}:{inputs["cuda"] / "lib64"}')
    command = [str(binary), '-m', str(inputs['model']), '-ngl', '99', '-c', '4096', '-np', '1',
               '-ctk', KV['k'], '-ctv', KV['v'], '--host', host, '--port', str(PORT)]
    if runtime:
        from .fresh_bluezone import runtime_launch

        args, switches = runtime_launch(runtime)
        command.extend(args)
        env.update(switches)
    return command, env


def _measure(binary, inputs, gpu, host, tier, runtime=None, libraries=None):
    from .bluezone_runtime import loaded_libraries, verify_libraries

    if libraries is not None:
        app_libraries = {name: digest for name, digest in libraries.items() if '/' not in name}
        verify_libraries(binary, app_libraries)
    command, env = _server(binary, inputs, gpu, host, runtime)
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
            loaded, digests = {}, {}

            def observe_mappings():
                if libraries is not None:
                    current = loaded_libraries(engine.pid, binary, inputs['cuda'], libraries, digests=digests)
                    if any(loaded.get(name, digest) != digest for name, digest in current.items()):
                        raise ValueError('Bluezone mapped code changed during measurement')
                    loaded.update(current)

            observe_mappings()
            _completion(endpoint, WORKLOADS[0], warmup=True)
            observe_mappings()
            samples = {}
            for workload in WORKLOADS:
                if workload['tier'] <= tier:
                    repeats = samples[workload['id']] = []
                    for _ in range(tier):
                        repeats.append(_completion(endpoint, workload))
                        observe_mappings()
            if libraries is None:
                return samples
            verify_libraries(binary, app_libraries)
            return {'samples': samples, 'loaded_runtime_libraries': loaded}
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



def _measure_on_gpu(binary, inputs, gpu, device, tier, vram_limit, runtime=None, libraries=None):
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
        args = ('measure', binary, inputs['model'], inputs['cuda'], gpu, tier, json.dumps(runtime or {}))
        if libraries is not None:
            args += (json.dumps(libraries),)
        samples = lab_python(
            'jiuwenswarm.factory.gui_wave_lab', args,
            readonly=(binary.parent, inputs['model'], inputs['cuda']),
            devices=(f'/dev/nvidia{device}', '/dev/nvidiactl', '/dev/nvidia-uvm'), timeout=2100,
        )
    finally:
        done.set()
        monitor.join()
    if errors or len(usage) < 2 or max(usage) > vram_limit:
        raise ValueError('Bluezone VRAM sampling failed or exceeded the target budget')
    if libraries is not None:
        return samples['samples'], max(usage), samples['loaded_runtime_libraries']
    return samples, max(usage)


def sample_result(gpu, samples, peak, control):
    observed = [sample for repeats in samples.values() for sample in repeats]
    return {'gpu': gpu, 'decode_tok_s': _rates(samples), 'vram_peak_mib': peak,
            'ttft_p95_ms': sorted(s['ttft_ms'] for s in observed)[math.ceil(.95 * len(observed)) - 1],
            'itl_p95_ms': max(s['itl_p95_ms'] for s in observed), 'parity': _parity(samples, control)}


def validate_fresh_samples(samples, tier, peak, budget):
    required = {workload['id']: workload['n_predict'] for workload in WORKLOADS if workload['tier'] <= tier}
    if not isinstance(samples, dict) or samples.keys() != required.keys():
        raise ValueError(f'Bluezone Tier-{tier} device receipt lacks the required workloads')
    if type(peak) is not int or not 0 < peak <= budget:
        raise ValueError('Bluezone device receipt has invalid peak VRAM')
    metrics = ('decode_tok_s', 'server_decode_tok_s', 'client_decode_tok_s', 'ttft_ms', 'itl_p95_ms')
    for workload, repeats in samples.items():
        if not isinstance(repeats, list) or len(repeats) != tier:
            raise ValueError(f'Bluezone Tier-{tier} device receipt lacks the required repeats for {workload}')
        for sample in repeats:
            tokens = sample.get('tokens') if isinstance(sample, dict) else None
            if (not isinstance(tokens, list) or not 0 < len(tokens) <= required[workload]
                    or any(type(token) is not int or token < 0 for token in tokens)
                    or not isinstance(sample.get('text'), str)
                    or not isinstance(sample.get('stop_type'), str) or not sample['stop_type']
                    or any(type(sample.get(key)) not in (int, float) or not math.isfinite(sample[key])
                           or sample[key] <= 0 for key in metrics)
                    or sample['decode_tok_s'] != sample['client_decode_tok_s']):
                raise ValueError(f'Bluezone Tier-{tier} device receipt has invalid native samples for {workload}')


def benchmark(directory, inputs, gpus, contenders, vram_limit, *, release=None, fresh=None, checkpoint=None):
    from .bluezone_runtime import cuda_library_manifest, verify_libraries, verify_trace
    from .gui_wave_executor import write_json
    from .lab_build import sha256_file

    if len(set(gpus)) != 2:
        raise ValueError('The paired lab requires two distinct GPUs')
    evidence = directory / 'lab'
    evidence.mkdir()
    pins = {name: sha256_file(inputs[name]) for name in ('stock', 'model')}
    quant = 'Q2_K'
    receipt = {'sha256': pins, 'gpu_ids': list(gpus)}
    if release:
        from .release_gate.contract import MODEL, campaign_id, wave_scope
        from .release_gate.deployment import check_window
        check_window(release['m2_sha'], cover_budget=False)
        if pins['model'] != MODEL['sha256'] or KV != MODEL['kv']:
            raise ValueError('Measured model or KV differs from the release pin')
        quant = MODEL['quant']
        scope = wave_scope(release, campaign_id(release['m2_sha']))
        receipt.update({'kv': KV, 'quant': quant, 'campaign_id': directory.name, 'model_size': inputs['model'].stat().st_size,
                        'scope': scope, 'execution_mode': 'live'})
    if fresh:
        from .release_gate.contract import MODEL
        if pins != {'model': MODEL['sha256'], 'stock': fresh['stock']['executable_sha256']} or KV != MODEL['kv']:
            raise ValueError('Measured model, stock executable or KV differs from fresh wave pins')
        verify_libraries(inputs['stock'], fresh['stock']['runtime_libraries'])
        cuda_libraries = fresh['cuda_runtime_libraries']
        if cuda_library_manifest(inputs['cuda']) != cuda_libraries:
            raise ValueError('Bluezone CUDA runtime libraries differ from the admitted manifest')
        quant = MODEL['quant']
        receipt.update(quant=quant, kv=KV, fresh_inputs=fresh, model_size=inputs['model'].stat().st_size)
    write_json(evidence / 'inputs.json', receipt)

    def measure_pair(pool, candidate, tier, stock=None):
        binary = candidate['binary']
        if (release or fresh) and sha256_file(binary) != candidate['executable_sha256']:
            raise ValueError('Lab executable differs from the admitted build')
        runtime = candidate.get('runtime', {})
        if fresh:
            app_libraries = candidate['runtime_libraries']
            verify_libraries(binary, app_libraries)
            libraries = {**app_libraries, **cuda_libraries}
            args = (runtime, libraries)
        else:
            args = ()
        elapsed = {}

        def measure(gpu, device):
            start = time.monotonic()
            try:
                return _measure_on_gpu(binary, inputs, gpu, device, tier, vram_limit, *args)
            finally:
                elapsed[gpu] = time.monotonic() - start

        pending = [pool.submit(measure, gpu, device) for gpu, device in gpus.items()]
        rows, samples, loaded = [], {}, {}
        for gpu, future in zip(gpus, pending, strict=True):
            try:
                sample, peak, *trace = future.result()
                if fresh:
                    mappings, = trace
                    validate_fresh_samples(sample, tier, peak, vram_limit)
                    verify_trace(mappings, libraries, candidate['executable_sha256'])
                    loaded[gpu] = mappings
                rows.append(sample_result(gpu, sample, peak, stock[gpu] if stock else sample))
                samples[gpu] = sample
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                rows.append({'gpu': gpu, 'parity': False, 'error': str(exc)})
            if not (release or fresh):
                rows[-1]['gpu_seconds'] = elapsed[gpu]
        measured = {'results': rows, 'samples': samples}
        if release:
            measured.update(scope=scope, delivery=candidate.get('release_scope'), id=candidate['id'],
                            tier=tier, executable_sha256=candidate['executable_sha256'], input_sha256=pins)
        if fresh:
            if sha256_file(binary) != candidate['executable_sha256']:
                raise ValueError('Lab executable changed during measurement')
            verify_libraries(binary, app_libraries)
            measured.update(id=candidate['id'], tier=tier, cell=candidate.get('cell'), runtime=runtime,
                            executable_sha256=candidate['executable_sha256'], input_sha256=pins,
                            wave_id=directory.name, delivery=candidate.get('measurement_delivery'),
                            runtime_libraries=libraries, loaded_runtime_libraries=loaded)
        write_json(evidence / f"{candidate['id']}-tier{tier}.json", measured)
        return rows, samples

    stock = {'id': 'stock-' + quant.lower().replace('_', '-'), 'binary': inputs['stock']}
    if release or fresh:
        stock['executable_sha256'] = pins['stock']
    if fresh:
        stock['runtime_libraries'] = fresh['stock']['runtime_libraries']
    candidates = {row['id']: row for row in contenders}
    with gpu_locks(gpus), ThreadPoolExecutor(max_workers=2) as pool:
        stock1, reference1 = measure_pair(pool, stock, 1)
        if not all(row['parity'] for row in stock1):
            raise RuntimeError('Tier-1 stock measurements failed on the GPU pair')
        preliminary_stock = {'id': stock['id'], 'role': 'baseline', 'quant': quant, 'stage1_ok': True,
                             'gpu_results': {'tier1': stock1}}
        if checkpoint:
            checkpoint([preliminary_stock])
        results = []
        for candidate in contenders:
            rows, _ = measure_pair(pool, candidate, 1, reference1)
            passed = all(row['parity'] for row in rows)
            results.append({'id': candidate['id'], 'quant': quant, 'stage1_ok': passed,
                            'parity': False, 'gpu_results': {'tier1': rows}})
            if fresh:
                results[-1]['cell'] = candidate.get('cell')
            if checkpoint:
                checkpoint([*results, preliminary_stock])
        if release or fresh:
            finalists = sorted((row for row in results if row['stage1_ok']),
                               key=lambda row: -mean(sample['decode_tok_s'] for sample in row['gpu_results']['tier1']))
            if release:
                finalists = finalists[:4]
        else:
            finalists = rank_finalists(results, stock1)
        if finalists or release or fresh:
            stock2, reference2 = measure_pair(pool, stock, 2)
            if not all(row['parity'] for row in stock2):
                raise RuntimeError('Tier-2 stock measurements failed on the GPU pair')
            stock_rate = mean(row['decode_tok_s'] for row in stock2)
            baseline = {'id': stock['id'], 'role': 'baseline', 'quant': quant, 'parity': True,
                        'stage1_ok': True, 'decode_tok_s': stock_rate,
                        'gpu_results': {'tier1': stock1, 'tier2': stock2}}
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
                if checkpoint:
                    checkpoint([*results, baseline])
            results.append(baseline)
    if (release or fresh) and any(sha256_file(inputs[name]) != digest for name, digest in pins.items()):
        raise ValueError('Wave model or stock executable changed during measurement')
    if fresh and cuda_library_manifest(inputs['cuda']) != cuda_libraries:
        raise ValueError('Bluezone CUDA runtime libraries changed during measurement')
    return results


def rank_finalists(rows, stock):
    from .cc_scorecard import device_pairs, paired_effect

    ranked = []
    for row in rows:
        if row['stage1_ok']:
            delta = paired_effect(device_pairs(stock, row['gpu_results']['tier1']))
            if delta is not None:
                ranked.append((-delta, row['id'], row))
    return [row for _, _, row in sorted(ranked, key=lambda item: item[:2])[:4]]


def _build(bundle, cache, cuda, mode=None):
    from .lab_build import RECIPES, assemble

    recipe = RECIPES['llama-server-cpu']
    recipe = dict(recipe, machine=('x86_64',), library_roots=[str(cuda)], flags=[
        *recipe['flags'], '-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=89-real',
        f'-DCMAKE_CUDA_COMPILER={cuda / "bin/nvcc"}',
    ], env={'PATH': f'{cuda / "bin"}:{{PATH}}'})
    record = assemble(bundle, cache, recipes={'source-only': recipe}, image=False,
                      build_env=dict(os.environ, LD_LIBRARY_PATH=str(cuda / 'lib64')))
    if mode == 'fresh':
        from .bluezone_runtime import library_manifest
        from .fresh_bluezone import RUNTIME_FILE, runtime_launch
        from .lab_build import _git

        source = cache / 'slots' / record['slot'] / 'src'
        entry = record['head_tree'] + ':' + RUNTIME_FILE
        retained = _git(source, 'ls-tree', record['head_tree'], RUNTIME_FILE)
        if retained:
            if not retained.startswith('100644 blob ') or int(_git(source, 'cat-file', '-s', entry)) > 4096:
                raise ValueError('Invalid Bluezone runtime settings file')
            record['runtime'] = json.loads(_git(source, 'show', entry))
            runtime_launch(record['runtime'])
        record['runtime_libraries'] = library_manifest(Path(record['app']) / 'llama-server')
    return record


if __name__ == '__main__':
    # Prevent candidate descendants from opening the trusted driver's /proc PID file descriptors.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), 'Unable to protect the isolated lab driver')
    action, *args = sys.argv[1:]
    if action == 'build':
        result = _build(*map(Path, args[:3]), *args[3:])
    elif action == 'profile':
        from .gui_kernel_profile import isolated
        result = isolated(*args)
    elif action == 'measure':
        binary, model, cuda, gpu, tier, *runtime = args
        result = _measure(Path(binary), {'model': Path(model), 'cuda': Path(cuda)}, gpu, '127.0.0.2',
                          int(tier), *(json.loads(value) for value in runtime))
    else:
        raise ValueError('Unknown isolated lab operation')
    print(json.dumps(result))
