"""Subprocess & catalog verification tests for the 4 uSmith-inspired GB10 CCs:
- backend.build_cuda_graph_pipeline
- backend.build_between_kernel_fuser
- engine.build_speculative_verify
- eval.profile_critical_path
"""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from jiuwenswarm.factory import cc_roster, scheduler

CCS_ROOT = Path(__file__).resolve().parents[2] / 'jiuwenswarm' / 'factory' / 'ccs'


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ['git', '-C', str(repo), '-c', 'user.name=Test', '-c', 'user.email=test@local', *args],
        check=True, capture_output=True, text=True,
    ).stdout.strip()


def _invoke(folder: str, capability: str, inputs: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(CCS_ROOT / folder / 'run.py')],
        input=json.dumps(dict(capability=capability, inputs=inputs)),
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def test_all_four_usmith_ccs_registered_in_catalog_and_mimo_spark_roster():
    known = scheduler.catalog()
    expected = (
        'backend.build_cuda_graph_pipeline',
        'backend.build_between_kernel_fuser',
        'engine.build_speculative_verify',
        'eval.profile_critical_path',
    )
    for cc_id in expected:
        assert cc_id in known, f'{cc_id} missing from scheduler.catalog()'
        assert cc_roster.is_default_allowed(cc_id, profile='mimo_spark'), f'{cc_id} pruned by mimo_spark roster'


def test_cuda_graph_pipeline_cc_verify_and_device_sync_guard(tmp_path):
    repo = tmp_path / 'llama'
    (repo / 'ggml/src/ggml-cuda').mkdir(parents=True)
    _git(repo, 'init', '-q')
    target = repo / 'ggml/src/ggml-cuda/ggml-cuda.cu'
    target.write_text('void ggml_backend_cuda_graph_compute() {}\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    base = _git(repo, 'rev-parse', 'HEAD')

    # Clean gated patch passes
    target.write_text(
        'void ggml_backend_cuda_graph_compute() {\n'
        '    if (getenv("LLAMA_CUDA_GRAPH_PIPELINE")) {\n'
        '        GGML_LOG_INFO("cuda_graph_pipeline: active\\n");\n'
        '    }\n'
        '}\n',
        encoding='utf-8',
    )
    ok = _invoke('cuda_graph_pipeline', 'verify', dict(checkout=str(repo), base_commit=base))
    assert ok['state'] == 'succeeded' and ok['outputs']['done'] is True, ok

    # Blocking cudaDeviceSynchronize() is rejected
    target.write_text(
        'void ggml_backend_cuda_graph_compute() {\n'
        '    if (getenv("LLAMA_CUDA_GRAPH_PIPELINE")) {\n'
        '        GGML_LOG_INFO("cuda_graph_pipeline: active\\n");\n'
        '        cudaDeviceSynchronize();\n'
        '    }\n'
        '}\n',
        encoding='utf-8',
    )
    bad = _invoke('cuda_graph_pipeline', 'verify', dict(checkout=str(repo), base_commit=base))
    assert bad['state'] == 'failed' and bad['outputs']['done'] is False
    assert any(c['name'] == 'no_blocking_device_sync' and c['status'] == 'fail' for c in bad['outputs']['checks'])


def test_between_kernel_fuser_cc_anti_megakernel_guard(tmp_path):
    repo = tmp_path / 'llama'
    (repo / 'ggml/src/ggml-cuda').mkdir(parents=True)
    _git(repo, 'init', '-q')
    norm = repo / 'ggml/src/ggml-cuda/norm.cu'
    fattn = repo / 'ggml/src/ggml-cuda/fattn.cu'
    mmvq = repo / 'ggml/src/ggml-cuda/mmvq.cu'
    for f in (norm, fattn, mmvq):
        f.write_text('// base\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    base = _git(repo, 'rev-parse', 'HEAD')

    # Selective norm fusion passes
    norm.write_text(
        '// fused rms+rope\n'
        'void fuse() { if (getenv("LLAMA_KERNEL_FUSE")) { GGML_LOG_INFO("between_kernel_fuser: active\\n"); } }\n',
        encoding='utf-8',
    )
    ok = _invoke('between_kernel_fuser', 'verify', dict(checkout=str(repo), base_commit=base))
    assert ok['state'] == 'succeeded' and ok['outputs']['done'] is True, ok

    # Touching both fattn.cu and mmvq.cu triggers anti-megakernel guard
    fattn.write_text('// attn megakernel\n', encoding='utf-8')
    mmvq.write_text('// moe megakernel\n', encoding='utf-8')
    bad = _invoke('between_kernel_fuser', 'verify', dict(checkout=str(repo), base_commit=base))
    assert bad['state'] == 'failed'
    assert any(c['name'] == 'anti_megakernel_guard' and c['status'] == 'fail' for c in bad['outputs']['checks'])


def test_speculative_verify_and_profile_critical_path_ccs(tmp_path):
    repo = tmp_path / 'llama'
    (repo / 'common').mkdir(parents=True)
    _git(repo, 'init', '-q')
    spec = repo / 'common/speculative.cpp'
    spec.write_text('void common_speculative() {}\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    base = _git(repo, 'rev-parse', 'HEAD')

    spec.write_text(
        'void common_speculative() {\n'
        '    if (getenv("LLAMA_SPEC_VERIFY")) { LLAMA_LOG_INFO("speculative_verify: active\\n"); }\n'
        '}\n',
        encoding='utf-8',
    )
    ok = _invoke('speculative_verify', 'verify', dict(checkout=str(repo), base_commit=base))
    assert ok['state'] == 'succeeded' and ok['outputs']['done'] is True, ok

    # eval.profile_critical_path analyze_profile + check_parity_gate
    prof_res = _invoke('profile_critical_path', 'analyze_profile', dict(profile=dict(
        step_ms=25.0,
        cuda_graph_captured=True,
        achieved_bw_gbs=120.0,
        top_ops=[dict(op='MUL_MAT_ID', dtype='IQ2_XS', backend='CUDA', ms=16.0, pct_step=64.0)],
    )))
    assert prof_res['state'] == 'succeeded'
    assert prof_res['outputs']['dominant_class'] == 'between_kernel'

    gate_fail = _invoke('profile_critical_path', 'check_parity_gate', dict(
        report=dict(metrics=dict(ttft_s=1.2), engine_markers=[], parity_probe=dict(passed=False)),
        baseline_ttft_s=0.662,
        max_ttft_regression_pct=10.0,
    ))
    assert gate_fail['state'] == 'failed' and len(gate_fail['outputs']['reasons']) == 3

    gate_ok = _invoke('profile_critical_path', 'check_parity_gate', dict(
        report=dict(metrics=dict(ttft_s=0.05), engine_markers=['speculative_verify: active'], parity_probe=dict(passed=True)),
        baseline_ttft_s=0.662,
        max_ttft_regression_pct=10.0,
    ))
    assert gate_ok['state'] == 'succeeded' and gate_ok['outputs']['passed'] is True
