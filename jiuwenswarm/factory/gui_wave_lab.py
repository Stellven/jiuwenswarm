"""Bluezone's paired, two-tier greedy parity and throughput measurements."""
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
from pathlib import Path

from .capability_capsules.cuda_op_timer.run import _fetch
from .gui_wave_isolation import gpu_locks, lab_python
from . import bluezone_screen as screening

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


def _client_timings(endpoint, payload, expected, *, record_drafts=False):
    return screening.streamed_completion(endpoint, payload, expected=expected, record_drafts=record_drafts)


def _payload(workload, warmup=False):
    return {
        'prompt': workload['prompt'], 'n_predict': 16 if warmup else workload['n_predict'], 'temperature': 0, 'seed': 42,
        'cache_prompt': False, 'return_tokens': True, 'stream': False,
    }


def _completion(endpoint, workload, *, warmup=False, single=False, record_drafts=False):
    name = workload['id']
    payload = _payload(workload, warmup)
    if single and warmup:
        payload['n_predict'] = screening.WINDOW
    if single and not warmup:
        sample = screening.streamed_completion(endpoint, payload)
        if sample is not None:
            return sample
    report = _fetch(endpoint + '/completion', payload, timeout=110)
    ids = report.get('tokens')
    speed = (report.get('timings') or {}).get('predicted_per_second')
    if (not isinstance(ids, list) or not 0 < len(ids) <= payload['n_predict']
            or any(type(token) is not int or token < 0 for token in ids)
            or not isinstance(report.get('content'), str) or not isinstance(report.get('stop_type'), str)
            or report.get('stop') is not True or report.get('truncated')
            or type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0):
        raise ValueError(f'{name} returned no valid token stream or decode timing')
    timings = {} if warmup else _client_timings(endpoint, payload, report, record_drafts=record_drafts)
    return {'tokens': ids, 'text': report['content'], 'stop_type': report['stop_type'],
            **({'sampling': 'legacy_fallback'} if single and not warmup else {}),
            'decode_tok_s': timings.get('client_decode_tok_s', speed), 'server_decode_tok_s': speed, **timings}


KV = {'k': 'f16', 'v': 'f16'}


def staged_quant(model):
    """Use the staged weights, never an inferred filename or a default quant."""
    from .model_catalog import inspect_gguf_metadata

    meta = inspect_gguf_metadata(model)
    if meta['quant_source'] not in ('general.file_type', 'tensor_ggml_type'):
        raise ValueError('Staged GGUF has no verifiable quantization metadata')
    return meta['detected_quant']


def _server(binary, inputs, gpu, host, runtime=None):
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(CUDA_VISIBLE_DEVICES=gpu, LD_LIBRARY_PATH=f'{binary.parent}:{inputs["cuda"] / "lib64"}')
    command = [str(binary), '-m', str(inputs['model']), '-ngl', '99', '-c', '4096', '-np', '1',
               '-ctk', KV['k'], '-ctv', KV['v'], '--host', host, '--port', str(PORT)]
    if runtime:
        args, switches = screening.launch(runtime)
        command.extend(args)
        env.update(switches)
    return command, env


def _server_log(path, markers):
    hits = dict.fromkeys(markers, False)
    if hits:
        with path.open(encoding='utf-8', errors='replace') as stream:
            for line in stream:
                for marker in hits:
                    if marker in line:
                        hits[marker] = True
    return dict(file=path.name, activation_markers=hits)


def _ready(engine, endpoint, interval=0.2):
    deadline = time.monotonic() + 75
    while time.monotonic() < deadline and engine.poll() is None:
        try:
            if _fetch(endpoint + '/health').get('status') == 'ok':
                return
        except OSError:
            pass
        time.sleep(interval)
    code = engine.poll()
    reason = 'timeout' if code is None else f'exit={code}'
    raise RuntimeError(f'llama-server did not become healthy on {endpoint} ({reason})')


def _measure_stage(endpoint, stage, stream_once, observe=lambda: None, *, record_drafts=False):
    observe()
    _completion(endpoint, WORKLOADS[0], warmup=True, single=stream_once)
    observe()
    samples = {}
    short = stage == screening.SCREEN
    for workload in (screening.probes(WORKLOADS) if short else WORKLOADS):
        if short or workload['tier'] <= stage:
            repeats = samples[workload['id']] = []
            for _ in range(1 if short else stage):
                repeats.append(_completion(endpoint, workload, single=stream_once, record_drafts=record_drafts))
                observe()
    return samples


