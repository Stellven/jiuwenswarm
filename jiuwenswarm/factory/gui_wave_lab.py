"""Bluezone's paired, two-tier greedy parity and throughput measurements."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import math
import os
import socket
from statistics import mean, median
import subprocess
import time

from .capability_capsules.cuda_op_timer.run import _fetch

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


def _completion(endpoint, workload, *, warmup=False):
    name = workload['id']
    report = _fetch(endpoint + '/completion', {
        'prompt': workload['prompt'], 'n_predict': 16 if warmup else workload['n_predict'], 'temperature': 0, 'seed': 42,
        'cache_prompt': False, 'return_tokens': True, 'stream': False,
    }, timeout=110)
    ids = report.get('tokens')
    speed = (report.get('timings') or {}).get('predicted_per_second')
    if (not isinstance(ids, list) or not ids or any(type(token) is not int for token in ids)
            or not isinstance(report.get('content'), str) or report.get('truncated')
            or type(speed) not in (int, float) or not math.isfinite(speed) or speed <= 0):
        raise ValueError(f'{name} returned no valid token stream or decode timing')
    return {'tokens': ids, 'text': report['content'], 'stop_type': report.get('stop_type'), 'decode_tok_s': speed}


def _measure(binary, inputs, gpu, host, tier):
    env = {key: os.environ[key] for key in ('PATH', 'LANG', 'LC_ALL') if key in os.environ}
    env.update(CUDA_VISIBLE_DEVICES=gpu, LD_LIBRARY_PATH=f'{binary.parent}:{inputs["cuda"] / "lib64"}')
    command = [str(binary), '-m', str(inputs['model']), '-ngl', '99', '-c', '4096', '-np', '1',
               '-ctk', 'f16', '-ctv', 'f16', '--host', host, '--port', str(PORT)]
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


def benchmark(directory, inputs, gpus, contenders):
    from .gui_wave_executor import write_json
    from .lab_build import sha256_file

    if len(set(gpus)) != 2:
        raise ValueError('The paired lab requires two distinct GPUs')
    evidence = directory / 'lab'
    evidence.mkdir()
    pins = {name: sha256_file(inputs[name]) for name in ('stock', 'model')}
    write_json(evidence / 'inputs.json', {'sha256': pins, 'gpu_ids': gpus})

    def measure_pair(pool, candidate, tier, stock=None):
        binary = candidate['binary']
        pending = [
            pool.submit(_measure, binary, inputs, gpu, f'127.0.0.{index + 2}', tier)
            for index, gpu in enumerate(gpus)
        ]
        rows, samples = [], {}
        for gpu, future in zip(gpus, pending, strict=True):
            try:
                samples[gpu] = future.result()
                rows.append({'gpu': gpu, 'decode_tok_s': _rates(samples[gpu]),
                             'parity': _parity(samples[gpu], stock[gpu] if stock else samples[gpu])})
            except (OSError, ValueError, RuntimeError) as exc:
                rows.append({'gpu': gpu, 'parity': False, 'error': str(exc)})
        write_json(evidence / f"{candidate['id']}-tier{tier}.json", {'results': rows, 'samples': samples})
        return rows, samples

    stock = {'id': 'stock-q2-k', 'binary': inputs['stock']}
    candidates = {row['id']: row for row in contenders}
    with ThreadPoolExecutor(max_workers=2) as pool:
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
                    row['speedup_vs_same_quant'] = row['decode_tok_s'] / stock_rate
            results.append({'id': stock['id'], 'role': 'baseline', 'quant': 'Q2_K', 'parity': True,
                            'stage1_ok': True, 'decode_tok_s': stock_rate,
                            'gpu_results': {'tier1': stock1, 'tier2': stock2}})
    return results
