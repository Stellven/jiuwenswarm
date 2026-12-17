"""Regression tests for Cockpit launch unblocking (#448/#454)."""
from __future__ import annotations

from pathlib import Path

from jiuwenswarm.factory import intent_compiler, model_catalog


def _write_fake_gguf(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal GGUF v3 magic header so inspector accepts it cleanly
    path.write_bytes(b'GGUF\x03\x00\x00\x00' + b'\x00' * 16)


def test_ontology_pack_resolves_to_staged_local_gguf_and_excludes_350m(tmp_path: Path):
    models_dir = tmp_path / 'models'
    tiny_q4 = models_dir / 'granite-4.0-h-tiny' / 'granite-4.0-h-tiny-Q4_K_M.gguf'
    small_350m = models_dir / 'granite-4.0-h-350m-Q4_K_M.gguf'
    _write_fake_gguf(tiny_q4)
    _write_fake_gguf(small_350m)

    cat = model_catalog.build_model_catalog(
        registry_path=tmp_path / 'registry.json',
        search_dirs=[models_dir],
    )
    tiny_models = [m for m in cat['models'] if m['model_id'] == 'model/granite-4.0-h-tiny']
    assert len(tiny_models) == 1
    packs = tiny_models[0]['packs']
    # 350m must NOT be grouped under granite-4.0-h-tiny
    assert not any('350m' in str(p.get('pack_id', '')).lower() for p in packs)
    # Staged local GGUF pack must sort first
    assert packs[0]['staged_locally'] is True
    assert Path(packs[0]['local_path']).resolve() == tiny_q4.resolve()

    # Ontology pack_id ('granite-q4-k-m', local_path=None) must resolve via quant fallback to staged local GGUF
    resolved_path, meta = model_catalog.resolve_model_pack_path(
        model_id='model/granite-4.0-h-tiny',
        pack_id='granite-q4-k-m',
        target_profile='bluezone-sm89',
        registry_path=tmp_path / 'registry.json',
        search_dirs=[models_dir],
    )
    assert resolved_path.resolve() == tiny_q4.resolve()
    assert meta['quant'].upper() == 'Q4_K_M'


def test_resolve_target_spec_selects_quant_agnostic_bluezone_target():
    from jiuwenswarm.factory import gui_wave_executor as gwe

    ontology = intent_compiler.ontology_root()
    q4_spec = gwe.resolve_target_spec(
        'bluezone-sm89', ontology, model_id='model/granite-4.0-h-tiny', quant='Q4_K_M'
    )
    assert q4_spec.name == 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml'

    q2_spec = gwe.resolve_target_spec(
        'bluezone-sm89', ontology, model_id='model/granite-4.0-h-tiny', quant='Q2_K'
    )
    assert q2_spec.name == 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml'

    lfm_spec = gwe.resolve_target_spec(
        'bluezone-sm89', ontology, model_id='model/lfm2.5-24b-a2b', quant='Q4_K_M'
    )
    assert lfm_spec.name == 'lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml'