def _measure(binary, inputs, gpu, host, tier, runtime=None, libraries=None, single=False):
    from .bluezone_runtime import loaded_libraries, verify_libraries

    if libraries is not None:
        app_libraries = {name: digest for name, digest in libraries.items() if '/' not in name}
        verify_libraries(binary, app_libraries)
    command, env = _server(binary, inputs, gpu, host, runtime)
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((host, PORT))
    endpoint = f'http://{host}:{PORT}'
    # The isolated driver's stdout carries only the JSON measurement receipt.
    with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL,
                          stdout=sys.stderr, stderr=subprocess.STDOUT) as engine:
        try:
            _ready(engine, endpoint)
            loaded, digests = {}, {}

            def observe_mappings():
                if libraries is not None:
                    current = loaded_libraries(engine.pid, binary, inputs['cuda'], libraries, digests=digests)
                    if any(loaded.get(name, digest) != digest for name, digest in current.items()):
                        raise ValueError('Bluezone mapped code changed during measurement')
                    loaded.update(current)

            def measure_stage(stage, stream_once):
                return _measure_stage(endpoint, stage, stream_once, observe_mappings)

            if tier in (screening.REFERENCES, screening.FORMAL_REFERENCES):
                if runtime or libraries is not None or single:
                    raise ValueError('Stock references require the unmodified managed baseline')
                return screening.stock_references(measure_stage, include_screen=tier == screening.REFERENCES)
            samples = measure_stage(tier, single)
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



def _measure_on_gpu(binary, inputs, gpu, device, tier, vram_limit, runtime=None, libraries=None, single=False,
                    resident=None):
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
            if done.wait(0.1 if resident else 0.5):
                return

    monitor = Thread(target=sample_memory)
    monitor.start()
    try:
        args = ('measure-single' if single else 'measure', binary, inputs['model'], inputs['cuda'], gpu,
                tier, json.dumps(runtime or {}))
        if libraries is not None:
            args += (json.dumps(libraries),)
        if resident:
            card, candidate = resident
            samples, visit = card.measure(candidate, inputs, gpu, device, tier)
        else:
            samples = lab_python(
                'jiuwenswarm.factory.gui_wave_lab', args,
                stderr_path=inputs.get('server_log'),
                readonly=(binary.parent, inputs['model'], inputs['cuda']),
                devices=(f'/dev/nvidia{device}', '/dev/nvidiactl', '/dev/nvidia-uvm'), timeout=2100,
            )
    except RuntimeError as exc:
        if tier not in (screening.SCREEN, screening.REFERENCES, screening.FORMAL_REFERENCES):
            raise
        peak = f'{max(usage)} MiB' if usage else 'unavailable'
        raise RuntimeError(f'{exc} (observed GPU peak {peak})') from exc
    finally:
        done.set()
        monitor.join()
    if errors or len(usage) < 2 or max(usage) > vram_limit:
        raise ValueError('Bluezone VRAM sampling failed or exceeded the target budget')
    if resident:
        return samples, max(usage), visit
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


