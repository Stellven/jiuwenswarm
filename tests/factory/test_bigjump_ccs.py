"""Big-Jump CCv2 bundle, native tool and Scheduler admission regressions."""

import json
import subprocess

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import Host, load
from jiuwenswarm.ccv2.roles import read_audience_roles
from jiuwenswarm.factory import node_worker, plan_catalog, scheduler
from jiuwenswarm.factory.taskgraph import plan_get
from jiuwenswarm.gateway.channel_manager.web.capsule_catalog import CapsuleCatalog

from test_node_finalize import good_final, planned  # noqa: F401

BUILDERS = [
    ('moe_block_fuser', 'backend.build_moe_block_fuser', '1.0.0', 'C_moe_block_fuse',
     'LLAMA_MOE_BLOCK_FUSE', 'moe_block_fuse: active', 'build_moe_ffn'),
    ('mamba_block_fuser', 'backend.build_mamba_block_fuser', '1.0.0', 'C_mamba_block_fuse',
     'LLAMA_MAMBA_BLOCK_FUSE', 'mamba_block_fuse: active', 'build_mamba2_layer'),
    ('mamba_spec_rollback', 'runtime.build_mamba_spec_rollback', '1.0.1', 'R_spec',
     'LLAMA_M6_MAMBA_SPEC', 'm6_mamba_spec: active', 'n_rs_seq'),
]
GRANTS = ['workspace.read', 'process.exec']


