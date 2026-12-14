"""Self-contained LabControl/CommandAdapter tests using synthetic OCI and ifbench evidence.

No GPU, Docker, downloaded weights, or live engine is required. The real mailbox,
adapter subprocess, custody checks and LabFeedback verifier remain in the loop.
"""
from __future__ import annotations

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import threading
from typing import Any

import pytest

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from benchmarks.ifbench.bundle import digest as sha256_file
from benchmarks.ifbench.lab_adapter import _build_control_evidence, _extract_bundle_metrics, run_command_adapter
from benchmarks.ifbench.telemetry import CATALOG as IFBENCH_CATALOG, GAP_REASON as IFBENCH_GAP_REASON, NSYS_IDS
from jiuwenswarm.factory import blobstore, contract
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore, digest as canonical_digest
from jiuwenswarm.factory.lab_control.interfaces import LabFeedback
from jiuwenswarm.factory.lab_control.lifecycle import consume_directives
from jiuwenswarm.factory.lab_control.planning import PlanBuilder
from jiuwenswarm.factory.lab_control.service import LabControl
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store


@pytest.fixture(autouse=True)
def windows_filesystem_compatibility(monkeypatch):
    # Test-scoped patches: Linux/Spark exercises the original durability code.
    if os.name == 'nt':
        import stat
        import tempfile

        def atomic_json(path, value):
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-')
            try:
                with os.fdopen(fd, 'w', encoding='utf-8') as stream:
                    json.dump(value, stream, sort_keys=True, indent=2, allow_nan=False)
                    stream.write('\n')
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, path)
            finally:
                Path(temporary).unlink(missing_ok=True)

        def promote(self, partial, sha256):
            target = self.path(sha256)
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                os.replace(partial, target)
            else:
                os.chmod(partial, stat.S_IWRITE | stat.S_IREAD)
                partial.unlink(missing_ok=True)
            return target

        monkeypatch.setattr(Store, '_fsync_dir', staticmethod(lambda path: None))
        monkeypatch.setattr(blobstore, '_fsync_dir', lambda path: None)
        monkeypatch.setattr(blobstore.BlobStore, '_promote', promote)
        monkeypatch.setattr(contract, 'atomic_json', atomic_json)


SPEED_METRICS = ('client_ttft_ms', 'engine_prefill_tok_s', 'engine_decode_tok_s', 'e2e_output_tok_s')
GATES = ('gsm8k_gate', 'ruler_gate', 'determinism_gate', 'zero_truncation_gate',
         'memory_budget_gate', 'disconnect_recovery_gate', 'nsys_profile_gate')
T3_IDS = {key for key, (_, _, tier) in IFBENCH_CATALOG.items() if tier == 'T3'}


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + '\n', encoding='utf-8')


def rehash_bundle(bundle):
    write_json(bundle / 'checksums.json', {
        path.relative_to(bundle).as_posix(): sha256_file(path)
        for path in sorted(bundle.rglob('*')) if path.is_file() and path.name != 'checksums.json'
    })


def make_oci_layout(root: Path, executable_bytes: bytes, *, arch: str = 'arm64') -> dict[str, Any]:
    """Create a minimal valid OCI image layout with a real tar layer containing /opt/llamacpp/llama-server."""
    import io
    import tarfile

    blobs = root / 'blobs' / 'sha256'
    blobs.mkdir(parents=True, exist_ok=True)

    def put_blob(raw: bytes) -> tuple[str, int]:
        hex_digest = hashlib.sha256(raw).hexdigest()
        (blobs / hex_digest).write_bytes(raw)
        return f'sha256:{hex_digest}', len(raw)

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode='w') as tar:
        info = tarfile.TarInfo(name='opt/llamacpp/llama-server')
        info.size = len(executable_bytes)
        info.mode = 0o755
        tar.addfile(info, io.BytesIO(executable_bytes))
    layer_digest, layer_size = put_blob(tar_buf.getvalue())
    config_raw = json.dumps(
        {
            'architecture': arch,
            'os': 'linux',
            'rootfs': {'type': 'layers', 'diff_ids': [layer_digest]},
            'config': {'Entrypoint': ['/opt/llamacpp/llama-server']},
        },
        sort_keys=True,
    ).encode('utf-8')
    config_digest, config_size = put_blob(config_raw)
    manifest_raw = json.dumps(
        {
            'schemaVersion': 2,
            'mediaType': 'application/vnd.oci.image.manifest.v1+json',
            'config': {
                'mediaType': 'application/vnd.oci.image.config.v1+json',
                'digest': config_digest,
                'size': config_size,
            },
            'layers': [
                {
                    'mediaType': 'application/vnd.oci.image.layer.v1.tar',
                    'digest': layer_digest,
                    'size': layer_size,
                }
            ],
        },
        sort_keys=True,
    ).encode('utf-8')
    manifest_digest, manifest_size = put_blob(manifest_raw)
    index = {
        'schemaVersion': 2,
        'manifests': [
            {
                'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'digest': manifest_digest,
                'size': manifest_size,
                'platform': {'os': 'linux', 'architecture': arch},
            }
        ],
    }
    (root / 'index.json').write_text(json.dumps(index, indent=2), encoding='utf-8')
    (root / 'oci-layout').write_text(json.dumps({'imageLayoutVersion': '1.0.0'}), encoding='utf-8')
    return {
        'oci_layout': str(root),
        'manifest_digest': manifest_digest,
        'config_digest': config_digest,
        'executable_sha256': hashlib.sha256(executable_bytes).hexdigest(),
    }