def benchmark(directory, inputs, gpus, contenders, vram_limit, *, release=None, fresh=None, checkpoint=None,
              fast_screen=False, resident=False):
    from . import cdr_fast_build
    from .bluezone_runtime import cuda_library_manifest, verify_libraries, verify_trace
    from .gui_wave_executor import write_json
    from .lab_build import sha256_file

    if len(set(gpus)) != 2:
        raise ValueError('The paired lab requires two distinct GPUs')
    evidence = directory / 'lab'
    evidence.mkdir()
    pins = {name: sha256_file(inputs[name]) for name in ('stock', 'model')}
    fast_screen = fast_screen and release is None and fresh is None
    resident = resident and release is None and fresh is None
    managed_runtime = fast_screen or resident
    receipt = {'sha256': pins, 'gpu_ids': list(gpus)}
    if not (release or fresh):
        quant = staged_quant(inputs['model'])
        receipt.update(quant=quant, kv=KV, resident=resident)
    if fast_screen:
        receipt.update(kv=KV, screen_tokens=screening.WINDOW, shortlist=screening.SHORTLIST,
                       screen_warmup={'workload': WORKLOADS[0]['id'], 'n_predict': screening.WINDOW})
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
    references = {}

    def measure_pair(pool, candidate, tier, control=None):
        binary = candidate['binary']
        if (release or fresh or managed_runtime) and sha256_file(binary) != candidate['executable_sha256']:
            raise ValueError('Lab executable differs from the admitted build')
        runtime = candidate.get('runtime', {})
        if fresh:
            app_libraries = candidate['runtime_libraries']
            verify_libraries(binary, app_libraries)
            libraries = {**app_libraries, **cuda_libraries}
            args = (runtime, libraries)
        elif managed_runtime:
            # Ngram state can be warm on the second completion. Keep the formal
            # measurement protocol identical for the baseline and all finalists.
            args = (runtime, None, tier == screening.SCREEN)
        else:
            args = (runtime,) if runtime else ()
        elapsed = {}
        suffix = 'screen' if tier == screening.SCREEN else f'tier{tier}'
        prefix = f"{candidate['id']}-{suffix}"
        logs = {gpu: evidence / f'{prefix}-{gpu}.log' for gpu in gpus}

        def measure(gpu):
            device = gpus[gpu]
            start = time.monotonic()
            paths = dict(inputs, server_log=logs[gpu])
            if managed_runtime and candidate is stock:
                initial = screening.SCREEN if fast_screen else 1
                if tier == initial:
                    mode = screening.REFERENCES if fast_screen else screening.FORMAL_REFERENCES
                    series, peak = _measure_on_gpu(binary, paths, gpu, device, mode, vram_limit)
                    for stage in (1, 2):
                        validate_fresh_samples(series[str(stage)]['samples'], stage, peak, vram_limit)
                    if not _parity(series['1']['samples'], series['2']['samples']):
                        raise ValueError('Stock formal references differ across stages')
                    # Charge startup and shutdown once. Peak VRAM covers the shared session.
                    overhead = time.monotonic() - start - sum(row['seconds'] for row in series.values())
                    references[gpu] = series, peak, max(0, overhead)
                series, peak, overhead = references[gpu]
                current = series[str(tier)]
                elapsed[gpu] = current['seconds'] + (overhead if tier == initial else 0)
                return current['samples'], peak
            try:
                if sessions:
                    return _measure_on_gpu(binary, paths, gpu, device, tier, vram_limit,
                                           resident=(sessions.cards[gpu], candidate))
                return _measure_on_gpu(binary, paths, gpu, device, tier, vram_limit, *args)
            finally:
                elapsed[gpu] = time.monotonic() - start

        pending = pool(measure)
        rows, samples, loaded = [], {}, {}
        for gpu, future in pending.items():
            try:
                sample, peak, *trace = future.result()
                if fresh:
                    mappings, = trace
                    validate_fresh_samples(sample, tier, peak, vram_limit)
                    verify_trace(mappings, libraries, candidate['executable_sha256'])
                    loaded[gpu] = mappings
                elif managed_runtime and candidate is not stock and tier != screening.SCREEN:
                    validate_fresh_samples(sample, tier, peak, vram_limit)
                if tier == screening.SCREEN:
                    expected = {item['id'] for item in screening.probes(WORKLOADS)}
                    if (sample.keys() != expected or any(len(repeats) != 1 or
                            len(repeats[0]['tokens']) != screening.WINDOW for repeats in sample.values())):
                        raise ValueError('Incomplete Bluezone screen windows')
                rows.append(sample_result(gpu, sample, peak, control[gpu] if control else sample))
                if sessions and candidate is not stock:
                    rows[-1]['resident'], = trace
                samples[gpu] = sample
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                if managed_runtime and candidate is stock:
                    raise RuntimeError(f'Stock reference failed on {gpu}: {exc}') from exc
                rows.append({'gpu': gpu, 'parity': None if tier == screening.SCREEN else False, 'error': str(exc)})
            if not (release or fresh):
                rows[-1]['gpu_seconds'] = elapsed[gpu]
        if tier == screening.SCREEN and screening.requires_quality(
                candidate.get('cdr_traits'), candidate.get('gate_policy')):
            for row in rows:
                row['parity'] = None
        # Shared stock references have only one launch across tiers.
        markers = runtime.get('activation_markers', ())
        server_logs = {gpu: _server_log(path, markers) for gpu, path in logs.items() if path.is_file()}
        measured = dict(results=rows, samples=samples, runtime=runtime, server_logs=server_logs)
        if release:
            measured.update(scope=scope, delivery=candidate.get('release_scope'), id=candidate['id'],
                            tier=tier, executable_sha256=candidate['executable_sha256'], input_sha256=pins)
        if fresh:
            if sha256_file(binary) != candidate['executable_sha256']:
                raise ValueError('Lab executable changed during measurement')
            verify_libraries(binary, app_libraries)
            measured.update(id=candidate['id'], tier=tier, cell=candidate.get('cell'),
                            executable_sha256=candidate['executable_sha256'], input_sha256=pins,
                            wave_id=directory.name, delivery=candidate.get('measurement_delivery'),
                            runtime_libraries=libraries, loaded_runtime_libraries=loaded)
        if managed_runtime:
            if sha256_file(binary) != candidate['executable_sha256']:
                raise ValueError('Bluezone executable changed during measurement')
            measured.update(id=candidate['id'], tier=tier, wave_id=directory.name, input_sha256=pins,
                            executable_sha256=candidate['executable_sha256'],
                            gate_policy=candidate.get('gate_policy', 'bit_exact'))
        write_json(evidence / f'{prefix}.json', measured)
        return rows, samples

    stock = {'id': 'stock-' + quant.lower().replace('_', '-'), 'binary': inputs['stock']}
    if release or fresh or managed_runtime:
        stock['executable_sha256'] = pins['stock']
    if fresh:
        stock['runtime_libraries'] = fresh['stock']['runtime_libraries']
    candidates = {row['id']: row for row in contenders}
    with gpu_locks(gpus), cdr_fast_build.paired_gpu_sweep(gpus, resident=resident) as (pool, sessions):
        started = time.monotonic()
        if managed_runtime and (len(candidates) != len(contenders) or stock['id'] in candidates):
            raise ValueError('Duplicate Bluezone candidate identity')
        if fast_screen:
            ordered = sessions.order(contenders) if sessions else contenders
            screens, summary = screening.screen_wave(pool, measure_pair, stock, ordered, rank_finalists)
            for row in screens.values():
                row['quant'] = quant
            write_json(evidence / 'screening.json', summary)
            contenders = [candidates[name] for name in summary['selected']]
            if not contenders:
                if any(sha256_file(inputs[name]) != digest for name, digest in pins.items()):
                    raise ValueError('Wave model or stock executable changed during screening')
                return list(screens.values())
        stock1, reference1 = measure_pair(pool, stock, 1)
        if not all(row['parity'] for row in stock1):
            raise RuntimeError('Tier-1 stock measurements failed on the GPU pair')
        preliminary_stock = {'id': stock['id'], 'role': 'baseline', 'quant': quant, 'stage1_ok': True,
                             'gpu_results': {'tier1': stock1}}
        if checkpoint:
            checkpoint([preliminary_stock])
        results = []
        for candidate in (sessions.order(contenders) if sessions else contenders):
            if resident and screening.requires_quality(candidate.get('cdr_traits'), candidate.get('gate_policy')):
                results.append(dict(id=candidate['id'], quant=quant, status='quality_pending',
                                    stage1_ok=None, parity=None, gpu_results={}))
                continue
            rows, _ = measure_pair(pool, candidate, 1, reference1)
            passed = all(row['parity'] for row in rows)
            results.append({'id': candidate['id'], 'quant': quant, 'stage1_ok': passed,
                            'gpu_results': {'tier1': rows},
                            **(dict(status='tier1_only', parity=None) if passed else dict(parity=False))})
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
            if sessions:
                by_id = {row['id']: row for row in finalists}
                finalists = [by_id[c['id']] for c in sessions.order([candidates[k] for k in by_id])]
            for row in finalists:
                pair, _ = measure_pair(pool, candidates[row['id']], 2, reference2)
                row['gpu_results']['tier2'] = pair
                row.pop('status', None)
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
    if release is None and fresh is None:
        sweep = {
            'engine': 'cdr_fast_build.paired_gpu_sweep',
            'elapsed_s': round(time.monotonic() - started, 3),
            'wave_id': directory.name, 'resident': resident, 'fast_screen': fast_screen,
        }
        if resident:
            sweep.update(stock_sessions=len(references),
                         candidate_sessions={gpu: card.sessions for gpu, card in sessions.cards.items()})
        write_json(evidence / 'sweep.json', sweep)
    if resident and not fast_screen:
        for result in results:
            if result.get('role') != 'baseline' and result['stage1_ok'] and 'tier2' not in result['gpu_results']:
                result.update(status='tier1_only', parity=None)
    if fast_screen:
        for result in results:
            if result.get('role') == 'baseline':
                result['gpu_results']['screen'] = summary['stock']
                continue
            name = result['id']
            result['screen_ok'] = True
            result['gpu_results']['screen'] = screens[name]['gpu_results']['screen']
            if result.get('status') != 'tier1_only':
                result['status'] = 'certified' if result['parity'] else 'validation_failed'
            screens[name] = result
        results = [*screens.values(), *(row for row in results if row.get('role') == 'baseline')]
    if (release or fresh or managed_runtime) and any(sha256_file(inputs[name]) != digest for name, digest in pins.items()):
        raise ValueError('Wave model or stock executable changed during measurement')
    if fresh and cuda_library_manifest(inputs['cuda']) != cuda_libraries:
        raise ValueError('Bluezone CUDA runtime libraries changed during measurement')
    return results


