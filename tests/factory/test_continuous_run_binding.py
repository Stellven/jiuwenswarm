"""Issue #426: managed Bluezone target resolution, GGUF header quant fallback, and clean wave objectives."""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
import struct

import pytest
import yaml

from jiuwenswarm.factory import profile_measurements


ONTOLOGY = Path(__file__).resolve().parents[2] / 'system-ontology'
BLUEZONE = 'bluezone-sm89'
GRANITE = 'spec/granite-4.0-h-tiny-on-bluezone-sm89/target'
LFM = 'spec/lfm2.5-24b-a2b-on-bluezone-sm89/target'


def _write_gguf_header(path: Path, file_type: int) -> None:
    key = b'general.file_type'
    header = struct.pack('<4sIQQQ', b'GGUF', 3, 0, 1, len(key)) + key + struct.pack('<II', 4, file_type)
    path.write_bytes(header + bytes(-len(header) % 32))


def test_gguf_header_quant_overrides_spoofed_filename(tmp_path):
    model = tmp_path / 'granite-Q2_K.gguf'
    _write_gguf_header(model, 15)  # GGUF general.file_type 15 == Q4_K_M
    assert profile_measurements.model_quant(model) == 'q4_k_m'


@pytest.mark.parametrize('model_id, quant, expected_file, expected_id', [
    ('model/granite-4.0-h-tiny', 'Q4_K_M', 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', GRANITE),
    ('model/granite-4.0-h-tiny', 'Q4_K', 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', GRANITE),
    ('model/granite-4.0-h-tiny', 'Q8_1', 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', GRANITE),
    ('model/granite-4.0-h-tiny', 'Q2_K', 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', GRANITE),
    ('model/lfm2.5-24b-a2b', 'Q4_K_M', 'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml', LFM),
    ('model/lfm2.5-24b-a2b', 'Q4_K', 'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml', LFM),
    ('model/lfm2.5-24b-a2b', 'Q8_1', 'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml', LFM),
    (None, 'Q4_K_M', 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', GRANITE),
])
def test_resolve_target_spec_selects_model_specific_bluezone_target(
    model_id, quant, expected_file, expected_id,
):
    pytest.importorskip('fcntl', reason='The managed GUI worker uses POSIX GPU leases')
    from jiuwenswarm.factory import gui_wave_executor as wave

    spec_path = wave.resolve_target_spec(BLUEZONE, ONTOLOGY, model_id=model_id, quant=quant)
    assert spec_path.name == expected_file
    assert yaml.safe_load(spec_path.read_text(encoding='utf-8'))['id'] == expected_id


def _prepare_wave_env(tmp_path, monkeypatch, model_file: Path):
    from jiuwenswarm.factory import agent_runtime, gui_wave_executor as wave

    for name in ('FACTORY_ONTOLOGY_DIR', 'FACTORY_TARGET_SPEC_ROOT', 'FACTORY_CAMPAIGN_PROFILE_GAPS',
                 'FACTORY_CONTINUOUS_RUN_EXECUTOR', 'FACTORY_CONTINUOUS_RUN_MOCK'):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / 'llama-server').touch()
    op = {'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1], 'gpu_us_per_token': 12.0}
    (tmp_path / 'ops.json').write_text(json.dumps({'top_ops': [op]}), encoding='utf-8')
    monkeypatch.setenv('FACTORY_BLUEZONE_MODEL', str(model_file))
    monkeypatch.setenv('FACTORY_BLUEZONE_STOCK_BINARY', str(tmp_path / 'llama-server'))
    monkeypatch.setenv('FACTORY_BLUEZONE_OP_PROFILE', str(tmp_path / 'ops.json'))
    monkeypatch.setenv('FACTORY_BLUEZONE_CUDA_ROOT', str(tmp_path))
    (tmp_path / 'bin').mkdir(exist_ok=True)
    (tmp_path / 'bin/nvcc').touch()
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave.tla_check, 'preflight', lambda env: None)
    monkeypatch.setattr(wave.reviewer_preflight, 'preflight', lambda: None)
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['gpu-0', 'gpu-1'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())
    monkeypatch.setattr(wave, '_source_revision', lambda *_: '1' * 40)
    return wave


def _ground_wave_via_http(tmp_path, monkeypatch, wave, payload: dict):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from jiuwenswarm.factory import intent_compiler
    from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import attach_cockpit_routes

    packet = {}
    executor = wave.WaveExecutor(tmp_path)

    def capture(campaign, iteration, spec, command):
        packet.update(spec, campaign_id=campaign['campaign_id'], wave_id=campaign['wave_id'])
        return {'status': 'completed'}

    monkeypatch.setattr(executor, 'run', capture)
    app = FastAPI()
    service = attach_cockpit_routes(app, wave_executor=executor)
    with TestClient(app) as client:
        result = client.post('/api/factory/cockpit/continuous-runs', json=payload)
        assert result.status_code == 200, result.text
        campaign = service.continuous_controller.wait_for_campaign(result.json()['campaign_id'])
        assert campaign['status'] == 'completed', campaign

    return _ground_packet(tmp_path, monkeypatch, wave, intent_compiler, packet)


def _ground_packet(tmp_path, monkeypatch, wave, intent_compiler, packet: dict):
    class ReachedModel(Exception):
        pass

    def stop_before_model():
        raise ReachedModel

    monkeypatch.setattr(intent_compiler, 'default_model_invoke', stop_before_model)
    directory = tmp_path / packet['wave_id']
    directory.mkdir()
    with pytest.raises(ReachedModel):
        asyncio.run(wave.execute_wave(packet, directory))
    (run,) = directory.glob('intent-*')
    target = json.loads((run / 'meta.json').read_text(encoding='utf-8'))['target']
    goal = yaml.safe_load((run / 'ground.yaml').read_text(encoding='utf-8'))['request']['description']
    return target, goal


@pytest.mark.parametrize('model_id, display_model, target', [
    ('model/granite-4.0-h-tiny', 'Granite-4.0-H-Tiny', GRANITE),
    ('model/lfm2.5-24b-a2b', 'LFM2.5-24B-A2B', LFM),
])
@pytest.mark.parametrize('pack, file_type', [('Q4_K_M', 15), ('Q4_K_S', 14), ('Q8_0', 7)])
def test_continuous_runs_grounds_actual_wave_before_model_call(
    tmp_path, monkeypatch, model_id, display_model, target, pack, file_type,
):
    pytest.importorskip('fcntl', reason='The managed GUI worker uses POSIX GPU leases')
    model_file = tmp_path / f'{display_model}-{pack}.gguf'
    _write_gguf_header(model_file, file_type)
    wave = _prepare_wave_env(tmp_path, monkeypatch, model_file)
    prompt = f'Optimize {display_model} on Bluezone with {pack} weights and f16 KV.'
    payload = {
        'prompt': prompt,
        'target_profile': BLUEZONE,
        'model_id': model_id,
        'model_path': str(model_file),
        'iterations_k': 1,
        'deliveries_per_run': 1,
        'dimension_shape': '1x1x1',
    }

    resolved_target, goal = _ground_wave_via_http(tmp_path, monkeypatch, wave, payload)
    assert resolved_target == target
    assert prompt in goal
    assert 'Q2_K' not in goal
    assert f'Keep {pack} and f16 KV.' in goal
    if target == LFM:
        assert 'granite' not in goal.lower()
        assert 'lfm2.5-24b-a2b' in goal.lower()


@pytest.mark.parametrize('model_id, display_model, target', [
    ('model/granite-4.0-h-tiny', 'Granite-4.0-H-Tiny', GRANITE),
    ('model/lfm2.5-24b-a2b', 'LFM2.5-24B-A2B', LFM),
])
@pytest.mark.parametrize('pack, file_type', [('Q4_K', 15), ('Q8_1', 7)])
def test_execute_wave_honors_explicit_weight_quant_and_never_poisons_lfm_with_granite(
    tmp_path, monkeypatch, model_id, display_model, target, pack, file_type,
):
    pytest.importorskip('fcntl', reason='The managed GUI worker uses POSIX GPU leases')
    from jiuwenswarm.factory import intent_compiler

    model_file = tmp_path / f'{display_model}-{pack}.gguf'
    _write_gguf_header(model_file, file_type)
    wave = _prepare_wave_env(tmp_path, monkeypatch, model_file)
    campaign_id = 'crun-0123456789ab'
    prompt = f'Optimize {display_model} on Bluezone with {pack} weights and f16 KV.'
    packet = {
        'campaign_id': campaign_id,
        'wave_id': wave.wave_id(campaign_id, 1),
        'target_profile': BLUEZONE,
        'prompt': prompt,
        'model_id': model_id,
        'model_path': str(model_file),
        'weight_quant': pack,
        'dimension_shape': '1x1x1',
        'deliveries_per_run': 1,
    }
    resolved_target, goal = _ground_packet(tmp_path, monkeypatch, wave, intent_compiler, packet)
    assert resolved_target == target
    assert prompt in goal
    assert 'Q2_K' not in goal
    assert f'Keep {pack} and f16 KV.' in goal
    if target == LFM:
        assert 'granite' not in goal.lower()
        assert 'lfm2.5-24b-a2b' in goal.lower()


@pytest.mark.parametrize('auto_quant', ['auto', 'AUTO'])
def test_weight_quant_auto_falls_through_to_gguf_header(tmp_path, monkeypatch, auto_quant):
    pytest.importorskip('fcntl', reason='The managed GUI worker uses POSIX GPU leases')
    from jiuwenswarm.factory import intent_compiler

    model_file = tmp_path / 'granite-Q2_K.gguf'
    _write_gguf_header(model_file, 15)
    wave = _prepare_wave_env(tmp_path, monkeypatch, model_file)
    campaign_id = 'crun-0123456789ab'
    prompt = 'Improve decode throughput on Bluezone with f16 KV.'
    packet = {
        'campaign_id': campaign_id,
        'wave_id': wave.wave_id(campaign_id, 1),
        'target_profile': BLUEZONE,
        'prompt': prompt,
        'model_id': 'model/granite-4.0-h-tiny',
        'model_path': str(model_file),
        'weight_quant': auto_quant,
        'dimension_shape': '1x1x1',
        'deliveries_per_run': 1,
    }
    resolved_target, goal = _ground_packet(tmp_path, monkeypatch, wave, intent_compiler, packet)
    assert resolved_target == GRANITE
    assert prompt in goal
    assert 'Q2_K' not in goal
    assert 'keep auto' not in goal.lower()
    assert 'Keep Q4_K_M and f16 KV.' in goal


def test_omitted_model_gguf_header_quant_prevents_q2k_poisoning(tmp_path, monkeypatch):
    pytest.importorskip('fcntl', reason='The managed GUI worker uses POSIX GPU leases')
    # Spoofed filename claims Q2_K, while the real GGUF header encodes general.file_type = 15 (Q4_K_M).
    model_file = tmp_path / 'granite-Q2_K.gguf'
    _write_gguf_header(model_file, 15)
    wave = _prepare_wave_env(tmp_path, monkeypatch, model_file)
    prompt = 'Improve decode throughput on Bluezone with f16 KV.'
    payload = {
        'prompt': prompt,
        'target_profile': BLUEZONE,
        'iterations_k': 1,
        'deliveries_per_run': 1,
        'dimension_shape': '1x1x1',
    }
    resolved_target, goal = _ground_wave_via_http(tmp_path, monkeypatch, wave, payload)
    assert resolved_target == GRANITE
    assert prompt in goal
    assert 'Q2_K' not in goal
    assert 'Keep Q4_K_M and f16 KV.' in goal