@pytest.fixture
def source_checkout(tmp_path):
    checkout = tmp_path / 'engine'
    checkout.mkdir()
    source = checkout / 'backend.cpp'
    source.write_text('// stock\n', encoding='utf-8')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()

    git('init', '-q')
    git('add', 'backend.cpp')
    git('-c', 'user.name=Factory test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'stock')
    return source, git('rev-parse', 'HEAD')


def test_mamba_spec_rollback_preserves_original_release_pin():
    catalog = CapsuleCatalog()
    path = 'mamba_spec_rollback/cc.yaml'
    original_release = '96c77130ea4ca131c000702733cafa9d16bcad644b3ebffaaf4d9e0376d5b247'
    current_release = '2c0dc11bed01be02e7b63ff9f77701d5cef7f429ffc81060a1e79e6abdbedcde'

    original = catalog.pins('run5-bigjump-ccs-migration.json', release_key='to_release')[path]
    assert original['from_release'] is None
    assert (original['to_version'], original['to_release']) == ('1.0.0', original_release)

    migration = catalog.pins('issue-278-mamba-spec-rollback-migration.json', release_key='to_release')[path]
    assert migration['from_commit'] == '56a4dcf3569fd7e3153d0c94c39d518b72a5027c'
    assert (migration['from_version'], migration['from_release']) == ('1.0.0', original_release)
    assert (migration['to_version'], migration['to_release']) == ('1.0.1', current_release)

    pin = catalog.release_pins()[path]
    assert (pin['old_release'], pin['new_release']) == (original_release, current_release)


@pytest.mark.parametrize('folder,cc_id,version,region,gate,marker,hook', BUILDERS)
def test_bigjump_sealed_builder_and_tools(
    tmp_path, monkeypatch, source_checkout, folder, cc_id, version, region, gate, marker, hook,
):
    root = plan_catalog.CCS / folder
    declaration = load(root / 'cc.yaml')
    assert (declaration['id'], declaration['version']) == (cc_id, version)

    # Native calls run from their attempt directory and import the shared Factory tools.
    monkeypatch.setenv('PYTHONPATH', str(plan_catalog.CCS.parents[2]))
    host = Host(tmp_path / 'ccstore', session_grants=GRANTS)
    release = host.seal(root)
    pin = CapsuleCatalog().release_pins()[f'{folder}/cc.yaml']['new_release']
    assert release == pin
    sealed_declaration, bundle = Host.verified_release(host.store, pin)
    assert sealed_declaration == declaration
    roles = read_audience_roles(declaration, bundle)
    assert roles['agent_contract']['runtime'] == 'openjiuwen.deep_agent'
    assert roles['agent_contract']['max_output_bytes'] == 8192
    assert roles['agent_contract']['skill_entrypoint'] == 'METHOD.md'
    assert not list(bundle.rglob('*.patch'))

    component_path = bundle / declaration['materials']['component']['path']
    spec = yaml.safe_load(component_path.read_text(encoding='utf-8'))
    assert spec['kind'] == 'builder_spec'
    assert spec['modifies_region'] == [region]
    assert spec['configuration']['env'] == {gate: '1'}
    assert any(marker in check for check in spec['engagement_checks'])
    entry = plan_catalog.load()['capsules'][cc_id]
    assert entry['atlas_kind'] == 'builder'
    assert entry['builder'] and entry['realizable']
    assert entry['checker'] == ['verify']

    source, base_commit = source_checkout
    source.write_text(f'int {hook} = 0;\n', encoding='utf-8')
    checkout = str(source.parent)
    located = host.call(release, 'locate_hooks', {'checkout': checkout})
    assert located['completeness'] == 'complete', (located['reason'], located['diagnostics'])
    assert any(match['file'] == source.name and match['symbol'] == hook
               for match in located['outputs']['matches'])
    inputs = {'checkout': checkout, 'base_commit': base_commit}
    failed = host.call(release, 'verify', inputs)
    assert not failed['outputs']['done']
    assert {'opt_in_env_gate', 'activation_marker_lv3'} <= {
        row['name'] for row in failed['outputs']['checks'] if row['status'] == 'fail'
    }
    source.write_text(f'''#include <cstdlib>
#include <cstring>

void {hook}() {{
    const char *value = std::getenv("{gate}");
    if (value && std::strcmp(value, "1") == 0) {{
        GGML_LOG_INFO("{marker}\\n");
    }}
}}
''', encoding='utf-8')
    passed = host.call(release, 'verify', inputs)
    assert passed['outputs']['done'], passed['outputs']['checks']


def test_scheduler_pulls_bigjump_builders_outside_planner_choices(planned, source_checkout):
    task_id, node_id = 'pf', 'integrate'
    ids = {row[1] for row in BUILDERS}
    planned._db.execute('UPDATE tasks SET allowed_effects=? WHERE task_id=?',
                        (json.dumps(GRANTS), task_id))
    final = good_final()
    assert ids.isdisjoint(final['work']['eligible_ccs'])
    assert ids.isdisjoint(final['work']['helpful_ccs'])
    assert scheduler.finalize(planned, task_id, node_id, final, 'Keep the planned output assignment.')['admitted']
    graph = plan_get(planned, task_id)
    node = next(node for node in graph['nodes'] if node['node_id'] == node_id)
    binding = scheduler.bind_dispatch(planned, task_id, node)
    assert ids.isdisjoint(binding['releases'])

    record = scheduler.admit_extra_capsules(planned, task_id, node_id, sorted(ids),
                                            reason='Locate optimization hooks for this dispatch.')
    additions = planned.read(task_id, record['obs_id'])['values']['capsules']
    assert set(additions) == ids
    assert plan_get(planned, task_id) == graph

    source, _ = source_checkout
    actor = node_worker.actor_catalog([plan_catalog.CCS], planned.home / 'ccstore', GRANTS,
                                     source.parent, planned.home, task_id, node_id)
    kits = scheduler.actor_kits(planned, binding)
    pins = CapsuleCatalog().release_pins()
    for folder, cc_id, *_ in BUILDERS:
        release = actor.release_for(cc_id)
        assert release == kits[cc_id]['release'] == additions[cc_id]['release'] == pins[f'{folder}/cc.yaml']['new_release']
        assert additions[cc_id]['capabilities'] == ['locate_hooks']
        assert set(kits[cc_id]['capabilities']) == {'locate_hooks'}
        assert 'component' in kits[cc_id]['materials']
        assert 'checker' not in kits[cc_id]['materials']
