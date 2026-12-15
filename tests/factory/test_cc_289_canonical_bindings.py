import hashlib
from importlib import import_module
from pathlib import Path

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import CCError, load, release_manifest_bytes, tree_files
from jiuwenswarm.factory import capsules, plan_catalog, scheduler
from jiuwenswarm.factory.final_binding import release_digest
from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec, plan_dimensional_wave

BINDING = dict(op_types=['MUL_MAT'], bottleneck_classes=['memory_bw'],
               hardware_targets=['bluezone-sm89'], quant_scope=['q2_k'])


def test_canonical_inventory_and_legacy_release_paths():
    root = plan_catalog.CCS
    legacy = root.with_name('capability_capsules')
    assert (root / 'atlas-names.json').is_file()
    assert not any(path.is_symlink() for path in root.iterdir())
    rows = [row['id'] for row in capsules.capsule_rows()]
    assert len(rows) == len(set(rows))
    assert capsules.capsule_rows(legacy) == capsules.capsule_rows(root)
    assert plan_catalog.load(legacy)['roots'] == [str(root)]
    # Computed from the sealed manifests reconstructed from the 869019e1a Git blobs.
    original = {
        'cuda_op_timer': 'c3694b36b5f7163216494d7e54c4d75d628c208a92b028a050df8b8d6d30fde5',
        'kernel_variant_evolver': '0097fddd2160797e00e4fbdd5df23001cf072857bb6629e3dd42bb9294355526',
        'mamba_moe_fusion_methods': 'abdffc0a067f4ddd98d42af6ec7d9eafa43009b3c7d5ff77f00f5c3e54ee452f',
        'moe_router_fusion_methods': '807c900fccc7d748d59e1ffc3ccb345a580a6b3bb15251d5455d97c45d3c58d1',
        'rmsnorm_epilogue_fusion_methods': '347ef1680e0f79e2fe36a54b620249ee3ffa0054d600ce6860f1b4cef4fd00b8',
        'speculative_decode_suite': 'b434176af000cb26a51ae10bddc321c0089372e119e578d1b1269b65a5f8d684',
    }
    for folder, pre_move in original.items():
        alias = legacy / folder
        assert capsules.canonical_path(alias) == root / folder
        legacy_module = import_module(f'jiuwenswarm.factory.capability_capsules.{folder}.run')
        new_module = import_module(f'jiuwenswarm.factory.ccs.{folder}.run')
        assert Path(legacy_module.__file__).samefile(new_module.__file__)
        manifest = root / folder / 'cc.yaml'
        declaration = load(manifest)
        assert declaration['id'] in rows
        assert declaration['id'] in scheduler.catalog()
        assert release_digest(alias) == pre_move
        assert pre_move == hashlib.sha256(
            release_manifest_bytes(declaration, tree_files(manifest.parent))).hexdigest()


def test_inventory_detects_broken_links(tmp_path):
    (tmp_path / 'broken').symlink_to('missing', target_is_directory=True)
    with pytest.raises(ValueError, match='[Ll]ink'):
        capsules.capsule_rows(tmp_path)


@pytest.mark.parametrize('change', [
    {'op_types': []}, {'op_types': 'MUL_MAT'}, {'op_types': ['MUL_MAT', 'MUL_MAT']},
    {'op_types': ['*']}, {'bottleneck_classes': ['memory']},
    {'hardware_targets': ['../bluezone']}, {'quant_scope': ['any', 'q2_k']},
    {'quant_scope': [False]}, {'bottleneck_class': ['memory_bw']},
])
def test_invalid_profile_bindings_fail_closed(tmp_path, change):
    path = tmp_path / 'cc.yaml'
    path.write_text(yaml.safe_dump(dict(cc='2', id='test.profile', version='1.0.0',
                                        profile_bindings=BINDING | change)))
    with pytest.raises(CCError, match='profile_bindings'):
        load(path)


