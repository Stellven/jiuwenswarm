"""Offline regressions for checker tool admission, receipts, and Muse migration."""
import copy
import hashlib
import json
from pathlib import Path

import pytest
import yaml

from jiuwenswarm.factory import final_binding, node_check, node_contract, node_finalize
from scripts.factory.convert_node_contracts import convert
from test_cc_node_v2 import Judge, capsule
from test_node_check_binding import checkout, new_task, node_of, update


CC = 'test.build_thing'
FIRST = CC + '.verify'
SECOND = CC + '.verify_more'
EVIDENCE = CC + '.verify_evidence'
NATIVE = 'native CC execution'


def node():
    return dict(node_id='build', kind='build', objective='Build the change', hands_to='deliver',
                outputs=[dict(name='change', kind='diff'), dict(name='second', kind='diff')],
                ccs=[dict(cc=CC, outputs=['change', 'second'], checker={'tools': [
                    dict(tool=FIRST, outputs=['change'], stage=NATIVE, inputs={'tolerance': 1}),
                    dict(tool=SECOND, outputs=['change'], stage=NATIVE, inputs={'tolerance': 2}),
                    dict(tool=FIRST, outputs=['second'], stage=NATIVE, inputs={'tolerance': 3}),
                ]})], verifier={'review': True})


@pytest.fixture
def tool_capsule(capsule):
    declaration = capsule / 'cc.yaml'
    data = yaml.safe_load(declaration.read_bytes())
    data['capabilities']['verify_more'] = copy.deepcopy(data['capabilities']['verify'])
    data['capabilities']['verify_more']['takes']['witness'] = 'text'
    data['capabilities']['verify_more']['gives']['result'] = 'json'
    evidence = copy.deepcopy(data['capabilities']['verify_more'])
    evidence['takes'] = {'receipt': 'text', 'tolerance': 'json'}
    data['capabilities']['verify_evidence'] = evidence
    declaration.write_text(yaml.safe_dump(data))
    roles = capsule / 'roles.json'
    data = json.loads(roles.read_bytes())
    data['capabilities']['verify_more'] = {'kind': 'tool', 'for': 'checker'}
    data['capabilities']['verify_evidence'] = {'kind': 'tool', 'for': 'checker'}
    roles.write_text(json.dumps(data))
    (capsule / 'run.py').write_text("""
import json
import sys
from pathlib import Path

request = json.load(sys.stdin)
inputs = request['inputs']
tolerance = inputs['tolerance']
patch = Path(inputs['diff_path']).read_text() if 'diff_path' in inputs else inputs['receipt']
if request['capability'] == 'verify_more':
    assert inputs['witness'] == 'captured source'
failed = (tolerance == 2 and 'BAD' in patch)
unavailable = (tolerance == 2 and 'MISSING' in patch)
row = dict(name='candidate', stage='native CC execution',
           status='fail' if failed else 'skipped' if unavailable else 'pass',
           detail=f'{request["capability"]} used tolerance {tolerance}')
if unavailable:
    row['missing_tool'] = 'test-compiler'
outputs = dict(done=not (failed or unavailable), checks=[row])
if request['capability'] in ('verify_more', 'verify_evidence'):
    outputs['result'] = {'tolerance': tolerance}
print(json.dumps(dict(outcome='ok', outputs=outputs)))
""")
    return capsule


@pytest.mark.parametrize(('mutation', 'reason'), [
    (lambda cc: cc.update(checker={'tool': FIRST}), 'tool'),
    (lambda cc: cc['checker']['tools'][1].update(outputs=['absent']), 'bound output'),
    (lambda cc: cc['checker']['tools'][1].update(tool=FIRST), 'duplicate'),
    (lambda cc: cc['checker']['tools'][1].update(tool='test.some_other.verify'), 'checker-only'),
    (lambda cc: cc['checker']['tools'][1].update(inputs={'checkout': 'bad'}), 'set by the host'),
    (lambda cc: cc['checker']['tools'][1].update(seal=True), 'evidence output'),
])
def test_tool_rows_are_validated(tool_capsule, mutation, reason):
    contract = node()
    assert not node_finalize.shape_problems(contract)
    mutation(contract['ccs'][0])
    assert reason in ' '.join(node_finalize.shape_problems(contract))


@pytest.mark.parametrize(('mutation', 'reason'), [
    (lambda rows: rows.pop(1), 'removed checker tool'),
    (lambda rows: rows[1].update(stage='fixture'), 'stage'),
    (lambda rows: rows[1].update(outputs=['second']), 'removed checker tool'),
    (lambda rows: rows[1].update(inputs={'tolerance': 1}), 'pinned input'),
])
def test_revision_retains_each_tool_policy(tool_capsule, mutation, reason):
    previous = dict(node(), stage='preliminary')
    final = dict(copy.deepcopy(previous), stage='final')
    rows = final['ccs'][0]['checker']['tools']
    rows.reverse()
    rows[1]['stage'] = 'compile'
    assert node_finalize.check_final(previous, final) == []
    mutation(rows)
    assert reason in ' '.join(node_finalize.check_final(previous, final))