def rank_finalists(rows, stock, *, tier='tier1'):
    from .cc_scorecard import device_pairs, paired_effect

    ranked = []
    for row in rows:
        if tier == screening.SCREEN or row['stage1_ok']:
            delta = paired_effect(device_pairs(stock, row['gpu_results'][tier]))
            if delta is not None:
                ranked.append((-delta, row['id'], row))
    slots = screening.SHORTLIST if tier == screening.SCREEN else 4
    return [row for _, _, row in sorted(ranked, key=lambda item: item[:2])[:slots]]


def _build(bundle, cache, cuda, mode=None, shared_ccache=None, jobs=None):
    from .lab_build import RECIPES, assemble

    recipe = RECIPES['llama-server-cpu']
    recipe = dict(recipe, machine=('x86_64',), library_roots=[str(cuda)], flags=[
        *recipe['flags'], '-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=89-real',
        f'-DCMAKE_CUDA_COMPILER={cuda / "bin/nvcc"}',
    ], env={'PATH': f'{cuda / "bin"}:{{PATH}}'})
    env = dict(os.environ, LD_LIBRARY_PATH=str(cuda / 'lib64'))
    if shared_ccache:
        env['CCACHE_DIR'] = shared_ccache
    record = assemble(bundle, cache, recipes={'source-only': recipe}, image=False, jobs=jobs, build_env=env)
    if mode in ('fresh', 'managed'):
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
    if action == 'link-resident':
        from .bluezone_resident import link_driver
        result = link_driver(*map(Path, args))
    elif action == 'resident':
        from .bluezone_resident import isolated
        isolated(*map(Path, args[:3]), args[3])
        sys.exit(0)
    elif action == 'build':
        result = _build(*map(Path, args[:3]), *args[3:])
    elif action == 'profile':
        from .gui_kernel_profile import isolated
        result = isolated(*args)
    elif action in ('measure', 'measure-single'):
        binary, model, cuda, gpu, tier, *runtime = args
        if (action, tier) not in {('measure-single', screening.SCREEN), ('measure', screening.REFERENCES),
                                 ('measure', screening.FORMAL_REFERENCES)}:
            tier = int(tier)
        result = _measure(Path(binary), {'model': Path(model), 'cuda': Path(cuda)}, gpu, '127.0.0.2',
                          tier, *(json.loads(value) for value in runtime), single=action == 'measure-single')
    else:
        raise ValueError('Unknown isolated lab operation')
    print(json.dumps(result))