def _full_47_telemetry_records(
    *,
    run_id: str,
    prof_id: str,
    ttft_ms_median: float,
    prefill_tok_s: float,
    decode_tok_s: float,
    gpu_working_set_gib: float,
    host_anon_gib: float,
    mem_available_min_gib: float,
    time_to_ready_s: float,
    storage_read_gb_per_tok: float,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Generate complete three-state telemetry records covering all 47 rev3 CATALOG IDs."""
    formal_values: dict[str, tuple[Any, str]] = {
        'L0.time_to_ready': (time_to_ready_s, 'ifbench'),
        'L0.weight_load': ({'start': 'cold', 'seconds': time_to_ready_s, 'read_gb': 1.18}, 'ifbench'),
        'L0.first_request_ratio': (1.12, 'ifbench'),
        'L0.checkpoint_storage': ({'size_gb': 0.0012, 'files': 1}, 'statvfs + sha256'),
        'L0.run_environment': ({'arch': 'aarch64', 'gpu': 'NVIDIA GB10', 'cuda': '13.0'}, 'ifbench'),
        'L1.ttft_client': (round(ttft_ms_median, 3), 'ifbench'),
        'L1.api_overhead': (1.4, 'ifbench'),
        'L1.token_count_check': ({'missing_usage': 0, 'requests': 10}, 'ifbench'),
        'L1.failed_requests': (0, 'ifbench'),
        'L1.server_cpu': (148.5, '/proc/<pid>/stat'),
        'L2.requests_active': ({'max': 1}, 'ifbench'),
        'L2.slot_states': ({'idle': 1, 'processing': 0}, 'llama-server /slots'),
        'L2.batch_rows': ({'max_ubatch': 2048}, 'llama-server'),
        'L3.prefill_rate': (round(prefill_tok_s, 3), 'llama-server timings'),
        'L3.decode_rate': (round(decode_tok_s, 3), 'llama-server timings'),
        'L3.ttft_engine': (round(max(1.0, ttft_ms_median - 1.4), 3), 'llama-server timings'),
        'L4.token_prob_match': ({'top1_agreement': 1.0, 'mean_kl': 0.0, 'positions': 32}, 'ifbench'),
        'M.gpu_working_set': (gpu_working_set_gib, 'nvidia-smi'),
        'M.host_memory': ({'anonymous': host_anon_gib, 'file_backed': 0.8}, '/proc/<pid>/smaps_rollup'),
        'M.mem_available_min': (mem_available_min_gib, '/proc/meminfo'),
        'M.startup_memory_plan': ({'model': {'CUDA0': gpu_working_set_gib}, 'KV': {'CUDA0': 0.5}}, 'llama-server log'),
        'M.kv_utilization': (18.5, 'llama-server /metrics'),
        'M.prefix_cache_hit': (0.0, 'llama-server /metrics (cache_prompt=false)'),
        'M.storage_read_per_token': (storage_read_gb_per_tok, '/proc/<pid>/io'),
        'L6.gpu_health': ({'clock_mhz': 2410, 'power_w': 48.2, 'temp_c': 54, 'util_pct': 76}, 'nvidia-smi'),
        'L6.cpu_per_core': ({'busy_pct_mean': 22.4, 'cores': 20}, '/proc/stat'),
        'L6.storage_read_rate': (620.0, '/proc/diskstats'),
        'L6.storage_capacity': ({'free_gb': 1740.0, 'total_gb': 2014.6}, 'statvfs'),
        'L6.other_workloads': ([], 'nvidia-smi'),
        'L6.cal.storage_read': (4.34, 'fio calibration'),
        'L6.cal.memory_bandwidth': (273.0, 'babelstream calibration'),
        'L6.cal.compute': (120.5, 'cutlass calibration'),
    }
    nsys_values: dict[str, tuple[Any, str]] = {
        'L0.first_occurrence_cost': (18.6, 'nsys'),
        'L3.gpu_idle_share': ({'idle_pct': 24.3, 'idle_ms': 112.4}, 'nsys'),
        'L4.gpu_time_by_op': ({'gemm_mmq_pct': 58.2, 'attention_pct': 21.4, 'norm_act_pct': 11.8, 'other_pct': 8.6}, 'nsys'),
        'L4.kernels_executed': ({'unique_kernels': 42, 'total_launches': 3840, 'top_kernel': 'mul_mat_q'}, 'nsys'),
        'L5.kernel_launches': ({'count': 3840, 'mean_us': 14.2}, 'nsys'),
        'L5.sync_points': ({'count': 64, 'total_ms': 19.8}, 'nsys'),
    }

    formal_records: list[dict[str, Any]] = []
    profile_records: list[dict[str, Any]] = []
    coverage: dict[str, dict[str, Any]] = {}

    for tid in IFBENCH_CATALOG:
        if tid in formal_values:
            val, src = formal_values[tid]
            rec = {'id': tid, 'value': val, 'status': 'ok', 'source': src}
            formal_records.append(rec)
            coverage[tid] = {**rec, 'evidence': f'runs/{run_id}/telemetry.jsonl'}
        elif tid in nsys_values:
            val, src = nsys_values[tid]
            rec = {'id': tid, 'value': val, 'status': 'ok', 'source': src}
            profile_records.append(rec)
            coverage[tid] = {**rec, 'evidence': f'runs/{prof_id}/telemetry.jsonl'}
        else:
            status, note = IFBENCH_GAP_REASON.get(tid, ('unavailable', 'not collected'))
            rec = {'id': tid, 'value': None, 'status': status, 'source': 'ifbench', 'note': note}
            formal_records.append(rec)
            coverage[tid] = {**rec, 'evidence': f'runs/{run_id}/telemetry.jsonl'}

    # Add rev4 L2.disconnect_recovery so disconnect_recovery_gate passes cleanly
    disc = {'id': 'L2.disconnect_recovery', 'value': {'passed': True, 'idle_s': 2.1, 'anon_delta_gib': 0.01}, 'status': 'ok', 'source': 'ifbench'}
    formal_records.append(disc)
    coverage['L2.disconnect_recovery'] = {**disc, 'evidence': f'runs/{run_id}/telemetry.jsonl'}

    return formal_records, profile_records, coverage


def make_synthetic_ifbench_bundle(
    bundle_dir: Path,
    *,
    release_digest: str | None,
    executable_sha256: str,
    image_digest: str,
    source_head_tree: str | None,
    model_file_name: str,
    model_sha256: str,
    ttft_s: tuple[float, float, float] = (0.42, 0.40, 0.65),
    prompt_ms: tuple[float, float, float] = (380.0, 370.0, 390.0),
    predicted_ms: tuple[float, float, float] = (800.0, 790.0, 810.0),
    elapsed_s: tuple[float, float, float] = (1.30, 1.25, 1.28),
    gpu_working_set_gib: float = 12.4,
    host_anon_gib: float = 3.6,
    mem_available_min_gib: float = 96.5,
    time_to_ready_s: float = 3.2,
    storage_read_gb_per_tok: float = 0.04,
    include_profile_run: bool = True,
    rev4_dir: Path | None = None,
) -> Path:
    """Create a complete, schema- and checksum-verified ifbench bundle (all 47 telemetry IDs + quality + nsys)."""
    from benchmarks.ifbench.bundle import digest as file_digest

    bundle_dir.mkdir(parents=True, exist_ok=True)
    run_id = '20261203T120000Z-compact'
    prof_id = '20261203T121000Z-profile'
    run_dir = bundle_dir / 'runs' / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    t0 = 1796300000.0
    m0 = 100.0
    req_rows: list[dict[str, Any]] = []

    # 1. pp512_tg32 (3 repeats, with prompt_ms + predicted_ms + ttft_s + elapsed_s)
    perf_start = t0
    for idx in range(3):
        t_send = t0 + idx * 5.0
        m_send = m0 + idx * 5.0
        req_rows.append({
            'request_id': f'perf-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'stream_completed': True,
            'finish_reason': 'length',
            't_send_unix': t_send,
            't_done_unix': t_send + elapsed_s[idx],
            't_send_monotonic': m_send,
            'elapsed_s': elapsed_s[idx],
            'ttft_s': ttft_s[idx],
            'input_tokens': 512,
            'output_tokens': 32,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 32.0 / elapsed_s[idx],
            'timings': {
                'prompt_n': 512,
                'prompt_ms': prompt_ms[idx],
                'predicted_n': 32,
                'predicted_ms': predicted_ms[idx],
            },
            'request': {'stream': True, 'cache_prompt': False, 'temperature': 0, 'max_tokens': 32, 'logprobs': None},
        })
    perf_end = t0 + 14.0

    # 2. gsm8k_sample (3 questions)
    gsm_start = t0 + 20.0
    for idx in range(3):
        t_send = gsm_start + idx * 2.0
        req_rows.append({
            'request_id': f'gsm-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'finish_reason': 'stop',
            't_send_unix': t_send,
            't_done_unix': t_send + 0.5,
            't_send_monotonic': m0 + 20.0 + idx * 2.0,
            'elapsed_s': 0.5,
            'input_tokens': 120,
            'output_tokens': 40,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 40.0 / 0.5,
            'request': {'prompt': f'GSM8K problem {idx}', 'cache_prompt': False, 'temperature': 0, 'max_tokens': 1024},
        })
    gsm_end = gsm_start + 7.0

    # 3. ruler_sample (2 frozen prompts from data/compact-ruler-inputs.jsonl)
    ruler_inputs_path = REPO / 'benchmarks' / 'ifbench' / 'data' / 'compact-ruler-inputs.jsonl'
    ruler_rows = [
        json.loads(line) for line in ruler_inputs_path.read_text(encoding='utf-8').splitlines() if line.strip()
    ]
    ruler_start = t0 + 30.0
    ruler_results_obj: dict[str, dict[str, Any]] = {}
    ruler_scores_flat: dict[str, Any] = {}
    for idx, rrow in enumerate(ruler_rows):
        t_send = ruler_start + idx * 2.0
        in_tok = 1920 + idx * 80
        req_rows.append({
            'request_id': f'ruler-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'finish_reason': 'stop',
            't_send_unix': t_send,
            't_done_unix': t_send + 0.6,
            't_send_monotonic': m0 + 30.0 + idx * 2.0,
            'elapsed_s': 0.6,
            'input_tokens': in_tok,
            'output_tokens': 24,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 24.0 / 0.6,
            'request': {
                'prompt': rrow['prompt'],
                'stop': ['\nQuestion:'],
                'cache_prompt': False,
                'temperature': 0,
                'max_tokens': 128,
            },
        })
        task_name = rrow['task']
        ruler_results_obj[task_name] = {
            'selected_sample_match': 1.0,
            'actual_input_tokens': in_tok,
            'truncated': 0,
        }
        ruler_scores_flat[f'{task_name} selected_sample_match'] = 1.0
        ruler_scores_flat[f'{task_name} actual_input_tokens'] = in_tok
        ruler_scores_flat[f'{task_name} truncated'] = 0
    ruler_end = ruler_start + 6.0

    # 4. infer_check_sample (1 prompt x 2 repeats)
    det_start = t0 + 40.0
    for idx in range(2):
        t_send = det_start + idx * 2.0
        req_rows.append({
            'request_id': f'det-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'finish_reason': 'stop',
            't_send_unix': t_send,
            't_done_unix': t_send + 0.4,
            't_send_monotonic': m0 + 40.0 + idx * 2.0,
            'elapsed_s': 0.4,
            'input_tokens': 64,
            'output_tokens': 24,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 24.0 / 0.4,
            'text': 'Deterministic final answer: 42.',
            'request': {
                'prompt': 'Solve 6 * 7.',
                'cache_prompt': False,
                'temperature': 0,
                'max_tokens': 512,
                'seed': 1234,
                'reasoning_effort': 'low',
            },
        })
    det_end = det_start + 5.0

    (run_dir / 'requests.jsonl').write_text(
        '\n'.join(json.dumps(r) for r in req_rows) + '\n', encoding='utf-8'
    )

    gsm_dir = run_dir / 'bench' / 'gsm8k_sample'
    gsm_dir.mkdir(parents=True, exist_ok=True)
    (gsm_dir / 'results_2026-12-03.json').write_text(
        json.dumps({
            'results': {'gsm8k': {'exact_match,strict-match': 1.0}},
            'n-samples': {'gsm8k': {'effective': 3}},
        }),
        encoding='utf-8',
    )
    ruler_dir = run_dir / 'bench' / 'ruler_sample'
    ruler_dir.mkdir(parents=True, exist_ok=True)
    (ruler_dir / 'results_2026-12-03.json').write_text(
        json.dumps({'results': ruler_results_obj}),
        encoding='utf-8',
    )
    det_dir = run_dir / 'bench' / 'infer_check_sample'
    det_dir.mkdir(parents=True, exist_ok=True)
    (det_dir / 'determinism_results.json').write_text(
        json.dumps({'results': [{'prompt': 'Solve 6 * 7.', 'determinism_score': 1.0}]}),
        encoding='utf-8',
    )

    benchmarks = [
        {'benchmark': 'pp512_tg32', 'outcome': 'ok', 't_start': perf_start, 't_end': perf_end},
        {
            'benchmark': 'gsm8k_sample',
            'outcome': 'ok',
            't_start': gsm_start,
            't_end': gsm_end,
            'scores': {'gsm8k exact_match,strict-match': 1.0, 'gsm8k sample_len': 3},
        },
        {
            'benchmark': 'ruler_sample',
            'outcome': 'ok',
            't_start': ruler_start,
            't_end': ruler_end,
            'scores': ruler_scores_flat,
        },
        {
            'benchmark': 'infer_check_sample',
            'outcome': 'ok',
            't_start': det_start,
            't_end': det_end,
            'scores': {'determinism_score_mean': 1.0, 'prompts': 1, 'fully_identical_prompts': 1},
        },
    ]

    engine_meta: dict[str, Any] = {
        'name': 'llama-server',
        'executable_sha256': executable_sha256,
        'image': image_digest,
    }
    if source_head_tree:
        engine_meta['source_head_tree'] = source_head_tree
    manifest: dict[str, Any] = {
        'run_id': run_id,
        'set': 'compact',
        'engine': engine_meta,
        'checkpoint': {'sha256': {model_file_name: model_sha256}},
    }
    if release_digest:
        manifest['release_digest'] = release_digest
    (run_dir / 'manifest.json').write_text(json.dumps(manifest, indent=2), encoding='utf-8')
    (run_dir / 'config.toml').write_text('[server]\nengine_name = "llama-server"\n', encoding='utf-8')
    run_report = {
        'run_id': run_id,
        'status': 'completed',
        'comparable': True,
        'profile': None,
        'benchmarks': benchmarks,
    }
    (run_dir / 'report.json').write_text(json.dumps(run_report, indent=2), encoding='utf-8')

    prefill_mid = 512.0 / (sorted(prompt_ms)[1] / 1000.0)
    decode_mid = 31.0 / (sorted(predicted_ms)[1] / 1000.0)
    ttft_mid_ms = sorted(ttft_s)[1] * 1000.0
    formal_records, profile_records, coverage = _full_47_telemetry_records(
        run_id=run_id,
        prof_id=prof_id,
        ttft_ms_median=ttft_mid_ms,
        prefill_tok_s=prefill_mid,
        decode_tok_s=decode_mid,
        gpu_working_set_gib=gpu_working_set_gib,
        host_anon_gib=host_anon_gib,
        mem_available_min_gib=mem_available_min_gib,
        time_to_ready_s=time_to_ready_s,
        storage_read_gb_per_tok=storage_read_gb_per_tok,
    )
    (run_dir / 'telemetry.jsonl').write_text(
        '\n'.join(json.dumps(r) for r in formal_records) + '\n', encoding='utf-8'
    )

    handoff_runs: list[dict[str, Any]] = [{
        'run_id': run_id,
        'set': 'compact',
        'status': 'completed',
        'comparable': True,
        'profiler_attached': False,
        'benchmarks': benchmarks,
    }]

    if include_profile_run:
        prof_dir = bundle_dir / 'runs' / prof_id
        (prof_dir / 'nsys').mkdir(parents=True, exist_ok=True)
        (prof_dir / 'manifest.json').write_text(
            json.dumps({**manifest, 'run_id': prof_id, 'set': 'profile', 'profiler': {'tool': 'Nsight Systems'}}),
            encoding='utf-8',
        )
        (prof_dir / 'config.toml').write_text('[profile]\nnsys = "nsys"\n', encoding='utf-8')
        (prof_dir / 'report.json').write_text(
            json.dumps({'run_id': prof_id, 'status': 'completed', 'comparable': False, 'benchmarks': [],
                        'profile': [{'label': 'first', 'ok': True, 't0': 1.0, 't_first': 2.0,
                                     't_last': 3.0, 't1': 4.0, 'tokens': 16}]}),
            encoding='utf-8',
        )
        (prof_dir / 'telemetry.jsonl').write_text(
            '\n'.join(json.dumps(r) for r in profile_records) + '\n', encoding='utf-8'
        )
        (prof_dir / 'nsys' / 'profile.nsys-rep').write_bytes(b'synthetic-nsys-rep')
        import sqlite3
        with sqlite3.connect(prof_dir / 'nsys' / 'profile.sqlite') as db:
            db.execute('CREATE TABLE CUPTI_ACTIVITY_KIND_KERNEL (start INTEGER, end INTEGER)')
            db.execute('INSERT INTO CUPTI_ACTIVITY_KIND_KERNEL VALUES (1, 2)')
        (prof_dir / 'nsys' / 'profile_summary.json').write_text(
            json.dumps({'clock': 'TARGET_INFO_SESSION_START_TIME',
                        'windows': {'first prefill': {'kernels': 1}, 'first decode': {'kernels': 1}}}),
            encoding='utf-8',
        )
        handoff_runs.append({
            'run_id': prof_id,
            'set': 'profile',
            'status': 'completed',
            'comparable': False,
            'profiler_attached': True,
            'benchmarks': [],
        })

    (bundle_dir / 'coverage.json').write_text(json.dumps(coverage, indent=2), encoding='utf-8')
    (bundle_dir / 'handoff.json').write_text(
        json.dumps({'schema_version': 1, 'runs': handoff_runs}, indent=2), encoding='utf-8'
    )
    checksums = {
        p.relative_to(bundle_dir).as_posix(): file_digest(p)
        for p in sorted(bundle_dir.rglob('*'))
        if p.is_file() and p.name != 'checksums.json'
    }
    (bundle_dir / 'checksums.json').write_text(json.dumps(checksums, indent=2), encoding='utf-8')

    if rev4_dir is not None:
        rev4_dir.mkdir(parents=True, exist_ok=True)
        rev4_summary = {
            'L1.truncation_rate': {
                'id': 'L1.truncation_rate',
                'status': 'ok',
                'evidence': f'runs/{run_id}/telemetry.jsonl',
                'value': {'selected': {'total': {'requests': 7, 'length': 0, 'percent': 0.0}}},
            },
            'M.storage_read_split': {
                'id': 'M.storage_read_split',
                'status': 'ok',
                'evidence': f'runs/{run_id}/telemetry.jsonl',
                'value': {
                    'prefill_read_GB_bounds': [0.42, 0.48],
                    'decode_read_GB_bounds': [0.18, 0.22],
                },
            },
        }
        (rev4_dir / 'rev4-summary.json').write_text(json.dumps(rev4_summary, indent=2), encoding='utf-8')

    return bundle_dir


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        [
            'git', '-C', str(root),
            '-c', 'user.name=mini-workflow',
            '-c', 'user.email=mini-workflow@example.invalid',
            '-c', 'commit.gpgSign=false',
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _make_lineage(target_profile: str, model_sha256: str, pack_members_sha256: str) -> dict[str, Any]:
    return {
        'test_graph_rev': 'mini-wf-v1',
        'knowledge_rev': 'mini-wf-knowledge-v1',
        'model': {
            'checkpoint_revision': model_sha256,
            'effective_compute_dtype': 'gguf-retained',
            'chat_template_sha256': hashlib.sha256(b'default').hexdigest(),
            'pack_members_sha256': pack_members_sha256,
        },
        'runtime': {
            'target_profile': target_profile,
            'cache_state': 'cold',
            'driver_cuda_os': 'cuda-13.0-gb10',
        },
        'workload': {'digest': hashlib.sha256(b'ifbench-compact-pp512-tg32').hexdigest()},
        'tool_versions': {'ifbench': '0.4.1'},
    }


def make_contract(model, revision):
    metrics = {
        name: {'unit': 'ms' if name == 'client_ttft_ms' else 'tokens/s',
               'better': 'lower' if name == 'client_ttft_ms' else 'higher',
               'how': 'Three unprofiled 512/32 request samples from the synthetic bundle.'}
        for name in SPEED_METRICS
    }
    return {
        'schema': 'factory.contract/2', 'contract_id': 'ifbench-control-fixture-v1', 'version': 1,
        'title': 'ifbench retained OCI adapter integration',
        'purpose': 'Verify the LabControl to ifbench feedback boundary with synthetic evidence.',
        'scope': {'covers': ['Four speed metrics, seven gates and 47 telemetry IDs'],
                  'excludes': ['Live inference and GPU profiling']},
        'target': {'profile': 'spark-gb10', 'requires': {'arch': 'arm64'}},
        'subject': {
            'engine': {'name': 'llama.cpp', 'source': 'https://github.com/ggml-org/llama.cpp', 'revision': revision},
            'model': {'name': 'fixture', 'files': [
                {'name': model.name, 'size': model.stat().st_size, 'sha256': sha256_file(model)}]},
        },
        'workload': {'tool': 'llama-server', 'argv': ['-m', '{model}'], 'env': {}, 'requests': [
            {'id': 'pp512_tg32', 'params': {'prompt_tokens': 512, 'max_tokens': 32, 'repeats': 3, 'temperature': 0}},
            {'id': 'gsm8k_sample', 'params': {'questions': 3, 'max_tokens': 1024, 'temperature': 0}},
            {'id': 'ruler_sample', 'params': {'context_tokens_approx': 2048, 'max_tokens': 128, 'temperature': 0}},
            {'id': 'infer_check_sample', 'params': {'prompts': 1, 'repeats': 2, 'max_tokens': 512, 'seed': 1234}},
        ]},
        'arms': [{'id': 'baseline', 'role': 'baseline', 'summary': 'Pinned baseline'},
                 {'id': 'candidate', 'role': 'candidate', 'from': 'baseline', 'summary': 'Candidate'}],
        'measurement': {'primary': 'client_ttft_ms', 'metrics': metrics,
                        'protocol': {'repeats': 3, 'order': 'ABBA'}},
        'correctness': {'equivalence': 'approximate', 'checks': [
            {'id': gate, 'does': gate.replace('_', ' '),
             'applies_to': ['candidate'] if gate == 'nsys_profile_gate' else ['baseline', 'candidate'],
             'required': gate not in {'disconnect_recovery_gate', 'nsys_profile_gate'}}
            for gate in GATES
        ]},
        'limits': {'wall_clock_s': 5400},
        'execution': {'by': 'lab_agent', 'lab_profile': 'spark-gb10'},
        'extensions': {
            'factory.ifbench': {'adapter': 'compact', 'version': 1},
            'factory.lab-control': {
                'thresholds_frozen': True,
                'thresholds': {name: {'max': 5000.0} if name == 'client_ttft_ms' else {'min': 0.5}
                               for name in SPEED_METRICS},
                'phase_caps': {'admit_build_s': 600, 'smoke_s': 600, 'benchmark_s': 1800, 'profile_s': 1800},
            },
        },
    }


def make_planner(document):
    catalog = {}
    for test_id, gate, request in (
        ('smoke_gsm8k', 'gsm8k_gate', 'gsm8k_sample'),
        ('smoke_ruler', 'ruler_gate', 'ruler_sample'),
        ('smoke_determinism', 'determinism_gate', 'infer_check_sample'),
        ('gate_zero_truncation', 'zero_truncation_gate', None),
        ('gate_memory_budget', 'memory_budget_gate', None),
        ('gate_disconnect_recovery', 'disconnect_recovery_gate', None),
        ('profile_nsys', 'nsys_profile_gate', None),
    ):
        profiled = gate == 'nsys_profile_gate'
        test = {'id': test_id, 'arms': ['candidate'] if profiled else ['baseline', 'candidate'], 'check': gate}
        if request:
            test['requests'] = [request]
        catalog[test_id] = {'phase': 'profile' if profiled else 'smoke', 'profiled': profiled, 'test': test}
    catalog['speed_pp512_tg32'] = {
        'phase': 'benchmark', 'profiled': False,
        'test': {'id': 'speed_pp512_tg32', 'arms': ['baseline', 'candidate'],
                 'measure': list(SPEED_METRICS), 'requests': ['pp512_tg32'], 'repeats': 3},
    }
    telemetry = {
        metric: {'tier': tier, **({'hooks': [metric + '_hook']} if tier == 'T3' else {})}
        for metric, (_, _, tier) in IFBENCH_CATALOG.items()
    }
    policy = document['extensions']['factory.lab-control']
    return PlanBuilder(catalog, {
        'plan_version': 'ifbench-control-test-v1',
        'required_tests': [key for key in catalog if key != 'profile_nsys'],
        'smoke_tests': [key for key in catalog if key.startswith('smoke_') or key in
                        {'gate_zero_truncation', 'gate_memory_budget'}],
        'thresholds': policy['thresholds'], 'phase_caps': policy['phase_caps'],
    }, telemetry)


@pytest.fixture(params=['dir', 'http'])
def control_workflow(tmp_path, monkeypatch, request):
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join(filter(None, (str(REPO), os.environ.get('PYTHONPATH')))))
    for key in ('IFBENCH_BUNDLE', 'IFBENCH_REV4', 'IFBENCH_ARM_BUNDLES', 'IFBENCH_ARM_REV4',
                'IFBENCH_CONFIG', 'FACTORY_LAB_ADMISSION'):
        monkeypatch.delenv(key, raising=False)
    source = tmp_path / 'source'
    source.mkdir()
    _git(source, 'init', '-q')
    commits = {}
    for arm in ('baseline', 'candidate'):
        (source / 'engine.txt').write_text(arm, encoding='utf-8')
        _git(source, 'add', 'engine.txt')
        _git(source, 'commit', '-q', '-m', arm)
        commits[arm] = _git(source, 'rev-parse', 'HEAD')
    model = tmp_path / 'fixture.gguf'
    model.write_bytes(b'GGUF-synthetic-fixture' * 64)
    document = make_contract(model, commits['candidate'])
    contract_path = tmp_path / 'contract.json'
    write_json(contract_path, document)
    store = Store(tmp_path / 'store')
    store.create_task({'task_id': 'adapter-test', 'objective': document['purpose'], 'contract_id': str(contract_path)})
    mailbox = Mailbox(tmp_path / 'mailbox')
    server = thread = None
    try:
        if request.param == 'http':
            server = MailboxServer(('127.0.0.1', 0), mailbox, {'factory': 'fixture-factory', 'lab': 'fixture-lab'})
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = f'http://127.0.0.1:{server.server_port}'
            factory_box = RemoteMailbox(url, 'fixture-factory', cache=tmp_path / 'factory-cache', retries=1)
            lab_box = RemoteMailbox(url, 'fixture-lab', cache=tmp_path / 'lab-cache', retries=1)
        else:
            factory_box = lab_box = mailbox
        manager = LabManager(store, factory_box, route='mailbox')
        history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
        control = LabControl({'spark-test': manager}, TargetRegistry([Target('spark-test', 'team-test')]),
                             make_planner(document), history, shared_roots=[source])
        agent = LabAgent(lab_box, name='spark-test', kind='command', profile='spark-gb10',
                         cache=tmp_path / 'blobs', state=tmp_path / 'agent-state')
        ready, bundles, rev4 = {}, {}, {}
        for arm in ('baseline', 'candidate'):
            oci = make_oci_layout(tmp_path / ('oci-' + arm), (arm + '-executable').encode())
            ready[arm] = control.code_ready({
                'task_id': 'adapter-test', 'node_id': 'deliver', 'team_id': 'team-test', 'idem_key': arm,
                'source_ref': {'checkout': str(source), 'commit': commits[arm], 'base': commits['baseline'],
                               'recipe': 'llama-server-cuda-sm121'},
                'contract_ref': {'id': str(contract_path), 'sha256': sha256_file(contract_path)},
            }, release_options={
                'engine': {'oci_layout': oci['oci_layout'], 'platform': 'linux/arm64', 'profile': 'spark-gb10',
                           'executable': {'path': '/opt/llamacpp/llama-server', 'sha256': oci['executable_sha256']}},
                'pack_files': [str(model)], 'pack_root': str(tmp_path),
            })
            assert ready[arm]['ack'], ready[arm]
            release = control._codes[ready[arm]['code_id']]['release']
            rev4[arm] = tmp_path / ('rev4-' + arm)
            scale = 2.0 if arm == 'baseline' else 1.0
            bundles[arm] = make_synthetic_ifbench_bundle(
                tmp_path / ('bundle-' + arm), release_digest=release['release_digest'],
                executable_sha256=oci['executable_sha256'], image_digest=oci['config_digest'],
                source_head_tree=ready[arm]['source']['subject']['identity']['head_tree'],
                model_file_name=model.name, model_sha256=sha256_file(model),
                ttft_s=tuple(scale * value for value in (0.40, 0.39, 0.64)),
                prompt_ms=tuple(scale * value for value in (380.0, 370.0, 390.0)),
                predicted_ms=tuple(scale * value for value in (600.0, 595.0, 605.0)),
                elapsed_s=tuple(scale * value for value in (1.05, 1.02, 1.06)), rev4_dir=rev4[arm],
            )
        base_release = control._codes[ready['baseline']['code_id']]['release']
        lineage = _make_lineage('spark-gb10', sha256_file(model), canonical_digest(base_release['document']['pack']['members']))
        yield {'root': tmp_path, 'control': control, 'agent': agent, 'manager': manager, 'history': history,
               'ready': ready, 'bundles': bundles, 'rev4': rev4, 'lineage': lineage}
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        store.close()


def run_stage(workflow, stage, *, expect_failure=False):
    control, manager = workflow['control'], workflow['manager']
    seed = stage == 'baseline_seed'
    candidate = 'baseline' if seed else 'candidate'
    purpose = 'fast_screening' if seed else stage
    submitted = control.submit(workflow['ready'][candidate]['code_id'], {
        'proposal_id': stage, 'team_id': 'team-test', 'target_affinity': 'spark-test', 'purpose': purpose,
        'hypothesis_id': 'faster-engine', 'changed_components': ['engine'],
        'requested_tests': ['speed_pp512_tg32', 'gate_disconnect_recovery', 'profile_nsys'],
        'requested_telemetry': sorted(IFBENCH_CATALOG), 'baseline_ref': None if seed else 'baseline',
        't3_policy': 'degrade_to_unavailable', 'time_budget_s': 4800, 'idem_key': stage,
    }, lineage=workflow['lineage'], arm_subjects={'baseline': 'base', 'candidate': 'candidate'},
        subjects={'base': workflow['ready']['baseline']['source']['subject']})
    assert submitted['ack'], submitted
    dispatched = control.dispatch_next()
    assert dispatched['ack'], dispatched
    # Distinct directories are required even when seeding from the same retained build.
    import shutil
    baseline_copy = workflow['root'] / (stage + '-base')
    shutil.copytree(workflow['bundles']['baseline'], baseline_copy)
    baseline_rev4 = workflow['root'] / (stage + '-base-rev4')
    shutil.copytree(workflow['rev4']['baseline'], baseline_rev4)
    command = (
        f'"{Path(sys.executable).as_posix()}" -m benchmarks.ifbench.lab_adapter '
        '{package} {output} {payloads} '
        f'--arm-bundle "baseline={baseline_copy.as_posix()}" '
        f'--arm-bundle "candidate={workflow["bundles"][candidate].as_posix()}" '
        f'--arm-rev4 "baseline={baseline_rev4.as_posix()}" '
        f'--arm-rev4 "candidate={workflow["rev4"][candidate].as_posix()}"'
    )
    adapter = CommandAdapter(command, workflow['root'] / 'commands', verify_blobs=True)
    logs = []
    for _ in range(2):
        serve(workflow['agent'], adapter, once=True, log=logs.append)
    thread = manager.mailbox.thread(dispatched['request_id'])
    if expect_failure:
        assert thread['state'] != 'reported', thread
        return thread, logs
    assert thread['state'] == 'reported', (thread, logs)
    collected = control.collect(dispatched['run_id'])
    assert collected['ack'], collected
    feedback = collected['feedback']
    assert LabFeedback.from_dict(feedback).to_dict() == feedback
    receipt = manager.report('adapter-test', dispatched['request_id'])
    assert receipt['valid'] and receipt['problems'] == [], receipt
    report = json.loads(manager.store.artifact_bytes('adapter-test', dispatched['request_id'] + ':report.json'))['body']
    attachment = next(row for row in receipt['report']['files'] if row['name'] == 'control-evidence.json')
    evidence = json.loads(manager.store.artifact_bytes('adapter-test', attachment['artifact_id']))
    package = manager.mailbox.package(dispatched['request_id'])
    consume_directives(workflow['agent'], dispatched['request_id'], lambda directive: {'ack': True}, target_id='spark-test')
    cleaned = control.complete_cleanup(dispatched['run_id'])
    assert cleaned['ack'] and cleaned['target']['state'] == 'ready', cleaned
    if seed:
        workflow['history'].pin_baseline('baseline', dispatched['version_id'])
    return feedback, report, evidence, package


def test_lab_control_feedback_over_directory_and_http_mailboxes(control_workflow):
    expected = {'baseline_seed': 'inconclusive', 'fast_screening': 'screening_pass',
                'diagnostic_profiling': 'diagnostic_only', 'acceptance_validation': 'pass'}
    for stage, verdict in expected.items():
        feedback, report, evidence, package = run_stage(control_workflow, stage)
        assert feedback['report_validity'] == 'valid', feedback
        assert feedback['acceptance_verdict'] == verdict, feedback
        assert feedback['failure_class'] == 'none'
        assert feedback['machine_readiness'] == 'ready'
        assert report['setup']['started_at'] < report['setup']['ended_at']
        assert {row['check'] for row in report['checks']} == set(GATES)
        assert all(row['verdict'] == 'pass' for row in report['checks'])
        for arm in ('baseline', 'candidate'):
            cells = {row['metric']: row for row in report['results'] if row['arm'] == arm}
            assert set(SPEED_METRICS) <= set(cells)
            assert cells['client_ttft_ms']['statistic'] == 'median'
            assert cells['client_ttft_ms']['value'] == statistics.median(cells['client_ttft_ms']['samples'])
            assert cells['client_ttft_ms']['value'] != statistics.mean(cells['client_ttft_ms']['samples'])
        telemetry = feedback['telemetry']
        assert set(telemetry) == set(IFBENCH_CATALOG)
        assert len(telemetry) == 47
        assert Counter(row['status'] for row in telemetry.values()) == {'ok': 38, 'not_applicable': 4, 'unavailable': 5}
        for metric in NSYS_IDS:
            assert telemetry[metric]['status'] == 'ok' and telemetry[metric]['value'] is not None
        for metric in T3_IDS:
            assert telemetry[metric]['status'] == 'unavailable' and telemetry[metric]['value'] is None
        for row in telemetry.values():
            if row['status'] != 'ok':
                assert row['value'] is None and row['reason']
        assert evidence['schema'] == 'factory.lab-control-evidence/1'
        assert evidence['plan_sha256'] == evidence_plan_digest(package['lab_task']['extensions']['factory.lab-control'])
        assert any(ref['name'] == 'control-evidence.json' and ref['ingest_ack'] is True for ref in feedback['artifact_refs'])
        if stage in {'fast_screening', 'acceptance_validation'}:
            assert feedback['comparison_mode'] == ('paired_ab' if stage == 'acceptance_validation' else 'historical')
            for metric in SPEED_METRICS:
                delta = feedback['baseline_deltas'][f'{metric}/pp512_tg32/speed_pp512_tg32/candidate']
                if stage == 'acceptance_validation':
                    assert delta['speedup'] > 1.8
                else:
                    assert delta['delta'] < 0 if metric == 'client_ttft_ms' else delta['delta'] > 0
        if stage == 'acceptance_validation':
            assert len(evidence['paired_samples']) == 12
            for metric in SPEED_METRICS:
                pairs = [row for row in evidence['paired_samples'] if row['metric'] == metric]
                assert [row['order'] for row in pairs] == ['AB', 'BA', 'AB']
                assert all(row['profiled'] is False for row in pairs)
                assert all(row['base_release_digest'] for row in pairs)
        else:
            assert evidence['paired_samples'] == []


def test_release_digest_mismatch_fails_closed_in_command_adapter(control_workflow):
    bundle = control_workflow['bundles']['baseline']
    manifest_path = next(path for path in (bundle / 'runs').glob('*/manifest.json')
                         if 'release_digest' in json.loads(path.read_text(encoding='utf-8')))
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    manifest['release_digest'] = '0' * 64
    write_json(manifest_path, manifest)
    rehash_bundle(bundle)
    thread, logs = run_stage(control_workflow, 'baseline_seed', expect_failure=True)
    assert 'bundle release identity is missing or mismatched' in json.dumps([thread, logs])


@pytest.mark.parametrize('metric_id', sorted(T3_IDS))
def test_spoofed_uninstrumented_t3_stays_unavailable(metric_id):
    package = {
        'contract': {'document': {'arms': [{'id': 'candidate', 'role': 'candidate'}]}},
        'lab_task': {'arms': {'candidate': {'subject': 'candidate'}}, 'tests': [], 'extensions': {
            'factory.lab-control': {'purpose': 'fast_screening', 'context': {},
                                   'expected_telemetry': {metric_id: {'status': 'unavailable', 'required_hooks': ['trace']}}},
        }},
    }
    evidence = _build_control_evidence(package, {'checks': [], 'results': []}, {
        'candidate': {'coverage': {metric_id: {'status': 'ok', 'value': 0.99, 'source': 'spoofed'}}},
    })
    assert evidence['telemetry'][metric_id] == {
        'status': 'unavailable', 'value': None, 'reason': 'Uninstrumented T3 hooks: trace',
    }


def test_unknown_deliverable_is_rejected_with_lab_control(tmp_path):
    package = {'contract': {'id': 'ifbench-control-fixture-v1', 'document': {'extensions': {'factory.ifbench': {}}}},
               'lab_task': {'arms': {'candidate': {'subject': 'candidate'}},
                            'deliverables': {'files': [{'name': 'control-evidence.json'}, {'name': 'unknown.json'}]},
                            'extensions': {'factory.lab-control': {'purpose': 'fast_screening'}}}}
    path = tmp_path / 'package.json'
    write_json(path, package)
    with pytest.raises(ValueError, match='Unsupported deliverable'):
        run_command_adapter(path, tmp_path / 'out')


@pytest.fixture
def synthetic_bundle(tmp_path):
    return make_synthetic_ifbench_bundle(
        tmp_path / 'bundle', release_digest='a' * 64, executable_sha256='b' * 64,
        image_digest='sha256:' + 'c' * 64, source_head_tree='d' * 40,
        model_file_name='fixture.gguf', model_sha256='e' * 64,
    )


@pytest.mark.parametrize('aggregate', [None, 777.0])
def test_ttft_uses_median_and_preserves_explicit_aggregate(synthetic_bundle, aggregate):
    if aggregate is not None:
        extracted = _extract_bundle_metrics(synthetic_bundle)
        selection = extracted['selection']
        selection['performance']['aggregate_client_ttft_ms'] = aggregate
        write_json(synthetic_bundle / 'preflight' / 'final-baseline-selection.json', selection)
        rehash_bundle(synthetic_bundle)
    metric = _extract_bundle_metrics(synthetic_bundle)['metrics']['client_ttft_ms']
    assert metric['statistic'] == 'median'
    assert metric['value'] == (420.0 if aggregate is None else aggregate)
    assert statistics.mean(metric['samples']) != metric['value']


@pytest.mark.parametrize('prompt_ms', [None, 0, -1, True, '380', float('nan'), float('inf'), 1e-323, 99999])
def test_invalid_prefill_timing_does_not_invent_throughput(synthetic_bundle, prompt_ms):
    path = next((synthetic_bundle / 'runs').glob('*/requests.jsonl'))
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    rows[0]['timings']['prompt_ms'] = prompt_ms
    path.write_text('\n'.join(json.dumps(row) for row in rows) + '\n', encoding='utf-8')
    rehash_bundle(synthetic_bundle)
    metrics = _extract_bundle_metrics(synthetic_bundle)['metrics']
    assert 'engine_prefill_tok_s' not in metrics
    assert {'client_ttft_ms', 'engine_decode_tok_s', 'e2e_output_tok_s'} <= set(metrics)


@pytest.mark.parametrize('case', ['valid', 'incomplete', 'comparable', 'report_failed', 'report_comparable', 'other_profiler'])
def test_nsys_gate_requires_completed_separate_nsight_run(synthetic_bundle, case):
    handoff_path = synthetic_bundle / 'handoff.json'
    handoff = json.loads(handoff_path.read_text(encoding='utf-8'))
    profile = next(row for row in handoff['runs'] if row['profiler_attached'])
    run = synthetic_bundle / 'runs' / profile['run_id']
    if case in {'incomplete', 'comparable'}:
        profile['status' if case == 'incomplete' else 'comparable'] = 'failed' if case == 'incomplete' else True
        write_json(handoff_path, handoff)
    elif case in {'report_failed', 'report_comparable'}:
        report = json.loads((run / 'report.json').read_text(encoding='utf-8'))
        report['status' if case == 'report_failed' else 'comparable'] = 'failed' if case == 'report_failed' else True
        write_json(run / 'report.json', report)
    elif case == 'other_profiler':
        manifest = json.loads((run / 'manifest.json').read_text(encoding='utf-8'))
        manifest['profiler']['tool'] = 'Nsight Compute'
        write_json(run / 'manifest.json', manifest)
    rehash_bundle(synthetic_bundle)
    if case == 'comparable':
        with pytest.raises(ValueError, match='profile run incorrectly comparable'):
            _extract_bundle_metrics(synthetic_bundle)
        return
    extracted = _extract_bundle_metrics(synthetic_bundle)
    assert extracted['checks']['nsys_profile_gate']['verdict'] == ('pass' if case == 'valid' else 'fail')
    assert extracted['metrics']['client_ttft_ms']['value'] == 420.0


def test_prefill_uses_prompt_counts_over_engine_time(synthetic_bundle):
    metric = _extract_bundle_metrics(synthetic_bundle)['metrics']['engine_prefill_tok_s']
    assert metric['statistic'] == 'ratio'
    assert metric['samples'] == pytest.approx([512 / 0.38, 512 / 0.37, 512 / 0.39])
    assert metric['value'] == pytest.approx(1536 / 1.14)


# ---------------------------------------------------------------------------
# Multi-model / MiMo / Dense / OpenAI-compatible generalization tests
# ---------------------------------------------------------------------------

def _make_general_bundle(
    bundle_dir: Path,
    *,
    executable_sha256: str = 'f' * 64,
    model_file_name: str = 'mimo-mxfp4.gguf',
    model_sha256: str = '1' * 64,
    perf_name: str = 'pp1024_tg64',
    perf_in: int = 1024,
    perf_out: int = 64,
    perf_repeats: int = 2,
    include_timings: bool = True,
    include_cache_prompt: bool = True,
    gsm_count: int = 2,
    gsm_max_tokens: int = 2048,
    gsm_score: float = 0.6667,
    ruler_tasks: list[tuple[str, int, float]] | None = None,
    ruler_max_tokens: int = 512,
    ruler_stop: list[str] | None = None,
    det_prompts: int = 1,
    det_repeats: int = 2,
    det_max_tokens: int = 1024,
    det_seed: int | None = 42,
    det_reasoning_effort: str | None = None,
    det_score: float = 1.0,
    gpu_ws: float | None = 18.5,
    mem_min: float | None = 22.0,
    dense_model: bool = False,
) -> Path:
    from benchmarks.ifbench.bundle import digest as file_digest

    bundle_dir.mkdir(parents=True, exist_ok=True)
    run_id = '20261204T100000Z-general'
    run_dir = bundle_dir / 'runs' / run_id
    run_dir.mkdir(parents=True, exist_ok=True)

    t0 = 1796400000.0
    m0 = 200.0
    req_rows: list[dict[str, Any]] = []

    # Performance window
    perf_start = t0
    for idx in range(perf_repeats):
        t_send = t0 + idx * 5.0
        elapsed = 1.2 + 0.1 * idx
        body: dict[str, Any] = {'stream': True, 'temperature': 0, 'max_tokens': perf_out, 'logprobs': None}
        if include_cache_prompt:
            body['cache_prompt'] = False
        row: dict[str, Any] = {
            'request_id': f'perf-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'stream_completed': True,
            'finish_reason': 'length',
            't_send_unix': t_send,
            't_done_unix': t_send + elapsed,
            't_send_monotonic': m0 + idx * 5.0,
            'elapsed_s': elapsed,
            'ttft_s': 0.25 + 0.05 * idx,
            'input_tokens': perf_in,
            'output_tokens': perf_out,
            'token_count_source': 'usage',
            'e2e_output_tok_s': perf_out / elapsed,
            'request': body,
        }
        if include_timings:
            row['timings'] = {
                'prompt_n': perf_in,
                'prompt_ms': 220.0 + 10.0 * idx,
                'predicted_n': perf_out,
                'predicted_ms': 600.0 + 20.0 * idx,
            }
        else:
            row['timings'] = None
        req_rows.append(row)
    perf_end = t0 + perf_repeats * 5.0 + 2.0

    # GSM8K window
    gsm_start = perf_end + 10.0
    for idx in range(gsm_count):
        t_send = gsm_start + idx * 2.0
        body = {'prompt': f'MiMo math problem #{idx}', 'temperature': 0, 'max_tokens': gsm_max_tokens}
        if include_cache_prompt:
            body['cache_prompt'] = False
        req_rows.append({
            'request_id': f'gsm-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'finish_reason': 'stop',
            't_send_unix': t_send,
            't_done_unix': t_send + 0.5,
            't_send_monotonic': m0 + 50.0 + idx * 2.0,
            'elapsed_s': 0.5,
            'input_tokens': 310,
            'output_tokens': 180,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 180.0 / 0.5,
            'request': body,
        })
    gsm_end = gsm_start + gsm_count * 2.0 + 2.0

    # RULER window
    tasks_cfg = ruler_tasks or [('niah_single_2', 1420, 1.0), ('mimo_long_qa', 2890, 0.0)]
    ruler_start = gsm_end + 10.0
    ruler_results_obj: dict[str, dict[str, Any]] = {}
    ruler_scores_flat: dict[str, Any] = {}
    for idx, (task_name, in_tok, task_score) in enumerate(tasks_cfg):
        t_send = ruler_start + idx * 2.0
        body = {'prompt': f'Long context task {task_name} prompt', 'temperature': 0, 'max_tokens': ruler_max_tokens}
        if include_cache_prompt:
            body['cache_prompt'] = False
        if ruler_stop is not None:
            body['stop'] = list(ruler_stop)
        req_rows.append({
            'request_id': f'ruler-{idx}',
            'ok': True,
            'http_status': 200,
            'error': None,
            'finish_reason': 'stop',
            't_send_unix': t_send,
            't_done_unix': t_send + 0.6,
            't_send_monotonic': m0 + 90.0 + idx * 2.0,
            'elapsed_s': 0.6,
            'input_tokens': in_tok,
            'output_tokens': 240,
            'token_count_source': 'usage',
            'e2e_output_tok_s': 240.0 / 0.6,
            'request': body,
        })
        ruler_results_obj[task_name] = {
            'selected_sample_match': task_score,
            'actual_input_tokens': in_tok,
            'truncated': 0,
        }
        ruler_scores_flat[f'{task_name} selected_sample_match'] = task_score
        ruler_scores_flat[f'{task_name} actual_input_tokens'] = in_tok
        ruler_scores_flat[f'{task_name} truncated'] = 0
    ruler_end = ruler_start + len(tasks_cfg) * 2.0 + 2.0

    # Determinism window (supports prompts >= 1, repeats >= 2, no reasoning_effort)
    det_start = ruler_end + 10.0
    det_idx = 0
    for p_idx in range(det_prompts):
        for r_idx in range(det_repeats):
            t_send = det_start + det_idx * 2.0
            body = {'prompt': f'Determinism prompt {p_idx}', 'temperature': 0, 'max_tokens': det_max_tokens}
            if include_cache_prompt:
                body['cache_prompt'] = False
            if det_seed is not None:
                body['seed'] = det_seed
            if det_reasoning_effort is not None:
                body['reasoning_effort'] = det_reasoning_effort
            req_rows.append({
                'request_id': f'det-{det_idx}',
                'ok': True,
                'http_status': 200,
                'error': None,
                'finish_reason': 'stop',
                't_send_unix': t_send,
                't_done_unix': t_send + 0.4,
                't_send_monotonic': m0 + 130.0 + det_idx * 2.0,
                'elapsed_s': 0.4,
                'input_tokens': 48,
                'output_tokens': 32,
                'token_count_source': 'usage',
                'e2e_output_tok_s': 32.0 / 0.4,
                'text': f'Stable answer {p_idx}' if det_score >= 1.0 else f'Answer {p_idx}-{r_idx}',
                'request': body,
            })
            det_idx += 1
    det_end = det_start + det_idx * 2.0 + 2.0

    (run_dir / 'requests.jsonl').write_text('\n'.join(json.dumps(r) for r in req_rows) + '\n', encoding='utf-8')

    gsm_dir = run_dir / 'bench' / 'gsm8k_sample'
    gsm_dir.mkdir(parents=True, exist_ok=True)
    write_json(gsm_dir / 'results_2026-12-04.json', {
        'results': {'gsm8k': {'exact_match,strict-match': gsm_score}},
        'n-samples': {'gsm8k': {'effective': gsm_count}},
    })
    ruler_dir = run_dir / 'bench' / 'ruler_sample'
    ruler_dir.mkdir(parents=True, exist_ok=True)
    write_json(ruler_dir / 'results_compact_ruler.json', {'results': ruler_results_obj})
    det_dir = run_dir / 'bench' / 'infer_check_sample'
    det_dir.mkdir(parents=True, exist_ok=True)
    write_json(det_dir / 'determinism_results.json', {
        'results': [{'prompt': f'Determinism prompt {i}', 'determinism_score': det_score} for i in range(det_prompts)],
    })

    benchmarks = [
        {'benchmark': perf_name, 'outcome': 'ok', 't_start': perf_start, 't_end': perf_end},
        {
            'benchmark': 'gsm8k_sample', 'outcome': 'ok', 't_start': gsm_start, 't_end': gsm_end,
            'scores': {'gsm8k exact_match,strict-match': gsm_score, 'gsm8k sample_len': gsm_count},
        },
        {
            'benchmark': 'ruler_sample', 'outcome': 'ok', 't_start': ruler_start, 't_end': ruler_end,
            'scores': ruler_scores_flat,
        },
        {
            'benchmark': 'infer_check_sample', 'outcome': 'ok', 't_start': det_start, 't_end': det_end,
            'scores': {
                'determinism_score_mean': det_score,
                'prompts': det_prompts,
                'fully_identical_prompts': det_prompts if det_score >= 1.0 else 0,
            },
        },
    ]
    write_json(run_dir / 'manifest.json', {
        'run_id': run_id, 'set': 'compact',
        'engine': {'name': 'openai-compat', 'executable_sha256': executable_sha256},
        'checkpoint': {'sha256': {model_file_name: model_sha256}},
    })
    (run_dir / 'config.toml').write_text('[server]\nengine_name = "openai-compat"\n', encoding='utf-8')
    write_json(run_dir / 'report.json', {
        'run_id': run_id, 'status': 'completed', 'comparable': True, 'profile': None, 'benchmarks': benchmarks,
    })

    ev = f'runs/{run_id}/telemetry.jsonl'
    tel_rows: list[dict[str, Any]] = []
    if gpu_ws is not None:
        tel_rows.append({'id': 'M.gpu_working_set', 'status': 'ok', 'value': gpu_ws, 'source': 'nvidia-smi', 'evidence': ev})
    else:
        tel_rows.append({'id': 'M.gpu_working_set', 'status': 'unavailable', 'value': None, 'note': 'engine log format unsupported', 'evidence': ev})
    if mem_min is not None:
        tel_rows.append({'id': 'M.mem_available_min', 'status': 'ok', 'value': mem_min, 'source': '/proc/meminfo', 'evidence': ev})
    if dense_model:
        for tid in ('M.expert_cache_hit', 'L4.expert_selection'):
            tel_rows.append({'id': tid, 'status': 'not_applicable', 'value': None, 'note': 'dense model has no routed MoE experts', 'evidence': ev})
    (run_dir / 'telemetry.jsonl').write_text('\n'.join(json.dumps(r) for r in tel_rows) + '\n', encoding='utf-8')
    write_json(bundle_dir / 'coverage.json', {r['id']: r for r in tel_rows})
    write_json(bundle_dir / 'handoff.json', {
        'schema_version': 1,
        'runs': [{'run_id': run_id, 'set': 'compact', 'status': 'completed', 'comparable': True, 'profiler_attached': False, 'benchmarks': benchmarks}],
    })
    checksums = {
        p.relative_to(bundle_dir).as_posix(): file_digest(p)
        for p in sorted(bundle_dir.rglob('*'))
        if p.is_file() and p.name != 'checksums.json'
    }
    write_json(bundle_dir / 'checksums.json', checksums)
    return bundle_dir


def _make_general_package(
    tmp_path: Path,
    *,
    contract_id: str,
    model_file_name: str = 'mimo-mxfp4.gguf',
    model_sha256: str | None = '1' * 64,
    executable_sha256: str = 'f' * 64,
    perf_name: str = 'pp1024_tg64',
    perf_in: int = 1024,
    perf_out: int = 64,
    perf_repeats: int = 2,
    gsm_count: int = 2,
    gsm_max_tokens: int = 2048,
    ruler_tasks: list[str] | None = None,
    ruler_max_tokens: int = 512,
    det_prompts: int = 1,
    det_repeats: int = 2,
    det_max_tokens: int = 1024,
    det_seed: int | None = 42,
    limits: dict[str, Any] | None = None,
    ifbench_ext: dict[str, Any] | None = None,
    speed_metrics: list[str] | None = None,
) -> tuple[dict[str, Any], Path]:
    speeds = speed_metrics or ['engine_prefill_tok_s', 'engine_decode_tok_s', 'e2e_output_tok_s', 'client_ttft_ms']
    doc: dict[str, Any] = {
        'schema': 'factory.contract/2',
        'contract_id': contract_id,
        'version': 1,
        'title': f'{contract_id} evaluation contract',
        'purpose': 'Verify non-Muse model contract execution through ifbench lab_adapter.',
        'scope': {'covers': ['Text workloads'], 'excludes': ['Multimodal inputs']},
        'target': {'profile': 'rtx4080ti-x2'},
        'subject': {
            'engine': {'name': 'custom-engine', 'revision': 'rev-1'},
            'model': {'name': contract_id, 'files': [{'name': model_file_name, 'size': 1024, 'sha256': model_sha256}]},
        },
        'workload': {
            'tool': 'custom-server',
            'argv': ['-m', '{model}'],
            'requests': [
                {'id': perf_name, 'params': {'prompt_tokens': perf_in, 'max_tokens': perf_out, 'repeats': perf_repeats, 'temperature': 0}},
                {'id': 'gsm8k_sample', 'params': {'questions': gsm_count, 'max_tokens': gsm_max_tokens, 'temperature': 0}},
                {'id': 'ruler_sample', 'params': {'tasks': ruler_tasks or ['niah_single_2', 'mimo_long_qa'], 'max_tokens': ruler_max_tokens, 'temperature': 0}},
                {'id': 'infer_check_sample', 'params': {'prompts': det_prompts, 'repeats': det_repeats, 'max_tokens': det_max_tokens, **({'seed': det_seed} if det_seed is not None else {})}},
            ],
        },
        'arms': [{'id': 'baseline', 'role': 'baseline', 'summary': 'Baseline engine'}],
        'measurement': {
            'primary': speeds[0],
            'metrics': {
                **{m: {'unit': 'ms' if m == 'client_ttft_ms' else 'tokens/s', 'better': 'lower' if m == 'client_ttft_ms' else 'higher', 'how': 'measured'} for m in speeds},
                'gsm8k_exact_match': {'unit': 'ratio', 'better': 'higher', 'how': 'strict exact match'},
                'ruler_match': {'unit': 'ratio', 'better': 'higher', 'how': 'mean ruler match'},
                'determinism_score': {'unit': 'ratio', 'better': 'higher', 'how': 'determinism score'},
                'mem_available_min_gib': {'unit': 'GiB', 'better': 'higher', 'how': 'min MemAvailable'},
            },
            'protocol': {'repeats': perf_repeats, 'order': 'sequential'},
        },
        'correctness': {
            'equivalence': 'approximate',
            'checks': [
                {'id': cid, 'does': cid, 'applies_to': ['baseline']}
                for cid in ('gsm8k_gate', 'ruler_gate', 'determinism_gate', 'memory_budget_gate')
            ],
        },
        'limits': limits if limits is not None else {'wall_clock_s': 3600},
        'execution': {'by': 'lab_agent', 'lab_profile': 'rtx4080ti-x2'},
    }
    if ifbench_ext is not None:
        doc['extensions'] = {'factory.ifbench': ifbench_ext}

    package = {
        'schema': 'factory.lab-package/1',
        'package_id': 'labpkg-' + '9' * 32,
        'lab_task': {
            'schema': 'factory.lab-task/1',
            'lab_task_id': f'{contract_id}-task',
            'purpose': doc['purpose'],
            'contract': {'id': contract_id, 'sha256': '2' * 64},
            'subjects': {'baseline_engine': {'kind': 'native_build', 'identity': {'executable_sha256': executable_sha256}}},
            'arms': {'baseline': {'subject': 'baseline_engine'}},
            'tests': [
                {'id': 'perf', 'arms': ['baseline'], 'requests': [perf_name], 'measure': speeds},
                {'id': 'gsm8k', 'arms': ['baseline'], 'requests': ['gsm8k_sample'], 'measure': ['gsm8k_exact_match'], 'check': 'gsm8k_gate'},
                {'id': 'ruler', 'arms': ['baseline'], 'requests': ['ruler_sample'], 'measure': ['ruler_match'], 'check': 'ruler_gate'},
                {'id': 'det', 'arms': ['baseline'], 'requests': ['infer_check_sample'], 'measure': ['determinism_score'], 'check': 'determinism_gate'},
                {'id': 'mem', 'arms': ['baseline'], 'measure': ['mem_available_min_gib'], 'check': 'memory_budget_gate'},
            ],
            'deliverables': {'raw_samples': True, 'files': []},
        },
        'contract': {'id': contract_id, 'sha256': '2' * 64, 'format': 2, 'document': doc},
        'subjects': {'baseline_engine': {'kind': 'native_build', 'identity': {'executable_sha256': executable_sha256}}},
        'origin': {'task_id': f'{contract_id}-origin'},
    }
    pkg_path = tmp_path / f'{contract_id}-package.json'
    write_json(pkg_path, package)
    return package, pkg_path


def test_mimo_contract_custom_thresholds_tokenizer_memory_and_reasoning_budget(tmp_path):
    """MiMo contract with custom perf request, tokenizer length, memory caps, and non-1.0 gates."""
    bundle = _make_general_bundle(
        tmp_path / 'mimo-bundle',
        perf_name='pp1024_tg64', perf_in=1024, perf_out=64, perf_repeats=2,
        gsm_count=2, gsm_max_tokens=2048, gsm_score=0.6667,
        ruler_tasks=[('niah_single_2', 1420, 1.0), ('mimo_long_qa', 2890, 0.0)],
        ruler_max_tokens=512,
        det_prompts=1, det_repeats=2, det_max_tokens=1024, det_seed=42, det_reasoning_effort=None, det_score=1.0,
        gpu_ws=18.5, mem_min=22.0,
    )
    _, pkg_path = _make_general_package(
        tmp_path,
        contract_id='mimo-v2.6-flash-mxfp4-v1',
        ifbench_ext={
            'gates': {
                'gsm8k_gate': {'min': 0.65},
                'ruler_gate': {'min': 0.50, 'mode': 'mean'},
                'determinism_gate': {'min': 0.90},
            },
            'memory_budget': {'max_gpu_working_set_gib': 24.0, 'min_mem_available_gib': 16.0},
        },
    )
    report = run_command_adapter(pkg_path, tmp_path / 'out-pass', bundle_dir=bundle)
    assert report['outcome'] == 'completed', report
    assert report['not_run'] == []
    assert report['setup']['profile'] == 'rtx4080ti-x2'
    checks = {row['check']: row for row in report['checks']}
    assert checks['gsm8k_gate']['verdict'] == 'pass'
    assert checks['ruler_gate']['verdict'] == 'pass'
    assert checks['determinism_gate']['verdict'] == 'pass'
    assert checks['memory_budget_gate']['verdict'] == 'pass'
    perf_rows = [row for row in report['results'] if row['test_id'] == 'perf']
    assert all(row['request'] == 'pp1024_tg64' for row in perf_rows)
    assert all('Native llama.cpp' not in line for line in report['limits'])

    # Tighter GPU budget (16.0 GiB < observed 18.5 GiB) must fail memory_budget_gate (not Spark 64 GiB).
    _, pkg_tight = _make_general_package(
        tmp_path,
        contract_id='mimo-tight-mem-v1',
        ifbench_ext={'memory_budget': {'max_gpu_working_set_gib': 16.0, 'min_mem_available_gib': 16.0}},
    )
    tight_report = run_command_adapter(pkg_tight, tmp_path / 'out-tight', bundle_dir=bundle)
    tight_checks = {row['check']: row for row in tight_report['checks']}
    assert tight_checks['memory_budget_gate']['verdict'] == 'fail'


def test_non_muse_contract_without_extensions_does_not_hardcode_muse_thresholds(tmp_path):
    """Any standard factory.contract/2 works without extensions.factory.ifbench or Muse 1.0/64GiB defaults."""
    bundle = _make_general_bundle(
        tmp_path / 'plain-bundle',
        gsm_score=0.5,
        ruler_tasks=[('niah_single_2', 1200, 1.0), ('mimo_long_qa', 3400, 0.0)],
        det_score=0.8,
        gpu_ws=75.0,  # exceeds Spark 64 GiB but within 96 GiB contract.limits.memory_bytes
        mem_min=6.0,  # below Spark 8 GiB but above 4 GiB contract.limits.watchdog_available_bytes
    )
    _, pkg_path = _make_general_package(
        tmp_path,
        contract_id='generic-contract-v2-no-ext',
        model_sha256=None,  # contract/2 explicitly allows null shard sha256
        limits={'memory_bytes': 96 * (1024 ** 3), 'watchdog_available_bytes': 4 * (1024 ** 3), 'wall_clock_s': 3600},
        ifbench_ext=None,
    )
    report = run_command_adapter(pkg_path, tmp_path / 'out', bundle_dir=bundle)
    assert report['outcome'] == 'completed', report
    checks = {row['check']: row for row in report['checks']}
    assert checks['gsm8k_gate']['verdict'] == 'pass'
    assert 'unfrozen' in checks['gsm8k_gate']['detail']
    assert checks['ruler_gate']['verdict'] == 'pass'
    assert checks['determinism_gate']['verdict'] == 'pass'
    assert checks['memory_budget_gate']['verdict'] == 'pass'

    # A completely broken 0.0 score must still fail the unfrozen baseline gate.
    broken_bundle = _make_general_bundle(tmp_path / 'broken-bundle', gsm_score=0.0)
    broken_report = run_command_adapter(pkg_path, tmp_path / 'out-broken', bundle_dir=broken_bundle)
    broken_checks = {row['check']: row for row in broken_report['checks']}
    assert broken_checks['gsm8k_gate']['verdict'] == 'fail'


def test_dense_non_reasoning_model_preserves_moe_not_applicable_and_multi_prompt_determinism(tmp_path):
    """Dense / non-reasoning models omit reasoning_effort, use multi-prompt determinism, and mark MoE N/A."""
    bundle = _make_general_bundle(
        tmp_path / 'dense-bundle',
        det_prompts=2, det_repeats=2, det_max_tokens=256, det_seed=None, det_reasoning_effort=None, det_score=1.0,
        dense_model=True,
    )
    package, pkg_path = _make_general_package(
        tmp_path,
        contract_id='dense-7b-v1',
        det_prompts=2, det_repeats=2, det_max_tokens=256, det_seed=None,
    )
    report = run_command_adapter(pkg_path, tmp_path / 'out', bundle_dir=bundle)
    assert report['outcome'] == 'completed', report
    checks = {row['check']: row for row in report['checks']}
    assert checks['determinism_gate']['verdict'] == 'pass'

    extracted = _extract_bundle_metrics(bundle, contract_doc=package['contract']['document'], contract_id='dense-7b-v1')
    package['lab_task']['extensions'] = {
        'factory.lab-control': {
            'purpose': 'fast_screening',
            'context': {'run_id': 'dense-run', 'version_id': 'v1', 'target_id': 't1', 'proposal_id': 'p1'},
            'expected_telemetry': {
                'M.expert_cache_hit': {'status': 'not_applicable'},
                'L4.expert_selection': {'status': 'not_applicable'},
                'M.mem_available_min': {'status': 'ok'},
            },
        },
    }
    evidence = _build_control_evidence(package, report, {'baseline': extracted})
    assert evidence['telemetry']['M.expert_cache_hit']['status'] == 'not_applicable'
    assert evidence['telemetry']['M.expert_cache_hit']['value'] is None
    assert evidence['telemetry']['L4.expert_selection']['status'] == 'not_applicable'
    assert evidence['telemetry']['L4.expert_selection']['value'] is None
    assert evidence['telemetry']['M.mem_available_min']['status'] == 'ok'


def test_openai_compat_engine_without_timings_or_gpu_working_set_degrades_gracefully(tmp_path):
    """Standard OpenAI-compat engines without llama.cpp timings or GPU log still emit client metrics."""
    bundle = _make_general_bundle(
        tmp_path / 'vllm-bundle',
        include_timings=False,
        include_cache_prompt=False,
        gpu_ws=None,
        mem_min=24.0,
    )
    _, pkg_path = _make_general_package(
        tmp_path,
        contract_id='vllm-openai-compat-v1',
        speed_metrics=['e2e_output_tok_s', 'client_ttft_ms'],
        ifbench_ext={'memory_budget': {'max_gpu_working_set_gib': None, 'min_mem_available_gib': 8.0}},
    )
    report = run_command_adapter(pkg_path, tmp_path / 'out-vllm', bundle_dir=bundle)
    assert report['outcome'] == 'completed', report
    metrics = {row['metric']: row for row in report['results']}
    assert 'e2e_output_tok_s' in metrics
    assert 'client_ttft_ms' in metrics
    assert 'engine_decode_tok_s' not in metrics
    assert 'engine_prefill_tok_s' not in metrics
    assert 'gpu_working_set_gib' not in metrics
    checks = {row['check']: row for row in report['checks']}
    assert checks['memory_budget_gate']['verdict'] == 'pass'
    assert 'gpu_working_set=unavailable' in checks['memory_budget_gate']['detail']

    # When contract explicitly caps max_gpu_working_set_gib, missing M.gpu_working_set must NOT falsely pass.
    _, pkg_strict_gpu = _make_general_package(
        tmp_path,
        contract_id='vllm-strict-gpu-v1',
        speed_metrics=['e2e_output_tok_s', 'client_ttft_ms'],
        ifbench_ext={'memory_budget': {'max_gpu_working_set_gib': 32.0, 'min_mem_available_gib': 8.0}},
    )
    strict_report = run_command_adapter(pkg_strict_gpu, tmp_path / 'out-strict', bundle_dir=bundle)
    assert 'memory_budget_gate' not in {row['check'] for row in strict_report['checks']}
    assert any(row['test_id'] == 'mem' for row in strict_report['not_run'])


def test_non_muse_live_set_policy_allows_other_sets_and_enforces_allowed_sets(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from benchmarks.ifbench import engine as ifbench_engine, run as ifbench_run

    bundle = _make_general_bundle(tmp_path / 'template-run-src')
    run_src = next((bundle / 'runs').iterdir())
    invoked: list[tuple[str, str]] = []

    @contextmanager
    def fake_budget(_seconds):
        yield

    def fake_run(config_path, set_name, out_root):
        import shutil
        invoked.append((config_path, set_name))
        shutil.copytree(run_src, Path(out_root) / run_src.name)

    monkeypatch.setattr(ifbench_engine, 'execution_budget', fake_budget)
    monkeypatch.setattr(ifbench_run, 'run', fake_run)

    cfg = tmp_path / 'mimo.toml'
    cfg.write_text('# mocked live config\n', encoding='utf-8')
    _, pkg_any = _make_general_package(tmp_path, contract_id='mimo-live-any-set-v1')
    report = run_command_adapter(pkg_any, tmp_path / 'out-live', config_path=cfg, set_name='smoke')
    assert report['outcome'] == 'completed'
    assert invoked == [(str(cfg), 'smoke')]

    _, pkg_restricted = _make_general_package(
        tmp_path, contract_id='mimo-live-restricted-v1',
        ifbench_ext={'allowed_sets': ['smoke', 'compact']},
    )
    with pytest.raises(ValueError, match='not allowed by contract'):
        run_command_adapter(pkg_restricted, tmp_path / 'out-bad-set', config_path=cfg, set_name='baseline')


def test_compact_workloads_openai_compat_fallback_and_parameterized_ruler(tmp_path):
    """Verify compact_workloads.py supports non-llama.cpp OpenAI engines and non-Muse RULER bounds."""
    from http.server import BaseHTTPRequestHandler, HTTPServer

    seen: list[tuple[str, dict[str, Any]]] = []

    class OpenAICompatHandler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            length = int(self.headers.get('Content-Length', '0'))
            body = json.loads(self.rfile.read(length).decode('utf-8')) if length else {}
            seen.append((self.path, body))
            if self.path == '/tokenize':
                self.send_response(404)
                self.end_headers()
                return
            if body.get('stream'):
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream')
                self.end_headers()
                chunk = {
                    'choices': [{'text': 'hello', 'finish_reason': 'length'}],
                    'usage': {'prompt_tokens': 248, 'completion_tokens': body['max_tokens']},
                }
                self.wfile.write(f'data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n'.encode('utf-8'))
                return
            idx = sum(1 for p, b in seen if p == '/v1/completions' and not b.get('stream'))
            reply = {
                'choices': [{
                    'text': 'alpha answer' if idx == 1 else 'beta answer',
                    'finish_reason': 'stop' if idx == 1 else 'length',
                }],
                'usage': {'prompt_tokens': 950 if idx == 1 else 4100, 'completion_tokens': 40},
            }
            payload = json.dumps(reply).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    server = HTTPServer(('127.0.0.1', 0), OpenAICompatHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f'http://127.0.0.1:{server.server_port}'
        perf_proc = subprocess.run(
            [
                sys.executable, '-S', str(REPO / 'benchmarks/ifbench/compact_workloads.py'), 'performance',
                '--base-url', url, '--model', 'mimo-v2.6-flash',
                '--filler', str(REPO / 'benchmarks/ifbench/data/filler.txt'),
                '--prompt-tokens', '256', '--max-tokens', '16', '--repeats', '2',
                '--prompt-mode', 'auto', '--allow-missing-timings', '--no-llama-extras', '--timeout', '5',
            ],
            cwd=tmp_path, capture_output=True, text=True, timeout=15,
        )
        assert perf_proc.returncode == 0, perf_proc.stderr
        perf_doc = json.loads((tmp_path / 'performance.json').read_text(encoding='utf-8'))
        assert perf_doc['prompt_mode'] == 'text_fallback'
        assert len(perf_doc['requests']) == 2
        perf_bodies = [b for p, b in seen if p == '/v1/completions' and b.get('stream')]
        assert all(isinstance(b['prompt'], str) and 'cache_prompt' not in b and 'ignore_eos' not in b for b in perf_bodies)

        inputs = tmp_path / 'mimo-ruler.jsonl'
        inputs.write_text(
            '\n'.join(json.dumps(row) for row in [
                {'task': 'mimo_niah', 'prompt': 'needle alpha', 'references': ['alpha']},
                {'task': 'mimo_qa', 'prompt': 'question beta', 'references': ['beta']},
            ]) + '\n',
            encoding='utf-8',
        )
        ruler_proc = subprocess.run(
            [
                sys.executable, '-S', str(REPO / 'benchmarks/ifbench/compact_workloads.py'), 'ruler',
                '--base-url', url, '--model', 'mimo-v2.6-flash',
                '--inputs', str(inputs), '--max-tokens', '512',
                '--min-input-tokens', '0', '--max-input-tokens', '0',
                '--tasks', 'any', '--allow-truncation', '--no-stop', '--no-llama-extras', '--timeout', '5',
            ],
            cwd=tmp_path, capture_output=True, text=True, timeout=15,
        )
        assert ruler_proc.returncode == 0, ruler_proc.stderr
        ruler_doc = json.loads((tmp_path / 'results_compact_ruler.json').read_text(encoding='utf-8'))
        assert ruler_doc['results']['mimo_niah'] == {'selected_sample_match': 1.0, 'actual_input_tokens': 950, 'truncated': 0}
        assert ruler_doc['results']['mimo_qa'] == {'selected_sample_match': 1.0, 'actual_input_tokens': 4100, 'truncated': 1}
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_infer_check_launcher_modes_and_neutral_bundle_scope(monkeypatch):
    import asyncio
    from types import ModuleType
    from benchmarks.ifbench import bundle as ifbench_bundle, infer_check_launcher

    def run_mode(argv, *, env=None):
        observed: dict[str, Any] = {'payloads': []}

        class Backend:
            def __init__(self, *args, **kwargs):
                self._client = type('Client', (), {'timeout': None})()

            async def _post_chat(self, payload):
                observed['payloads'].append(payload)
                return {'ok': True}

        def cli_main():
            observed['argv'] = list(sys.argv)
            backend = Backend()
            asyncio.run(backend._post_chat({'reasoning_effort': 'minimal'}))
            asyncio.run(backend._post_chat({'messages': [{'role': 'user', 'content': 'hi'}]}))
            return 0

        modules = {name: ModuleType(name) for name in (
            'httpx', 'infer_check', 'infer_check.backends', 'infer_check.backends.openai_compat', 'infer_check.cli',
        )}
        modules['httpx'].Timeout = lambda s: s
        modules['infer_check'].__path__ = []
        modules['infer_check.backends'].__path__ = []
        modules['infer_check.backends.openai_compat'].OpenAICompatBackend = Backend
        modules['infer_check.cli'].main = cli_main
        for name, mod in modules.items():
            monkeypatch.setitem(sys.modules, name, mod)
        for key in ('IFBENCH_INFER_CHECK_REASONING_EFFORT', 'IFBENCH_INFER_CHECK_SEED'):
            monkeypatch.delenv(key, raising=False)
        for key, val in (env or {}).items():
            monkeypatch.setenv(key, val)
        assert infer_check_launcher.main(argv, timeout_s=60) == 0
        return observed

    # Default: passthrough (no Muse rewrite)
    obs_default = run_mode(['determinism'])
    assert obs_default['payloads'][0]['reasoning_effort'] == 'minimal'
    assert obs_default['payloads'][0]['seed'] == 1234

    # Strip mode + no seed injection (non-reasoning / strict OpenAI engine)
    obs_strip = run_mode(['--reasoning-effort-mode', 'strip', 'determinism'], env={'IFBENCH_INFER_CHECK_SEED': 'none'})
    assert 'reasoning_effort' not in obs_strip['payloads'][0]
    assert 'seed' not in obs_strip['payloads'][0]
    assert obs_strip['argv'][1:] == ['determinism']

    # Explicit set:<val>
    obs_set = run_mode(['determinism'], env={'IFBENCH_INFER_CHECK_REASONING_EFFORT': 'set:medium'})
    assert obs_set['payloads'][0]['reasoning_effort'] == 'medium'
    assert obs_set['payloads'][1]['reasoning_effort'] == 'medium'

    # Invalid mode fails before running
    with pytest.raises(ValueError, match='Unsupported reasoning_effort mode'):
        infer_check_launcher.main(['--reasoning-effort-mode', 'bogus'], timeout_s=60)

    # Default bundle.pack scope is neutral (no Muse rehearsal string)
    import inspect
    default_scope = inspect.signature(ifbench_bundle.pack).parameters['scope'].default
    assert 'Muse' not in default_scope and 'rehearsal' not in default_scope

