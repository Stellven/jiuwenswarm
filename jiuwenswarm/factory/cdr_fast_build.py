"""High-throughput build & dual-GPU screened sweep engine for CDR combinatorial waves.

Eliminates redundant compilation and full-benchmark timewasters:
  1. Cross-wave Tree-SHA binary cache (``builds/by-tree/<tree_sha>/llama-server`` -> <0.1s hit).
  2. ``--target llama-server`` only + optional ``ccache`` CUDA/CXX launcher + shared warm cache.
  3. Parallel unique-C compilation (up to ``max_build_workers=2`` sharing 28 cores).
  4. Dual-GPU concurrent Tier-1 fast screening (32-64 tok greedy + coherence, ~4-6s/combo)
     followed by Tier-2 multi-rep certification on only the top ``finalist_k`` survivors.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed, wait
from contextlib import ExitStack, contextmanager
import json
import math
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.request

from . import cdr_pipeline, variant_matrix
from .file_lock import exclusive_file_lock


def cached_binary_path(cache_root: str | Path, tree_sha: str, binary_name: str = 'llama-server') -> Path:
    return Path(cache_root) / 'by-tree' / tree_sha / binary_name


def lookup_or_build_binary(
    worktree_dir: str | Path,
    tree_sha: str,
    *,
    cache_root: str | Path,
    cuda_root: str | Path | None = None,
    jobs: int = 14,
    build_fn: Callable[[Path, Path], Path] | None = None,
) -> dict[str, Any]:
    """Return a compiled ``llama-server`` for ``tree_sha``, reusing the cross-wave cache on hit."""
    import threading

    t0 = time.monotonic()
    cached = cached_binary_path(cache_root, tree_sha)
    ready_marker = cached.parent / '.ready'
    if ready_marker.is_file() and cached.is_file() and os.access(cached, os.X_OK):
        return {
            'tree_sha': tree_sha,
            'binary': str(cached),
            'cache_hit': True,
            'elapsed_s': round(time.monotonic() - t0, 3),
        }

    cached.parent.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cached.parent.parent / f'.lock-{tree_sha}'
    with exclusive_file_lock(lock_path):
        if ready_marker.is_file() and cached.is_file() and os.access(cached, os.X_OK):
            return {
                'tree_sha': tree_sha,
                'binary': str(cached),
                'cache_hit': True,
                'elapsed_s': round(time.monotonic() - t0, 3),
            }

        stage_dir = cached.parent.parent / f'.staging-{tree_sha}-{os.getpid()}-{threading.get_ident()}'
        shutil.rmtree(stage_dir, ignore_errors=True)
        stage_dir.mkdir(parents=True, exist_ok=True)
        stage_bin = stage_dir / cached.name
        wt = Path(worktree_dir)
        try:
            if build_fn is not None:
                built = Path(build_fn(wt, stage_bin))
                if built.resolve() != stage_bin.resolve():
                    shutil.copy2(built, stage_bin)
            else:
                build_dir = wt / 'build-cdr'
                cmake_cmd = [
                    'cmake', '-S', str(wt), '-B', str(build_dir),
                    '-DCMAKE_BUILD_TYPE=Release',
                    '-DGGML_CUDA=ON',
                    '-DCMAKE_CUDA_ARCHITECTURES=89',
                    '-DLLAMA_BUILD_TESTS=OFF',
                    '-DLLAMA_BUILD_EXAMPLES=OFF',
                    '-DLLAMA_BUILD_TOOLS=ON',
                ]
                if shutil.which('ninja'):
                    cmake_cmd.extend(['-G', 'Ninja'])
                if shutil.which('ccache'):
                    cmake_cmd.extend([
                        '-DCMAKE_CXX_COMPILER_LAUNCHER=ccache',
                        '-DCMAKE_CUDA_COMPILER_LAUNCHER=ccache',
                    ])
                env = dict(os.environ)
                if cuda_root:
                    cpath = Path(cuda_root)
                    env['CUDAToolkit_ROOT'] = str(cpath)
                    env['PATH'] = f"{cpath / 'bin'}:{env.get('PATH', '')}"

                subprocess.run(cmake_cmd, env=env, check=True)
                subprocess.run(
                    ['cmake', '--build', str(build_dir), '--target', 'llama-server', '-j', str(max(1, int(jobs)))],
                    env=env, check=True,
                )
                built_bin = build_dir / 'bin' / 'llama-server'
                shutil.copy2(built_bin, stage_bin)
                for so in (build_dir / 'bin').glob('lib*.so*'):
                    shutil.copy2(so, stage_dir / so.name)

            if not (stage_bin.is_file() and os.access(stage_bin, os.X_OK)):
                raise RuntimeError(f'Staged binary is missing or not executable: {stage_bin}')
            (stage_dir / '.ready').write_text('ok\n', encoding='utf-8')
            if cached.parent.exists():
                shutil.rmtree(cached.parent, ignore_errors=True)
            os.replace(stage_dir, cached.parent)
        except Exception:
            shutil.rmtree(stage_dir, ignore_errors=True)
            raise

    return {
        'tree_sha': tree_sha,
        'binary': str(cached),
        'cache_hit': False,
        'elapsed_s': round(time.monotonic() - t0, 3),
    }


def build_unique_sources_parallel(
    composed_sources: Mapping[str, variant_matrix.CompositionResult | Callable[[], dict[str, Any]]],
    *,
    cache_root: str | Path,
    cuda_root: str | Path | None = None,
    max_workers: int = 2,
    jobs_per_build: int = 14,
    build_fn: Callable[[Path, Path], Path] | None = None,
) -> dict[str, Any]:
    """Compile unique trees in parallel, using the binary cache or a caller's packaged builder."""
    t0 = time.monotonic()
    results: dict[str, dict[str, Any]] = {}
    cache_hits = 0

    def _one(skey, comp):
        if callable(comp):
            try:
                return skey, {'ok': True, **comp()}
            except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
                return skey, {'ok': False, 'error': str(exc)}
        if not comp.ok or not comp.tree:
            return skey, {'ok': False, 'error': str(comp.conflict_receipt or 'composition_failed')}
        try:
            info = lookup_or_build_binary(
                comp.worktree_dir,
                comp.tree,
                cache_root=cache_root,
                cuda_root=cuda_root,
                jobs=jobs_per_build,
                build_fn=build_fn,
            )
            return skey, {'ok': True, **info}
        except Exception as exc:
            return skey, {'ok': False, 'tree_sha': comp.tree, 'error': str(exc)}

    with ThreadPoolExecutor(max_workers=max(1, int(max_workers))) as pool:
        futs = [pool.submit(_one, skey, comp) for skey, comp in composed_sources.items()]
        for fut in as_completed(futs):
            skey, info = fut.result()
            results[skey] = info
            if info.get('cache_hit'):
                cache_hits += 1

    return {
        'builds': results,
        'unique_count': len(composed_sources),
        'cache_hits': cache_hits,
        'elapsed_s': round(time.monotonic() - t0, 3),
    }