def test_converter_preserves_policy_by_tool_and_output():
    contract = node()
    del contract['ccs'], contract['verifier']
    contract['verifiers'] = [
        dict(output='change', verifier=FIRST, stage=NATIVE, inputs={'tolerance': 1}),
        dict(output='change', verifier=SECOND, stage='compile', inputs={'tolerance': 2}),
        dict(output='second', verifier=FIRST, stage=NATIVE, inputs={'tolerance': 3}),
    ]
    prior = dict(format='factory.node-contracts/1', nodes=[contract])
    migrated, = convert(prior)['nodes']
    bound, = migrated['ccs']
    assert bound['outputs'] == ['change', 'second']
    rows = bound['checker']['tools']
    assert [(r['tool'], r['outputs'], r['stage'], r['inputs']) for r in rows] == [
        (FIRST, ['change'], NATIVE, {'tolerance': 1}),
        (SECOND, ['change'], 'compile', {'tolerance': 2}),
        (FIRST, ['second'], NATIVE, {'tolerance': 3}),
    ]
    assert migrated['verifier'] == {'review': True}


def test_converter_preserves_and_validates_named_seals(tool_capsule):
    contract = node()
    del contract['ccs'], contract['verifier']
    contract['outputs'] = [dict(name='receipt', kind='evidence')]
    row = dict(output='receipt', verifier=EVIDENCE, stage=NATIVE, seal='result')
    contract['verifiers'] = [row]
    prior = dict(format='factory.node-contracts/1', nodes=[contract])
    converted, = convert(prior)['nodes']
    assert converted['ccs'][0]['checker']['tools'][0]['seal'] is True
    row['seal'] = 'checks'
    with pytest.raises(ValueError, match='declared evidence port is result'):
        convert(prior)
    declaration = tool_capsule / 'cc.yaml'
    data = yaml.safe_load(declaration.read_bytes())
    data['capabilities']['verify_evidence']['gives']['alternative'] = 'json'
    declaration.write_text(yaml.safe_dump(data))
    row['seal'] = 'result'
    converted, = convert(prior)['nodes']
    assert converted['ccs'][0]['checker']['tools'][0]['seal'] == 'result'
    assert node_finalize.shape_problems(converted) == []


def test_revision_bound_applies_only_to_the_addressed_tool(tool_capsule):
    previous = dict(node(), stage='preliminary', bounds={
        'ccs.test.build_thing.checker.tools.change.verify_more.inputs.tolerance': 'lower',
    })
    final = node_finalize.draft_final(previous)
    final['ccs'][0]['checker']['tools'][1]['inputs']['tolerance'] = 1
    assert not node_finalize.check_final(previous, final)
    final['ccs'][0]['checker']['tools'][0]['inputs']['tolerance'] = 0
    assert 'pinned input must stay' in ' '.join(node_finalize.check_final(previous, final))


def prepare(store, tmp_path, tool_capsule, contract):
    delivery = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc=CC, outputs=['request'], checker={'tools': []})], verifier={'review': False})
    new_task(store, tmp_path, 'tools', dict(format=node_contract.FORMAT, nodes=[contract, delivery]))
    judge = Judge()
    return node_check.NodeChecks(store, reviewer=judge, ccs_roots=[tool_capsule.parent]), judge


@pytest.mark.parametrize(('marker', 'outcome'), [('good', 'pass'), ('good /* BAD */', 'fail'),
                                                 ('good /* MISSING */', 'error')])
def test_one_signoff_runs_tools_then_calls_checker(store, tmp_path, tool_capsule, checkout, marker, outcome):
    runner, judge = prepare(store, tmp_path, tool_capsule, node())
    (checkout / 'a.c').write_text(f'int {marker};\n')
    outputs = {name: {'checkout': str(checkout)} for name in ('change', 'second')}
    candidates = dict(outputs, change=dict(outputs['change'], verifier_inputs={'witness': 'captured source'}))
    result = runner.start('tools', 'build', f'cc:{CC}', candidates=candidates,
                          step_claim='Updated source', background=False)
    assert result['outcome'] == outcome, result['reason']
    assert [r['entry']['verifier'] for r in result['measurements']] == (
        [FIRST, SECOND, FIRST] if outcome == 'pass' else [FIRST, SECOND])
    assert [r['detail'] for r in result['tool_rows']][:2] == [
        'verify used tolerance 1', 'verify_more used tolerance 2']
    assert [(r['tool'], r['output']) for r in result['tool_rows']][:2] == [
        (FIRST, 'change'), (SECOND, 'change')]
    if outcome == 'pass':
        assert [role for role, _ in judge.calls] == ['checker']
        packet = judge.calls[0][1]
        for tool_row, measurement in zip(packet['tool_rows'], result['measurements'], strict=True):
            candidate = packet['outputs'][tool_row['output']]
            checked = tool_row['verified_diff']
            assert checked['sha256'] == hashlib.sha256(candidate['diff'].encode()).hexdigest()
            assert checked['head'] == candidate['head']
            assert checked['observation'] == measurement['obs_id']
        verdict = runner.start('tools', 'build', 'node', candidates=outputs, background=False)
        assert verdict['passed'], verdict['reason']
        update(store, 'tools', node_id='build', state='done', evidence_ids=[result['obs_id'], verdict['obs_id']])
        assert node_of(store, 'tools', 'build')['state'] == 'done'
    else:
        assert judge.calls == []
        with pytest.raises(ValueError, match='passing sign-off'):
            runner.start('tools', 'build', 'node', candidates=outputs, background=False)


