"""Check the capsule checker boundary across the factory catalog."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import MATERIAL_KINDS, read_json, read_yaml


CCS = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs'
OTHER_WORKERS = {
    'node_check', 'checkpoint_reader', 'cpu_weight_repack', 'host_expert_store',
    'prefix_state_cache', 'quantized_matmul_kernel', 'sequence_kv_cache',
    'speculative_decoder', 'workspace_allocator',
}


def capsule_cases():
    for declaration in sorted(CCS.rglob('cc.yaml')):
        path = declaration.parent
        name = path.relative_to(CCS).as_posix()
        marks = ()
        if name in OTHER_WORKERS:
            marks = pytest.mark.xfail(reason='converted by W4/W5/W1', strict=False)
        yield pytest.param(path, id=name, marks=marks)


@pytest.mark.parametrize('folder', capsule_cases())
def test_capsule_roles(folder):
    declaration = read_yaml(folder / 'cc.yaml')
    materials = declaration['materials']
    # Both protocol readers reject duplicate keys before they become dicts.
    roles = read_json(folder / materials['roles']['path'])
    assert roles['format'] == 'factory-roles/2'
    assert set(roles) == {'format', 'materials', 'capabilities'}
    assert any(role['for'] == 'checker' for role in roles['capabilities'].values()), 'missing capsule checker tool'
    for section, kinds in [('materials', MATERIAL_KINDS), ('capabilities', {'tool'})]:
        assert roles[section].keys() == declaration.get(section, {}).keys()
        for name, entry in roles[section].items():
            assert set(entry) == {'kind', 'for'}, name
            assert entry['kind'] in kinds, name
            assert entry['for'] in {'actor', 'checker', 'both'}, name
            if section == 'capabilities' and name.startswith('verify'):
                assert entry['for'] == 'checker', name
            if section == 'materials':
                path = Path(materials[name]['path'])
                if path.name in {'CHECKER.md', 'VALIDATION.md'} or path.name.startswith(('check_', 'verify_')):
                    assert entry['for'] == 'checker', name

    checker_files = {
        materials[name]['path'] for name, role in roles['materials'].items()
        if role['for'] == 'checker'
    }
    rules = checker_files & {'CHECKER.md', 'VALIDATION.md'}
    assert rules, 'missing checker rules material'
    assert any('cant_tell' in (folder / path).read_text() for path in rules), 'missing checker halt rule'


@pytest.mark.parametrize(('capsule', 'section', 'checker'), [
    ('builder', 'capabilities', 'verify_build'),
    ('expert_streaming', 'capabilities', 'verify'),
    ('gpu_kernel_lab', 'capabilities', 'trace_dispatch'),
    ('kv_reuse_lab', 'capabilities', 'verify_factory_stage'),
    ('expert_precision_pack', 'capabilities', 'verify'),
    ('muse_nvfp4_reader', 'capabilities', 'verify_pack'),
    ('muse_nvfp4_reader', 'materials', 'pack_verifier'),
    ('expert_scale_wiring', 'materials', 'helper_llama_runs'),
    ('methodology_transfer_lab', 'materials', 'checker'),
])
def test_capsule_checker_entries_are_checker_only(capsule, section, checker):
    entries = read_json(CCS / capsule / 'roles.json')[section]
    assert entries[checker]['for'] == 'checker'


@pytest.mark.parametrize(('capsule', 'names'), [
    ('expert_fill', ['helper_fill_runs']),
    ('expert_scale_wiring', ['helper_kld_compare', 'helper_slice_compare']),
    ('muse_nvfp4_reader', ['helper_tiny_checkpoint']),
    ('expert_precision_pack', ['header_reader', 'pack_planner']),
])
def test_shared_helper_dependencies_are_in_both_kits(capsule, names):
    materials = read_json(CCS / capsule / 'roles.json')['materials']
    for name in names:
        assert materials[name]['for'] == 'both', name


@pytest.mark.parametrize(('capsule', 'rules_file', 'evidence'), [
    ('expert_precision_pack', 'CHECKER.md', 'stock_fallback'),
    ('expert_weight_cache', 'CHECKER.md', 'heldout_cache_replay'),
    ('prefill_batch_sizing', 'VALIDATION.md', 'verify_capped'),
])
def test_rules_identify_alternative_evidence(capsule, rules_file, evidence):
    assert evidence in (CCS / capsule / rules_file).read_text()


@pytest.mark.parametrize(('capsule', 'status_field', 'passed'), [
    ('expert_cache_lab', 'passed', True),
    ('ssd_streaming_lab', 'passed', True),
    ('methodology_transfer_lab', 'cpu_reference_checks', 'passed'),
])
def test_standalone_cpu_checker_runs_with_its_own_materials(tmp_path, capsule, status_field, passed):
    folder = CCS / capsule
    declaration = read_yaml(folder / 'cc.yaml')
    roles = read_json(folder / 'roles.json')
    for name, role in roles['materials'].items():
        if role['for'] in {'checker', 'both'}:
            path = Path(declaration['materials'][name]['path'])
            (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(folder / path, tmp_path / path)

    # Ignore inherited PYTHONPATH so a missing checker import cannot resolve in the actor's kit.
    result = subprocess.run(
        [sys.executable, '-E', '-s', '-B', 'verification.py'], cwd=tmp_path,
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)[status_field] == passed
