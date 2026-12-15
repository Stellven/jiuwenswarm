"""Integration of the shipped Muse contracts with node-check submission and closure."""
import copy
import json
import shutil

import pytest

from jiuwenswarm.factory import node_check, node_contract, taskgraph
from test_muse_evidence_bindings import build_fixture, close, contract, muse, obs
from test_node_kit_fixtures import RoleReviewer
from test_muse_node_verifiers import CCS
from test_cc_node_v2 import capsule, check, run_node
from test_node_check import git


def isolated_node(store, document, original, *, contract_inputs=(), finalize=False):
    """Use the shipped CC policies and node criteria with a CPU fixture supplying the predecessor inputs."""
    node = copy.deepcopy(original)
    for key in ('stage', 'predecessors', 'inputs', 'slots', 'bounds'):
        node.pop(key, None)
    if contract_inputs:
        node['inputs'] = list(contract_inputs)
    if finalize:
        node['stage'] = 'preliminary'
    node['hands_to'] = 'deliver'
    delivery = dict(node_id='deliver', kind='deliver', objective='Send evidence to the lab', hands_to='lab_manager',
                    outputs=[dict(name='request', kind='lab_request')], predecessors=[node['node_id']],
                    ccs=[dict(cc=node['ccs'][0]['cc'], outputs=['request'], checker={'tools': []})], verifier={'review':False})
    document = copy.deepcopy(document)
    document['extensions'][node_contract.EXTENSION] = dict(format=node_contract.FORMAT, nodes=[node, delivery])
    path = store.home / 'fixture-contract.json'
    path.write_text(json.dumps(document))
    task = store.create_task(dict(task_id='task', objective='Check the shipped policy', source={'subpath':'src'},
                                  contract_id=str(path), allowed_effects=['workspace.write'],
                                  constraints={'local_commits':True}))
    taskgraph.seed_plan(store, task)
    store.advance_decision('task', 0, {'hypothesis':'check candidate'})
    if finalize:
        from jiuwenswarm.factory import scheduler
        from jiuwenswarm.factory.node_finalize import draft_final
        proposed = draft_final(node)
        proposed['outputs'][0].setdefault('criteria', []).append('Cite the authenticated source receipts.')
        result = scheduler.finalize(store, 'task', node['node_id'], proposed, 'Bind the source checker')
        assert result['admitted'], result
    return node_check.NodeChecks(store, reviewer=RoleReviewer())


@pytest.mark.parametrize('name', ['muse-2bit-demo-r8', 'muse-q2-ttft-v2'])
def test_muse_candidate_outputs(name, store, tmp_path):
    document = contract(name)
    nodes = node_contract.from_contract(document)
    assert node_contract.problems(nodes, document) == []
    for n in nodes['nodes']:
        assert n['ccs'] and len({c['cc'] for c in n['ccs']}) == len(n['ccs'])
        assert isinstance(n['verifier']['review'], bool)
    for node_id, output in [('ingest_nvfp4','converter'), ('wire_expert_scales','change')]:
        bound = [c['cc'] for c in node_contract.node(nodes, node_id)['ccs'] if output in c['outputs']]
        assert 'factory.source_workbench' in bound and len(bound) >= 2

    pin = copy.deepcopy(node_contract.node(nodes, 'pin_inputs'))
    checkout = store.home / 'agent-workspace/src'
    checkout.mkdir(parents=True)
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'fixture source')
    commit = git(checkout, 'rev-parse', 'HEAD')
    index = muse.make_checkpoint(tmp_path / 'checkpoint')
    source, = [row for name, row in node_contract.checker_tools(pin) if name == 'source_pin']
    assert source['inputs']['expected_commit'] == '9048bad8d6e3a0f9f1726e238e451181c7e02613'
    source['inputs']['expected_commit'] = commit
    runner = isolated_node(store, document, pin)
    candidates = {output:{'refs':{'evidence_ids':[obs(store, dict(node_id='pin_inputs', **ports))]},
                          'verifier_inputs':ports}
                  for output,ports in [('source_pin',dict(commit=commit)), ('checkpoint_pin',dict(index=str(index)))]}
    from test_node_kit_fixtures import judge_candidate
    ids, verdict = judge_candidate(runner, 'task', 'pin_inputs', candidates)
    graph = taskgraph.plan_patch(store, 'task', {'update':[dict(node_id='pin_inputs', state='done', evidence_ids=ids)]}, 1, 1)
    assert next(n for n in graph['nodes'] if n['node_id']=='pin_inputs')['state'] == 'done'


def test_replaced_image_check_invalidates_probe(store):
    node_id = 'build_image'
    document = contract()
    node = node_contract.node(node_contract.from_contract(document), node_id)
    runner = isolated_node(store, document, node)
    attempt, image = build_fixture(store, 'a', True)
    probe_cc, = [c for c in node['ccs'] if any(row['tool'] == 'factory.builder.verify_build' for row in c['checker']['tools'])]
    inputs = {'image_check':{'refs':{'evidence_ids':[attempt]}, 'verifier_inputs':{'attempt_id':attempt}},
              'image':{'refs':{'build_attempt_id':attempt, 'image_id':image}}}
    part = runner.start('task', node_id, 'cc:'+probe_cc['cc'], candidates=inputs,
                        step_claim='Ran image probe', background=False)
    assert part['passed'], part['reason']
    measure, = part['measurements']
    assert measure['sibling_checks']
    other_attempt, other_image = build_fixture(store, 'b', True)
    graph_node = next(n for n in taskgraph.plan_get(store, 'task')['nodes'] if n['node_id']==node_id)
    image_output, = [o for o in node['outputs'] if o['kind']=='image']
    replacement = runner.host_check(store.get_task('task'), graph_node, image_output,
                                    {'build_attempt_id':other_attempt, 'image_id':other_image})
    assert replacement['passed'] and replacement['obs_id'] not in measure['sibling_checks']
    with pytest.raises(ValueError, match='sibling check for image changed'):
        node_check._require_siblings(store, 'task', graph_node, measure['sibling_checks'])


