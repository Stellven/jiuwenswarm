"""weights.build_weight_pack_compiler 2.1.0 as the factory calls it for node requant_q2.

A node contract names verify_recipe and verify_pack as the verifiers of the node's two evidence outputs (the
local NODE below keeps the declaration the Muse Q2 contracts used). These tests call the capsule the two ways the factory does: the native ccv2 packet on stdin, and the
CC v2 Host with the verifier grants node_check uses, judged by node_check.assess. Synthetic GGUF packs only.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
CAPSULE = REPO / 'jiuwenswarm/factory/ccs/weight_pack_compiler'
sys.path.insert(0, str(CAPSULE / 'tests'))
import wpc_gguf_fixture as fx  # noqa: E402

# The node declaration this capsule serves: a recipe and a Q2_K pack, both evidence.
NODE = {
    'node_id': 'requant_q2',
    'outputs': [{'name': 'recipe', 'kind': 'evidence'}, {'name': 'q2_pack', 'kind': 'evidence'}],
    'verifiers': [
        {'output': 'recipe', 'verifier': 'weights.build_weight_pack_compiler.verify_recipe', 'stage': 'fixture',
         'review': True, 'inputs': {'target': 'q2_k'}},
        {'output': 'q2_pack', 'verifier': 'weights.build_weight_pack_compiler.verify_pack',
         'stage': 'native CC execution', 'review': True,
         'inputs': {'target': 'q2_k', 'expect_bytes_range': [250000000000, 320000000000]}},
    ],
}


def native(capability, **inputs):
    proc = subprocess.run([sys.executable, str(CAPSULE / 'run.py')], capture_output=True, text=True,
                          input=json.dumps({'capability': capability, 'inputs': inputs}))
    assert proc.returncode == 0, proc.stderr
    response = json.loads(proc.stdout)
    assert response['outcome'] == 'ok'
    return response['outputs']


def failed(outputs):
    return {c['name'] for c in outputs['checks'] if c['status'] == 'fail'}


@pytest.fixture
def packs(tmp_path):
    source = fx.make_source(tmp_path)
    imatrix = tmp_path / 'imatrix.gguf'
    imatrix.write_bytes(b'importance')
    recipe = tmp_path / 'recipe.json'
    planned = native('plan_recipe', pack_manifest=str(source[0]), imatrix=str(imatrix), hash=True,
                     recipe_out=str(recipe), disk_grant_bytes=1 << 30)
    assert planned['done'], planned['checks']
    out = tmp_path / 'q2'
    out.mkdir()
    return dict(source=source, recipe=recipe, out=out, imatrix=imatrix)


def test_contract_names_capabilities_the_capsule_declares():
    import yaml
    declaration = yaml.safe_load((CAPSULE / 'cc.yaml').read_text(encoding='utf-8'))
    assert declaration['id'] == 'weights.build_weight_pack_compiler' and declaration['version'] == '2.2.0'
    named = {v['verifier'] for v in NODE['verifiers']}
    assert {o['name'] for o in NODE['outputs']} == {v['output'] for v in NODE['verifiers']}
    for capability in ('verify_recipe', 'verify_pack'):
        assert f'weights.build_weight_pack_compiler.{capability}' in named
        assert declaration['capabilities'][capability]['changes'] == ['workspace.read']
    required = {c: {k for k, v in declaration['capabilities'][c]['takes'].items() if not v.get('optional')}
                for c in ('verify_recipe', 'verify_pack')}
    assert {'target', 'pack_manifest'} <= required['verify_recipe']
    assert {'target', 'source_pack', 'expect_bytes_range'} <= required['verify_pack']


def test_native_packet_clean_and_faulted(packs):
    fx.make_q2(packs['out'])
    first = str(packs['out'] / 'muse-nvfp4-Q2_K-00001-of-00002.gguf')
    recipe = native('verify_recipe', recipe=str(packs['recipe']), pack_manifest=str(packs['source'][0]),
                    disk_grant_bytes=1 << 30, target='q2_k')
    assert recipe['done'] and not failed(recipe)
    pack = native('verify_pack', pack=first, recipe=str(packs['recipe']), source_pack=str(packs['source'][0]),
                  expect_bytes_range=[1, 1 << 30], target='q2_k')
    assert pack['done'] and pack['manifest']['census']['routed_expert'] == {'q2_k': 9}

    faulted = packs['out'].parent / 'faulted'
    faulted.mkdir()
    fx.make_q2(faulted, drop=('blk.1.ffn_gate_exps.scale',), overrides={'blk.2.attn_q.weight': 'q4_k'})
    bad = native('verify_pack', pack=str(faulted), recipe=str(packs['recipe']), source_pack=str(packs['source'][0]),
                 expect_bytes_range=[1, 1 << 30], target='q2_k')
    assert not bad['done'] and {'scale_tensors_present', 'non_expert_types', 'tensor_set'} <= failed(bad)


def test_host_call_with_node_check_grants_and_assess(packs, tmp_path):
    host_mod = pytest.importorskip('jiuwenswarm.ccv2.ccv2')
    node_check = pytest.importorskip('jiuwenswarm.factory.node_check')
    fx.make_q2(packs['out'])
    host = host_mod.Host(tmp_path / 'host', session_grants=node_check.VERIFIER_GRANTS, python=sys.executable)
    release = host.prepare(CAPSULE)
    declaration, _ = host.release(release)

    def verify(capability, inputs, stage):
        grants = sorted(set(node_check.VERIFIER_GRANTS) & set(declaration['capabilities'][capability]['changes']))
        receipt = host.call(release, capability, inputs, grants=grants, timeout=120)
        assert receipt['state'] == 'succeeded', receipt
        return node_check.assess(receipt, stage)

    ok, reached, reason = verify('verify_recipe', {'recipe': str(packs['recipe']), 'target': 'q2_k',
                                                   'pack_manifest': str(packs['source'][0])}, 'fixture')
    assert ok and reached == 'native CC execution', reason
    ok, _, reason = verify('verify_recipe', {'recipe': str(packs['recipe']), 'target': 'q4_k',
                                             'pack_manifest': str(packs['source'][0])}, 'fixture')
    assert not ok and 'target_matches' in reason
    inputs = {'pack': str(packs['out']), 'recipe': str(packs['recipe']), 'source_pack': str(packs['source'][0]),
              'expect_bytes_range': [1, 1 << 30], 'target': 'q2_k'}
    ok, reached, reason = verify('verify_pack', inputs, 'native CC execution')
    assert ok, reason
    (packs['out'] / 'muse-nvfp4-Q2_K-00002-of-00002.gguf').unlink()
    ok, _, reason = verify('verify_pack', inputs, 'native CC execution')
    assert not ok and 'pack_readable' in reason