def test_declarative_profile_priority_in_scheduler_and_matrix(tmp_path, monkeypatch):
    from jiuwenswarm.factory import scheduler_brief
    from test_cc_288_profile_gap_synthesis import measured_profile

    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: tmp_path)
    for name, binding in [('a_wrong', BINDING | {'quant_scope': ['q4_k']}), ('z_match', BINDING)]:
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'cc.yaml').write_text(yaml.safe_dump(
            dict(cc='2', id=f'test.{name}', version='1.0.0', materials={'method': {'path': 'METHOD.md'}}, profile_bindings=binding)))
    assert load(tmp_path / 'z_match' / 'cc.yaml')['profile_bindings'] == BINDING
    catalog = scheduler.catalog()
    assert catalog['test.z_match']['profile_bindings'] == BINDING

    profile = measured_profile()
    profile['recommended_cc_targets'] = [{'cc_id': 'test.a_wrong', 'slot': 'a_wrong'}]
    slots = [SlotSpec(name, (), (SlotOption('stock'), SlotOption('patch')), dimension='C', cc_id=f'test.{name}')
             for name in ('a_wrong', 'z_match')]
    scheduled = scheduler.plan_matrix_batch(slots, dimension_shape='2x1x1', max_combos=2, kernel_profile=profile)
    direct = plan_dimensional_wave(slots, dimension_shape='2x1x1', max_combos=2, kernel_profile=profile,
                                   profile_bindings={key: item['profile_bindings'] for key, item in catalog.items()})
    for combos in (scheduled, direct):
        assert combos[0].choices == {'a_wrong': 'stock', 'z_match': 'stock'}
        assert combos[1].choices['z_match'] == 'patch'


def test_planner_rejects_duplicate_capsule_sources(tmp_path, monkeypatch):
    from jiuwenswarm.factory import scheduler_brief

    for index, name in enumerate(('first', 'second')):
        folder = tmp_path / name
        folder.mkdir()
        (folder / 'METHOD.md').write_text('Read the catalogue fixture')
        (folder / 'cc.yaml').write_text(yaml.safe_dump(dict(cc='2', id='test.duplicate',
            version=f'1.0.{index}', materials={'method': {'path': 'METHOD.md'}})))
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: tmp_path)
    with pytest.raises(ValueError, match='Duplicate capsule ID'):
        plan_catalog.reload(tmp_path)
    with pytest.raises(ValueError, match='Duplicate capsule ID'):
        scheduler.catalog()


def test_catalog_has_versioned_bindings():
    assert any(row.get('profile_bindings') for row in plan_catalog.load()['capsules'].values())


def test_cockpit_catalog_preserves_typed_binding_target_labels():
    from jiuwenswarm.factory.cc_catalog import build_cc_factory_catalog

    rows = build_cc_factory_catalog()['entries']
    capsule, = [row for row in rows if row['dir_name'] == 'between_kernel_fuser']
    assert capsule['root_kind'] == 'ccs'
    assert capsule['profile_bindings'] == ['bluezone-sm89']


def test_placeholder_is_not_a_profile_binding(tmp_path):
    path = tmp_path / 'cc.yaml'
    (tmp_path / 'METHOD.md').write_text('Use measured operator names')
    path.write_text(yaml.safe_dump(dict(cc='2', id='test.profile', version='1.0.0',
                                        materials={'method': {'path': 'METHOD.md'}},
                                        profile_bindings=BINDING | {'op_types': ['UNKNOWN']})))
    with pytest.raises(CCError, match='profile_bindings'):
        load(path)


def test_same_cc_with_two_sealed_releases_keeps_per_slot_priority(tmp_path):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory.store import Store
    from test_cc_288_profile_gap_synthesis import measured_profile

    with Store(tmp_path / 'factory') as store:
        host = Host(store.home / 'ccstore')
        slots = []
        for index, (name, binding) in enumerate([('z_matching', BINDING), ('a_legacy', None)]):
            source = tmp_path / name
            source.mkdir()
            (source / 'METHOD.md').write_text('Evidence')
            declaration = dict(cc='2', id='test.matrix', version=f'1.0.{index}',
                               materials={'method': {'path': 'METHOD.md'}})
            if binding:
                declaration['profile_bindings'] = binding
            (source / 'cc.yaml').write_text(yaml.safe_dump(declaration))
            slots.append(SlotSpec(name, (), (SlotOption('stock'), SlotOption('patch')), dimension='C',
                                  cc_id='test.matrix', cc_release=host.prepare(source)))
        profile = measured_profile()
        direct = plan_dimensional_wave(slots, dimension_shape='2x1x1', max_combos=2, kernel_profile=profile,
                                       release_store=store)
        planned = scheduler.plan_matrix_batch(slots, dimension_shape='2x1x1', max_combos=2,
                                              kernel_profile=profile, tactics_store=store)
        for combos in (direct, planned):
            assert combos[1].choices == {'a_legacy': 'stock', 'z_matching': 'patch'}