def test_a_tool_seals_its_declared_evidence(store, tmp_path, tool_capsule):
    contract = node()
    contract['outputs'] = [dict(name='receipt', kind='evidence')]
    contract['ccs'][0].update(outputs=['receipt'], checker={'tools': [
        dict(tool=EVIDENCE, outputs=['receipt'], stage=NATIVE, inputs={'tolerance': 1}, seal=True)]})
    runner, _ = prepare(store, tmp_path, tool_capsule, contract)
    record = store.append_observation('tools', dict(kind='receipt', values={
        'node_id': 'build', 'receipt': 'good'}))
    artifact = store.put_artifact('tools', 'receipt-file', b'good', 'text/plain', None)
    # The live Builder actor grouped its build-result observation with file receipts.
    refs = {'evidence_ids': [record['obs_id']], 'artifact_ids': [record['obs_id'], artifact['artifact_id']]}
    result = runner.start('tools', 'build', f'cc:{CC}', candidates={'receipt': {
        'refs': refs, 'verifier_inputs': {'receipt': 'good'}}},
        step_claim='Recorded evidence', background=False)
    assert result['passed'], result['reason']
    assert all('verified_diff' not in row for row in result['tool_rows'])
    measurement, = result['measurements']
    sealed = measurement['verifier']['sealed_artifact']
    assert json.loads(store.artifact_bytes('tools', sealed)) == {'tolerance': 1}


def test_dispatch_checks_every_tool_against_the_capsule_pin(store, tmp_path, tool_capsule, monkeypatch):
    runner, _ = prepare(store, tmp_path, tool_capsule, node())
    visited = []
    active = node_check._require_active_release

    def check(release, capability):
        visited.append((release, capability))
        active(release, capability)

    monkeypatch.setattr(node_check, '_require_active_release', check)
    binding = final_binding.freeze_binding(store, 'tools', 'build', ccs_roots=runner.ccs_roots)
    assert binding['releases'].keys() == {CC}
    assert {cap for _, cap in visited} == {'verify', 'verify_more'}
    assert {release for release, _ in visited} == {binding['releases'][CC]['release']}


@pytest.mark.parametrize(('task_id', 'revision'), [
    ('muse-2bit-demo-r8', 'muse-2bit-demo-r8-rev9'),
    ('muse-q2-ttft', 'muse-q2-ttft-v2-rev2'),
])
def test_muse_task_pins_and_tool_rows(task_id, revision):
    factory = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory'
    task = json.loads((factory / 'tasks' / f'{task_id}.json').read_bytes())
    data = (factory / 'contracts' / f'{revision}.json').read_bytes()
    assert task['constraints']['contract_revision'] == revision
    assert task['constraints']['contract_sha256'] == hashlib.sha256(data).hexdigest()
    document = node_contract.from_contract(json.loads(data))
    assert document['format'] == node_contract.FORMAT
    assert not node_contract._schema_problems(document)
    bound = node_contract.node(document, 'ingest_nvfp4')['ccs']
    reader, = [c for c in bound if c['cc'] == 'weights.build_muse_nvfp4_reader']
    assert {r['tool'].split('.')[-1]: r['outputs'] for r in reader['checker']['tools']} == {
        'verify': ['converter'], 'verify_pack': ['nvfp4_pack']}
    if task_id == 'muse-2bit-demo-r8':
        build = node_contract.node(document, 'build_base_engine')['ccs']
        runner, = [c for c in build if c['cc'] == 'factory.capped_runner']
        assert [r['outputs'] for r in runner['checker']['tools']] == [['build_receipt'], ['smoke']]
        requant = node_contract.node(document, 'requant_2bit')['ccs']
        runner, = [c for c in requant if c['cc'] == 'factory.capped_runner']
        assert [r['tool'] for r in runner['checker']['tools']] == ['factory.capped_runner.verify_run'] * 2
        assert [len(r['inputs']['runs']) for r in runner['checker']['tools']] == [1, 2]


@pytest.mark.parametrize('revision', ['r9', 'r10', 'r11'])
def test_staged_muse_contract_pins_and_plans(revision):
    from jiuwenswarm.factory import contract, planner

    demo = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/demo'
    task_id = f'muse-2bit-demo-{revision}'
    task = json.loads((demo / 'tasks' / f'{task_id}.json').read_bytes())
    pin = task['constraints']['contract_revision']
    path = demo / 'contracts' / f'{pin}.json'
    assert task['constraints']['contract_sha256'] == hashlib.sha256(path.read_bytes()).hexdigest()
    document = node_contract.from_contract(contract.load(path))
    plan = json.loads((demo / 'tasks' / task['plan']).read_bytes())
    assert planner.check_plan(plan, document) == []