@contextmanager
def _gpu_workers(gpus):
    """One long-lived spawning thread per GPU, including during certification."""
    with ExitStack() as stack:
        yield {gpu: stack.enter_context(ThreadPoolExecutor(max_workers=1)) for gpu in gpus}


@contextmanager
def paired_gpu_sweep(gpu_ids, *, resident=False):
    """Measure each admitted launch on both leased devices with a stage barrier.

    The caller holds the leases. Unlike round-robin exploration, the paired Lab
    needs two independent stock comparisons for every candidate. Keep each
    bwrap parent thread alive until its resident child has exited.
    """
    from .bluezone_resident import sessions

    gpus = tuple(gpu_ids)
    if len(gpus) != 2 or len(set(gpus)) != 2:
        raise ValueError('A paired sweep requires two distinct GPUs')
    with _gpu_workers(gpus) as workers, sessions(gpus, resident) as group:
        def dispatch(measure):
            pending = {}
            try:
                for gpu in gpus:
                    pending[gpu] = workers[gpu].submit(measure, gpu)
            finally:
                # Drain the sibling even when submission or one measurement fails.
                wait(pending.values())
            return pending

        yield dispatch, group


def run_dual_gpu_screened_sweep(
    combos: Sequence[variant_matrix.VariantCombo],
    *,
    wave_id: str,
    gpu_ids: Sequence[str] = ('0', '1'),
    screen_fn: Callable[[str, variant_matrix.VariantCombo, str, int], Mapping[str, Any]],
    certify_fn: Callable[[str, variant_matrix.VariantCombo, str, int], Mapping[str, Any]] | None = None,
    finalist_k: int = 3,
    min_ratio_vs_stock: float = 0.0,
    stock_tok_s: float | None = None,
    base_port: int = 19410,
) -> dict[str, Any]:
    """Run Tier-1 fast screening concurrently across ``gpu_ids``, then Tier-2 certify top finalists."""
    gpus = list(dict.fromkeys(str(g).strip() for g in gpu_ids if str(g).strip())) or ['0']
    t_screen0 = time.monotonic()
    results_by_id: dict[str, dict[str, Any]] = {}
    survivors: list[tuple[str, variant_matrix.VariantCombo, dict[str, Any]]] = []

    # Assign combos round-robin to GPU slots so each GPU worker runs strictly 1 server at a time
    gpu_queues: list[list[tuple[int, str, variant_matrix.VariantCombo]]] = [[] for _ in gpus]
    for idx, combo in enumerate(combos, 1):
        gpu_queues[(idx - 1) % len(gpus)].append((idx, f'{wave_id}-{idx}', combo))

    def _worker(slot_idx: int) -> list[tuple[str, variant_matrix.VariantCombo, dict[str, Any]]]:
        gpu = gpus[slot_idx]
        port = base_port + slot_idx * 4
        local_out = []
        for _, cid, combo in gpu_queues[slot_idx]:
            try:
                res = dict(screen_fn(cid, combo, gpu, port))
            except Exception as exc:
                res = {'id': cid, 'decode_tok_s': None, 'parity': False, 'status': 'screen_error', 'error': str(exc)}
            res.setdefault('id', cid)
            res['gpu'] = gpu
            local_out.append((cid, combo, res))
        return local_out

    with _gpu_workers(gpus) as workers:
        futs = [workers[gpu].submit(_worker, i) for i, gpu in enumerate(gpus)]
        for fut in as_completed(futs):
            for cid, combo, res in fut.result():
                results_by_id[cid] = res
                tok = res.get('decode_tok_s')
                if res.get('parity') is True and isinstance(tok, (int, float)) and math.isfinite(tok):
                    if stock_tok_s and min_ratio_vs_stock > 0.0 and float(tok) < stock_tok_s * min_ratio_vs_stock:
                        res['status'] = 'screened_slow'
                        continue
                    survivors.append((cid, combo, res))

    tier1_s = round(time.monotonic() - t_screen0, 3)

    t_cert0 = time.monotonic()
    certified_ids: list[str] = []
    if certify_fn is not None and survivors and finalist_k > 0:
        survivors.sort(key=lambda item: -float(item[2]['decode_tok_s']))
        top = survivors[:finalist_k]
        # Dedicated serial queue per GPU so two certifications never contend on the same GPU
        cert_queues: list[list[tuple[str, variant_matrix.VariantCombo]]] = [[] for _ in gpus]
        for i, (cid, combo, _) in enumerate(top):
            cert_queues[i % len(gpus)].append((cid, combo))

        def _cert_worker(slot_idx: int) -> list[tuple[str, dict[str, Any]]]:
            gpu = gpus[slot_idx]
            port = base_port + 20 + slot_idx * 4
            out_local = []
            for cid, combo in cert_queues[slot_idx]:
                try:
                    cert = dict(certify_fn(cid, combo, gpu, port))
                    cert['certified'] = True
                except Exception as exc:
                    cert = {'id': cid, 'decode_tok_s': None, 'parity': False, 'status': 'certify_error', 'error': str(exc), 'certified': False}
                cert.setdefault('id', cid)
                cert['gpu'] = gpu
                out_local.append((cid, cert))
            return out_local

        active_slots = [i for i, q in enumerate(cert_queues) if q]
        with _gpu_workers([gpus[i] for i in active_slots]) as workers:
            for fut in as_completed([workers[gpus[i]].submit(_cert_worker, i) for i in active_slots]):
                for cid, cert in fut.result():
                    results_by_id[cid] = cert
                    certified_ids.append(cid)
    tier2_s = round(time.monotonic() - t_cert0, 3)
    total_s = round(tier1_s + tier2_s, 3)
    ordered = [results_by_id[f'{wave_id}-{idx}'] for idx in range(1, len(combos) + 1)]
    engines_per_hr = round((len(combos) / total_s) * 3600.0, 1) if total_s > 0 else 0.0
    return {
        'results': ordered,
        'screened_survivors': len(survivors),
        'certified_ids': certified_ids,
        'timing': {
            'tier1_screen_s': tier1_s,
            'tier2_certify_s': tier2_s,
            'total_gpu_sweep_s': total_s,
            'engines_per_hour': engines_per_hr,
            'gpus_used': len(gpus),
        },
    }
