"""Check the capsule checker boundary across the factory catalog."""
import json
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import read_json, read_yaml
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory.cc_roles import release_kit


CCS = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs'

def capsule_cases():
    for declaration in sorted(CCS.rglob('cc.yaml')):
        folder = declaration.parent
        yield pytest.param(folder, id=folder.relative_to(CCS).as_posix())


@pytest.mark.parametrize('folder', capsule_cases())
def test_capsule_roles(folder):
    declaration = read_yaml(folder / 'cc.yaml')
    roles = read_audience_roles(declaration, folder)
    actor = release_kit(declaration, folder, 'actor')
    checker = release_kit(declaration, folder, 'checker')
    assert actor['materials'] or actor['capabilities']
    if declaration['id'] == 'factory.node_check':
        # The checker agent reads release receipts. Starting another check belongs to the actor.
        assert set(actor['capabilities']) == {'start', 'status'}
        assert not checker['capabilities']
    else:
        assert checker['capabilities'], 'missing capsule checker tool'

    for section in ('materials', 'capabilities'):
        for name, entry in roles[section].items():
            audience = entry['for']
            if section == 'materials' and name == 'roles':
                assert name not in actor[section] and name not in checker[section]
                continue
            assert (name in actor[section]) == (audience in {'actor', 'both'}), name
            assert (name in checker[section]) == (audience in {'checker', 'both'}), name
            if section == 'capabilities' and name.startswith('verify'):
                assert audience == 'checker', name
            if section == 'materials':
                path = Path(declaration['materials'][name]['path'])
                if path.as_posix() in {'helpers/check_markers.py', 'helpers/check_stats.py'}:
                    assert audience in {'checker', 'both'}, name
                elif path.name in {'CHECKER.md', 'VALIDATION.md', 'capsule_checks.py'} or path.name.startswith(('check_', 'verify_')):
                    assert audience == 'checker', name
                    assert str((folder / path).resolve()) not in actor['materials'].values(), name

    rules = Path(checker['materials'][checker['rules']])
    assert rules.name in {'CHECKER.md', 'VALIDATION.md'} and rules.read_text().strip()


def test_checker_rules_must_be_private(tmp_path):
    folder = tmp_path / 'node_check'
    shutil.copytree(CCS / 'node_check', folder)
    roles_path = folder / 'roles.json'
    roles = read_json(roles_path)
    roles['materials']['validation']['for'] = 'both'
    roles_path.write_text(json.dumps(roles))
    with pytest.raises(ValueError, match='checker-only'):
        release_kit(read_yaml(folder / 'cc.yaml'), folder, 'checker')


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