@pytest.mark.parametrize('separate_job_directory', [False, True])
def test_working_tree_capsule_checks_the_captured_patch(run_node, tmp_path, monkeypatch, separate_job_directory):
    runner, judge, checkout = run_node
    # An untracked file is in the host capture but absent from this verifier's git diff HEAD.
    (checkout / 'untracked.c').write_text('/* BAD */\n')
    if separate_job_directory:
        # A capped verifier's job directory holds the operator's inputs. The host reserved the diff elsewhere.
        attempt = tmp_path / 'job'
        attempt.mkdir()
        call = runner._call_verifier
        monkeypatch.setattr(runner, '_call_verifier',
                            lambda request, work: call(request, attempt, approved_inputs=request['verifier_inputs']))
    result = check(run_node, 'cc:test.build_thing')
    assert result['tool_rows'][0]['status'] == 'fail', result
    assert not result['passed'] and not judge.calls


def test_q2_shared_cache_patch_uses_head_as_preimage(store, tmp_path):
    document = contract('muse-q2-ttft-v2')
    node = node_contract.node(node_contract.from_contract(document), 'port_ttft_cache')
    gates = node_contract.check_spec(node)
    checkout = store.home / 'agent-workspace/src'
    checkout.mkdir(parents=True)
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'fixture source')
    patch = tmp_path / 'cache.diff'
    source = (CCS / 'expert_weight_cache/tests/fixtures/gate-silence-positive.diff').read_text()
    patch.write_text(source.replace('llama-expert-weight-cache.cpp', 'llama-moe-cache.cpp')
                     .replace('LLAMA_EXPERT_CACHE', 'LLAMA_EXPERT_CACHE_NATIVE_PROFILE')
                     .replace('expert_weight_cache:', 'expert_weight_cache_native_profile:'))
    git(checkout, 'apply', str(patch))
    runner = isolated_node(store, document, node)
    results = {c['cc']:runner.start('task', node['node_id'], 'cc:'+c['cc'], step_claim='applied cache patch',
                       candidates={'change':{'checkout':str(checkout)}}, background=False) for c in gates['ccs']
               if 'change' in c['outputs']}
    cache = results['engine.build_expert_weight_cache']
    ownership = results['factory.source_workbench']
    assert cache['candidates']['change'] == ownership['candidates']['change']
    assert ownership['passed'], ownership
    # The shipped cache verifier reaches compile on CPU. The contracted runtime floor must still refuse closure.
    assert cache['measurements'][0]['verifier']['stage_reached'] == 'compile', cache
    assert not cache['passed']


@pytest.mark.parametrize('name', ['muse-2bit-demo-r8', 'muse-q2-ttft-v2'])
@pytest.mark.parametrize('node_id,capsule,output', [('ingest_nvfp4', 'muse_nvfp4_reader', 'converter'),
                                                   ('wire_expert_scales', 'expert_scale_wiring', 'change')])
def test_muse_ccs_on_same_patch(name, node_id, capsule, output, store, monkeypatch):
    document = contract(name)
    node = node_contract.node(node_contract.from_contract(document), node_id)
    gates = node_contract.check_spec(node)
    checkout = store.home / 'agent-workspace/src'
    fixture = CCS / capsule / 'tests/fixtures'
    shutil.copytree(fixture / 'stock', checkout)
    git(checkout, 'init', '-q')
    git(checkout, 'add', '.')
    git(checkout, 'commit', '-qm', 'fixture source')
    git(checkout, 'apply', str(fixture / 'good.diff'))
    # The fixture exercises all shipped entries without a runtime interpreter, model or wiring grant.
    monkeypatch.setenv('FACTORY_MUSE_SPIKES', str(store.home))
    monkeypatch.setenv('FACTORY_MUSE_CAPS', str(store.home))
    runner = isolated_node(store, document, node)
    results = {}
    for cc in gates['ccs']:
        if cc['outputs'] == [output]:
            results[cc['checker']['tools'][0]['tool']] = runner.start('task', node_id, 'cc:'+cc['cc'],
                candidates={output:{'checkout':str(checkout)}}, step_claim='applied patch', background=False)
    owned = results.pop('factory.source_workbench.verify_change')
    assert owned['passed'], owned
    assert all(check['candidates'][output] == owned['candidates'][output] for check in results.values())
    for capability, result in results.items():
        assert not result['passed'], result
        if capsule == 'muse_nvfp4_reader':
            rows = {row['name']: row for row in result['tool_rows']}
            assert rows['patch_input']['status'] == 'pass' and 'diff_path' in rows['patch_input']['detail']
            assert rows['tiny_conversion']['missing_tool'].endswith('/spike-muse-tiny/.venv/bin/python')
        elif capability == 'factory.capped_runner.verify_fixture':
            assert 'found 0' in str(result['tool_rows'])
        else:
            assert 'requires operator approval' in result['reason']
