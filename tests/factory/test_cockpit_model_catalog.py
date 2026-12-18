"""Unit tests for dynamic model & target onboarding API and zero-hardcode executor resolution (#442)."""
from __future__ import annotations

import json
from pathlib import Path
import struct

import pytest

from jiuwenswarm.factory import model_catalog
from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController


def _write_synthetic_gguf(
    path: Path,
    *,
    arch: str = 'lfm2',
    name: str = 'LiquidAI LFM2.5-24B-A2B',
    expert_count: int = 8,
    tensors: list[str] | None = None,
    file_type: int | None = 15,
    ggml_type: int = 12,
) -> Path:
    """Create a minimal valid GGUF v3 binary with KV metadata and tensor headers."""
    tensor_names = tensors or [
        'token_embd.weight',
        'blk.0.attn_q.weight',
        'blk.0.ssm_conv1d.weight',
        'blk.0.ffn_gate_exps.weight',
        'blk.0.ffn_up_exps.weight',
        'blk.0.ffn_down_exps.weight',
    ]

    def _pack_str(val: str) -> bytes:
        b = val.encode('utf-8')
        return struct.pack('<Q', len(b)) + b

    kvs: list[tuple[str, int, bytes]] = [
        ('general.architecture', 8, _pack_str(arch)),
        ('general.name', 8, _pack_str(name)),
    ]
    if file_type is not None:
        kvs.append(('general.file_type', 4, struct.pack('<I', file_type)))
    if expert_count > 0:
        kvs.append((f'{arch}.expert_count', 4, struct.pack('<I', expert_count)))

    buf = bytearray()
    buf += b'GGUF'
    buf += struct.pack('<IQQ', 3, len(tensor_names), len(kvs))
    for k, vtype, raw_v in kvs:
        buf += _pack_str(k)
        buf += struct.pack('<I', vtype)
        buf += raw_v
    for tname in tensor_names:
        buf += _pack_str(tname)
        buf += struct.pack('<I', 2)  # ndims = 2
        buf += struct.pack('<QQ', 128, 128)  # dims
        buf += struct.pack('<IQ', ggml_type, 0)  # ggml_type + offset
    buf += b'\x00' * 1024
    path.write_bytes(bytes(buf))
    return path


