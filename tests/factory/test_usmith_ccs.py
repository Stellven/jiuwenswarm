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

from jiuwenswarm.ccv2.ccv2 import Host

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


def test_usmith_and_new_specialists_registered_in_catalog_and_mimo_spark_roster():
    known = scheduler.catalog()
    expected = (
        'backend.build_cuda_graph_pipeline',
        'backend.build_between_kernel_fuser',
        'engine.build_speculative_verify',
        'eval.profile_critical_path',
        'engine.rust_custom_engine_workbench',
        'backend.cross_gpu_lamport_p2p',
    )
    for cc_id in expected:
        assert cc_id in known, f'{cc_id} missing from scheduler.catalog()'
        assert cc_roster.is_default_allowed(cc_id, profile='mimo_spark'), f'{cc_id} pruned by mimo_spark roster'
    active = scheduler.catalog(profile='mimo_spark')
    assert all(cc_id in active for cc_id in expected)


def test_cuda_graph_pipeline_cc_verify_and_replay_guards(tmp_path, monkeypatch):
    repo = tmp_path / 'llama'
    target = repo / 'ggml/src/ggml-cuda/ggml-cuda.cu'
    target.parent.mkdir(parents=True)
    _git(repo, 'init', '-q')
    target.write_text('void ggml_backend_cuda_graph_compute() {}\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    inputs = dict(checkout=str(repo), base_commit=_git(repo, 'rev-parse', 'HEAD'))

    candidate = (
        'void ggml_backend_cuda_graph_compute() {\n'
        '    static const char *gate = getenv("LLAMA_CUDA_GRAPH_PIPELINE");\n'
        '    if (gate && strcmp(gate, "1") == 0) {\n'
        '        // cudaStreamSynchronize(stream);\n'
        '        GGML_LOG_INFO("cuda_graph_pipeline: active\\n");\n'
        '    }\n'
        '}\n'
    )
    target.write_text(candidate, encoding='utf-8')

    monkeypatch.setenv('PYTHONPATH', str(CCS_ROOT.parents[2]))
    host = Host(tmp_path / 'host', session_grants=['workspace.read', 'process.exec'])
    capsule = CCS_ROOT / 'cuda_graph_pipeline'
    for capability in ('locate_hooks', 'local_patch_check', 'verify'):
        args = dict(checkout=str(repo)) if capability == 'locate_hooks' else inputs
        receipt = host.run(capsule, capability, args)
        assert receipt['state'] == 'succeeded', receipt
    assert receipt['outputs']['done']
    assert receipt['outputs']['checks'][-1]['status'] == 'skipped'

    for replays, syncs, expected in ((0, 0, False), (3, 1, False), (3, 0, True)):
        evidence = dict(graph_replays=replays, decode_host_syncs=syncs)
        reply = _invoke('cuda_graph_pipeline', 'verify', dict(inputs, replay_evidence=evidence))
        assert reply['outputs']['done'] is expected, reply

    for api, check in (
        ('cudaDeviceSynchronize()', 'no_blocking_device_sync'),
        ('cudaStreamSynchronize(stream)', 'no_new_stream_sync'),
    ):
        target.write_text(candidate.replace('// cudaStreamSynchronize(stream)', api), encoding='utf-8')
        bad = _invoke('cuda_graph_pipeline', 'verify', inputs)['outputs']
        assert not bad['done']
        assert any(c['name'] == check and c['status'] == 'fail' for c in bad['checks'])


def test_between_kernel_fuser_cc_negative_result_guards(tmp_path):
    repo = tmp_path / 'llama'
    cuda = repo / 'ggml/src/ggml-cuda'
    cuda.mkdir(parents=True)
    _git(repo, 'init', '-q')
    norm = cuda / 'norm.cu'
    norm.write_text('// base\n', encoding='utf-8')
    _git(repo, 'add', '.')
    _git(repo, 'commit', '-qm', 'base')
    inputs = dict(checkout=str(repo), base_commit=_git(repo, 'rev-parse', 'HEAD'))
    candidate = (
        'void fuse() {\n'
        '    static const char *gate = getenv("LLAMA_KERNEL_FUSE");\n'
        '    if (gate && strcmp(gate, "1") == 0) {\n'
        '        GGML_LOG_INFO("between_kernel_fuser: active\\n");\n'
        '    }\n'
        '}\n'
    )
    norm.write_text(candidate, encoding='utf-8')
    assert _invoke('between_kernel_fuser', 'verify', inputs)['outputs']['done']

    for filename, check in (
        ('fattn.cu', 'anti_megakernel_guard'),
        ('mmvq.cu', 'anti_persistent_expert_gemm_guard'),
    ):
        added = cuda / filename
        added.write_text('// Untracked source is still part of the candidate.\n', encoding='utf-8')
        bad = _invoke('between_kernel_fuser', 'verify', inputs)['outputs']
        assert not bad['done']
        assert any(c['name'] == check and c['status'] == 'fail' for c in bad['checks'])
        added.unlink()

    norm.write_text(candidate + 'void producer() { cudaTriggerProgrammaticLaunchCompletion(); }\n',
                    encoding='utf-8')
    bad = _invoke('between_kernel_fuser', 'verify', inputs)['outputs']
    assert any(c['name'] == 'pdl_launch_contract' and c['status'] == 'fail' for c in bad['checks'])

    norm.write_text(candidate + 'void match() {\n'
                    '    ggml_cuda_can_fuse(cgraph, i, {GGML_OP_FLASH_ATTN_EXT, GGML_OP_MUL_MAT_ID}, {});\n'
                    '}\n', encoding='utf-8')
    bad = _invoke('between_kernel_fuser', 'verify', inputs)['outputs']
    assert any(c['name'] == 'anti_megakernel_guard' and c['status'] == 'fail' for c in bad['checks'])


def test_speculative_verify_and_profile_critical_path_ccs(tmp_path, monkeypatch):
    monkeypatch.setenv('PYTHONPATH', str(CCS_ROOT.parents[2]))
    host = Host(tmp_path / 'ccstore')
    speculative = host.seal(CCS_ROOT / 'speculative_verify')
    profile = host.seal(CCS_ROOT / 'profile_critical_path')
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
    grants = ['workspace.read', 'process.exec']
    locate = host.call(speculative, 'locate_hooks', dict(checkout=str(repo)), grants=['workspace.read'])
    assert locate['state'] == 'succeeded' and locate['outputs']['matches'], locate
    patch = host.call(speculative, 'local_patch_check', dict(checkout=str(repo), base_commit=base), grants=grants)
    assert patch['state'] == 'succeeded' and patch['outputs']['passed'], patch
    ok = host.call(speculative, 'verify', dict(checkout=str(repo), base_commit=base), grants=grants)
    assert ok['state'] == 'succeeded' and ok['outputs']['done'] is True, ok

    # eval.profile_critical_path analyze_profile + check_parity_gate
    prof_res = host.call(profile, 'analyze_profile', dict(profile=dict(
        step_ms=25.0,
        cuda_graph_captured=True,
        achieved_bw_gbs=120.0,
        top_ops=[dict(op='MUL_MAT_ID', dtype='IQ2_XS', backend='CUDA', ms=16.0, pct_step=64.0)],
    )))
    assert prof_res['state'] == 'succeeded'
    assert prof_res['outputs']['dominant_class'] == 'between_kernel'

    gate_fail = host.call(profile, 'check_parity_gate', dict(
        report=dict(metrics=dict(ttft_s=1.2), engine_markers=[], parity_probe=dict(passed=False)),
        baseline_ttft_s=0.662,
        max_ttft_regression_pct=10.0,
    ))
    assert gate_fail['state'] == 'succeeded' and gate_fail['outputs']['passed'] is False
    assert len(gate_fail['outputs']['reasons']) == 3

    gate_ok = host.call(profile, 'check_parity_gate', dict(
        report=dict(metrics=dict(ttft_s=0.05), engine_markers=['speculative_verify: active'], parity_probe=dict(passed=True)),
        baseline_ttft_s=0.662,
        max_ttft_regression_pct=10.0,
    ))
    assert gate_ok['state'] == 'succeeded' and gate_ok['outputs']['passed'] is True
