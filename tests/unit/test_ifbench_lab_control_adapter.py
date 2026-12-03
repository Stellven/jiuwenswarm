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
            json.dumps({'run_id': prof_id, 'set': 'profile', 'profiler': {'tool': 'Nsight Systems'}}),
            encoding='utf-8',
        )
        (prof_dir / 'config.toml').write_text('[profile]\nnsys = "nsys"\n', encoding='utf-8')
        (prof_dir / 'report.json').write_text(
            json.dumps({'run_id': prof_id, 'status': 'completed', 'comparable': False, 'benchmarks': []}),
            encoding='utf-8',
        )
        (prof_dir / 'telemetry.jsonl').write_text(
            '\n'.join(json.dumps(r) for r in profile_records) + '\n', encoding='utf-8'
        )
        (prof_dir / 'nsys' / 'profile.nsys-rep').write_bytes(b'synthetic-nsys-rep')
        (prof_dir / 'nsys' / 'profile.sqlite').write_bytes(b'synthetic-nsys-sqlite')
        (prof_dir / 'nsys' / 'profile_summary.json').write_text(
            json.dumps({'clock': 'TARGET_INFO_SESSION_START_TIME', 'windows': [{'id': 'prefill'}, {'id': 'decode'}]}),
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