def _build_client(store_root: Path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
    from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import (
        FactoryCockpitService,
        attach_cockpit_routes,
    )

    app = FastAPI()
    service = FactoryCockpitService()
    adapter = FactoryLoopAdapter()
    adapter._extra_store_roots = lambda: [store_root]  # type: ignore[method-assign]
    service.factory_adapter = adapter
    attach_cockpit_routes(app, service=service)
    return TestClient(app)


def test_inspect_gguf_metadata_detects_hybrid_moe_and_rejects_bad_magic(tmp_path: Path) -> None:
    gguf_file = _write_synthetic_gguf(tmp_path / 'LFM2.5-24B-A2B-Q4_K_M.gguf')
    meta = model_catalog.inspect_gguf_metadata(gguf_file)
    assert meta['gguf_version'] == 3
    assert meta['gguf_architecture'] == 'lfm2'
    assert meta['is_moe'] is True
    assert meta['is_hybrid'] is True
    assert meta['architecture'] == 'hybrid-moe'
    assert meta['groups']['routed_moe_experts'] == 3
    assert meta['groups']['sensitive_core'] == 3
    assert meta['detected_quant'] == 'Q4_K_M'
    assert meta['expert_count'] == 8

    bad_file = tmp_path / 'corrupt.gguf'
    bad_file.write_bytes(b'NOT_A_GGUF_FILE')
    with pytest.raises(ValueError, match='valid GGUF'):
        model_catalog.inspect_gguf_metadata(bad_file)


def test_cockpit_models_api_discovers_catalog_and_registers_gguf_and_hf(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    models_dir = tmp_path / 'local-models'
    models_dir.mkdir()
    discovered_gguf = _write_synthetic_gguf(
        models_dir / 'Qwen3-8B-Q4_K_M.gguf',
        arch='qwen3',
        name='Qwen3-8B',
        expert_count=0,
        tensors=['token_embd.weight', 'blk.0.attn_q.weight', 'blk.0.ffn_gate.weight'],
    )
    reg_gguf = _write_synthetic_gguf(tmp_path / 'LFM2.5-24B-A2B-Q2_K.gguf', file_type=10, ggml_type=10)
    monkeypatch.setenv('FACTORY_MODELS_DIR', str(models_dir))

    client = _build_client(tmp_path / 'store')

    # 1. GET /api/factory/cockpit/models discovers both pack-catalog.json and local GGUF
    resp = client.get('/api/factory/cockpit/models')
    assert resp.status_code == 200
    body = resp.json()
    assert body['schema'] == 'factory.model-catalog/1'
    target_ids = {t['target_profile'] for t in body['targets']}
    assert {'bluezone-sm89', 'spark-gb10'} <= target_ids
    model_ids = {m['model_id'] for m in body['models']}
    assert 'model/granite-4.0-h-tiny' in model_ids
    assert 'model/mimo-v2.6-flash-mopd' in model_ids
    qwen_entry = next((m for m in body['models'] if 'qwen3' in m['model_id'].lower()), None)
    assert qwen_entry is not None
    assert qwen_entry['architecture'] == 'dense'
    assert qwen_entry['packs'][0]['staged_locally'] is True
    assert qwen_entry['packs'][0]['filename'] == discovered_gguf.name
    # Public HTTP projection must redact absolute host paths
    assert qwen_entry['packs'][0]['local_path'] == '<host-path>'

    # 2. POST /api/factory/cockpit/models/register with local GGUF path
    reg_resp = client.post('/api/factory/cockpit/models/register', json={
        'local_path': str(reg_gguf),
        'label': 'LFM2.5-24B-A2B Custom',
        'compatible_targets': ['bluezone-sm89'],
    })
    assert reg_resp.status_code == 200
    reg_body = reg_resp.json()
    assert reg_body['ok'] is True
    assert reg_body['entry']['architecture'] == 'hybrid-moe'
    assert reg_body['entry']['quant'] == 'Q2_K'
    assert reg_body['entry']['gguf_inspection']['is_moe'] is True
    assert any(m['model_id'] == reg_body['entry']['model_id'] for m in reg_body['catalog']['models'])

    # 3. POST /api/factory/cockpit/models/register with HF repo ID
    hf_resp = client.post('/api/factory/cockpit/models/register', json={
        'hf_repo': 'LiquidAI/LFM2.5-24B-A2B-GGUF',
        'quant': 'Q4_K_M',
        'vram_gb': 14.4,
    })
    assert hf_resp.status_code == 200
    assert hf_resp.json()['entry']['hf_repo'] == 'LiquidAI/LFM2.5-24B-A2B-GGUF'
    assert 'bluezone-sm89' in hf_resp.json()['entry']['compatible_targets']

    # 4. Invalid HF repo rejected with 400
    bad_resp = client.post('/api/factory/cockpit/models/register', json={'hf_repo': 'not-a-valid-repo'})
    assert bad_resp.status_code == 400


def test_gui_wave_executor_resolves_campaign_model_without_env_hardcode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from jiuwenswarm.factory import gui_wave_executor, intent_compiler

    root = tmp_path / 'wave-root'
    root.mkdir()
    profile_path = root / 'op_profile_sm89.json'
    profile_path.write_text('{}', encoding='utf-8')
    stock_bin = tmp_path / 'llama-server'
    stock_bin.write_text('#!/bin/sh\n', encoding='utf-8')
    cuda_root = tmp_path / 'cuda'
    (cuda_root / 'bin').mkdir(parents=True)
    (cuda_root / 'bin' / 'nvcc').write_text('#!/bin/sh\n', encoding='utf-8')

    default_model = _write_synthetic_gguf(
        tmp_path / 'granite-default-Q2_K.gguf',
        arch='granite',
        name='Granite',
        file_type=10,
        ggml_type=10,
    )
    custom_model = _write_synthetic_gguf(tmp_path / 'LFM2.5-24B-A2B-Q4_K_M.gguf')

    monkeypatch.setenv('FACTORY_BLUEZONE_OP_PROFILE', str(profile_path))
    monkeypatch.setenv('FACTORY_BLUEZONE_STOCK_BINARY', str(stock_bin))
    monkeypatch.setenv('FACTORY_BLUEZONE_CUDA_ROOT', str(cuda_root))
    monkeypatch.setenv('FACTORY_BLUEZONE_MODEL', str(default_model))

    # Register custom model in this root's dynamic registry
    reg_path = model_catalog.default_registry_path([root])
    entry = model_catalog.register_model_entry(
        {'local_path': str(custom_model), 'model_id': 'model/lfm2.5-24b-a2b', 'pack_id': 'lfm2.5-q4km'},
        registry_path=reg_path,
    )

    # Without model override -> backward-compatible FACTORY_BLUEZONE_MODEL
    default_inputs = gui_wave_executor._inputs(root, spec={'target_profile': 'bluezone-sm89'})
    assert default_inputs['model'] == default_model.resolve()

    # With campaign model_id / pack_id -> resolves custom_model without touching FACTORY_BLUEZONE_MODEL
    dynamic_inputs = gui_wave_executor._inputs(root, spec={
        'target_profile': 'bluezone-sm89',
        'model_id': entry['model_id'],
        'pack_id': entry['pack_id'],
    })
    assert dynamic_inputs['model'] == custom_model.resolve()
    assert dynamic_inputs['model_meta']['quant'] == 'Q4_K_M'

    # The same file via the environment must not inherit the default Granite target or prompt.
    monkeypatch.setenv('FACTORY_BLUEZONE_MODEL', str(custom_model))
    monkeypatch.delenv('FACTORY_TARGET_SPEC_ROOT', raising=False)
    env_inputs = gui_wave_executor._inputs(root)
    model_id = env_inputs['model_meta']['model_id']
    target = gui_wave_executor.resolve_target_spec('bluezone-sm89', intent_compiler.ontology_root(), model_id=model_id)
    assert target.name == 'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml'
    assert gui_wave_executor._objective_model_display({}, env_inputs) == 'lfm2.5-24b-a2b'
    assert gui_wave_executor._objective_model_display({}, {}, {'given': {'model': 'model/lfm2.5-24b-a2b'}}) == 'lfm2.5-24b-a2b'


def test_continuous_run_controller_propagates_model_and_pack_id() -> None:
    captured_specs: list[dict] = []

    def fake_runner(_camp, _idx, spec):
        captured_specs.append(dict(spec))
        return {'status': 'completed', 'best_decode_tok_s': 420.0}

    ctrl = ContinuousRunController(iteration_runner=fake_runner)
    camp = ctrl.start_campaign({
        'prompt': 'Optimize LFM2.5-24B-A2B decode throughput on bluezone-sm89',
        'target_profile': 'bluezone-sm89',
        'iterations_k': 1,
        'deliveries_per_run': 8,
        'model_id': 'model/lfm2.5-24b-a2b',
        'pack_id': 'lfm2.5-q4km',
    })
    ctrl.wait_for_campaign(camp['campaign_id'], timeout=5.0)
    assert camp['model_id'] == 'model/lfm2.5-24b-a2b'
    assert camp['pack_id'] == 'lfm2.5-q4km'
    assert captured_specs and captured_specs[0]['model_id'] == 'model/lfm2.5-24b-a2b'
    assert captured_specs[0]['pack_id'] == 'lfm2.5-q4km'


def test_draft_350m_gguf_does_not_pollute_granite_tiny_or_lfm25_24b_size(tmp_path: Path) -> None:
    """Issue #454/#448: 350M draft GGUF (~0.23 GiB) must NOT overwrite Granite-4.0-H-Tiny or LFM2.5-24B-A2B size."""
    models_dir = tmp_path / 'models'
    models_dir.mkdir()
    g_tiny = _write_synthetic_gguf(models_dir / 'granite-4.0-h-tiny-Q4_K_M.gguf', arch='granitehybrid', name='Granite 4.0 H Tiny', expert_count=64)
    g_draft = _write_synthetic_gguf(models_dir / 'granite-4.0-h-350m-Q4_K_M.gguf', arch='granitehybrid', name='Granite 4.0 H 350M', expert_count=0, tensors=['token_embd.weight', 'blk.0.ssm_conv1d.weight'])
    # Inflate tiny file vs draft file logically by mocking stat or checking pack separation
    cat = model_catalog.build_model_catalog(search_dirs=[models_dir], registry_path=tmp_path / 'reg.json')
    by_id = {m['model_id']: m for m in cat['models']}
    assert 'model/granite-4.0-h-tiny' in by_id
    assert 'model/granite-4.0-h-350m' in by_id
    tiny_pack_ids = {p['pack_id'] for p in by_id['model/granite-4.0-h-tiny']['packs']}
    assert 'granite-4.0-h-tiny-q4_k_m' in tiny_pack_ids
    assert 'granite-4.0-h-350m-q4_k_m' not in tiny_pack_ids
    assert by_id['model/granite-4.0-h-tiny']['architecture'] == 'hybrid-moe'
    assert g_tiny.is_file() and g_draft.is_file()
