"""Native Run 4 authority gates, without a graph session, engine build or model."""
from datetime import datetime
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import api, scheduler, taskgraph

from jiuwenswarm.factory.demo import TASKS
from jiuwenswarm.factory.demo import muse_r11_gate as gate
from jiuwenswarm.factory.contract import load_for_task, read_snapshot
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_manager import LabManager, task_problems
from jiuwenswarm.factory.node_check import NodeChecks, accepted_tool_receipts
from jiuwenswarm.factory.node_contract import from_contract
from jiuwenswarm.factory.node_finalize import draft_final
from test_node_kit_fixtures import RoleReviewer, judge_candidate


TASK = 'muse-2bit-demo-r11'


@pytest.fixture
def store(tmp_path):
    root = tmp_path / 'home'
    checkout = root / 'agent-workspace/work'
    checkout.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
    subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Test', '-c', 'user.email=test@localhost',
                    'commit', '-qm', 'fixture base', '--allow-empty'], check=True)
    task = json.loads((TASKS / f'{TASK}.json').read_text())
    task['source']['pre_integration_commit'] = gate.git(checkout, 'rev-parse', 'HEAD').decode().strip()
    task['plan'] = str(TASKS / f'{TASK}.plan.json')
    path = tmp_path / 'task.json'
    path.write_text(json.dumps(task))
    controller = Controller(root)
    controller.init_task(path)
    yield controller.store
    controller.store.close()


def close_output(checks, node_id, output, refs):
    store = checks.store
    evidence, verdict = judge_candidate(checks, TASK, node_id, {output: {'refs': {'evidence_ids': refs}}})
    publish(store, dict(type='investigate'), evidence, expected_graph_rev=taskgraph.plan_get(store, TASK)['rev'],
            plan_patch=dict(update=[dict(node_id=node_id, state='done', evidence_ids=evidence)]))
    return verdict


def publish(store, action, evidence=(), **extra):
    return api.dispatch(store, TASK, 'evidence.publish', dict(inputs=dict(type='decision',
        expected_rev=store.get_task(TASK)['current_decision_rev'],
        record=dict(action=action, evidence_ids=list(evidence), **extra))))


def finalize(store):
    nodes = from_contract(load_for_task(store.get_task(TASK), TASK))['nodes']
    for node in nodes:
        final = draft_final(node)
        final['verifier']['review'] = True
        result = scheduler.finalize(store, TASK, node['node_id'], final, 'Bind the declared capsules')
        assert result['admitted'], result
    finals = scheduler.recorded_finals(store, TASK)
    assert {record['node_id']: record['digest'] for record in finals} == {
        node['node_id']: node['final_contract'] for node in gate.graph(store, TASK).values()
    }
    assert len(finals) == len(nodes)


@pytest.fixture
def pin_parent(store, tmp_path, monkeypatch):
    task = store.get_task(TASK)
    protocol = gate.policy(task)
    source = gate.checkout(store, task)
    parent = dict(protocol['baseline'], evidence={})
    parent['engine_source'] = dict(
        commit=gate.git(source, 'rev-parse', 'HEAD').decode().strip(),
        tree=gate.git(source, 'rev-parse', 'HEAD^{tree}').decode().strip())
    protocol['baseline']['engine_source'] = parent['engine_source']
    path = tmp_path / 'parent-reference.json'
    raw = gate.profile_bytes(parent)
    path.write_bytes(raw)
    artifact = store.put_artifact(TASK, 'fixture-aqbc-parent', raw, 'application/json', None)
    protocol.update(parent_reference=dict(path=str(path), sha256=artifact['sha256']),
                    source_root=str(source), profile_directory=str(tmp_path / 'profile'))
    monkeypatch.setattr(gate, 'policy', lambda _: protocol)
    observation = store.append_observation(TASK, dict(
        kind='operator_input', source_artifacts=[artifact['artifact_id']],
        values=dict(key='aqbc_parent', path=str(path), sha256=artifact['sha256'], artifact_id=artifact['artifact_id'])))

    def close(checks):
        verdict = close_output(checks, 'pin_inputs', 'pinned_inputs', [observation['obs_id']])
        receipt, = verdict['measurements']
        return receipt['obs_id']

    return close, Path(protocol['profile_directory'])


def test_run4_blocks_candidate_source_edits_before_the_premise(store):
    finalize(store)
    with pytest.raises(ValueError, match='Dispatch dependencies not done: check_seeding_premise'):
        api.dispatch(store, TASK, 'source_workbench.write',
                     dict(inputs={'path': 'candidate.txt', 'text': 'source', 'expected_sha256': None}))
    assert not (gate.checkout(store, store.get_task(TASK)) / 'candidate.txt').exists()


def test_run4_admits_without_profile_and_blocks_every_candidate_path(store, monkeypatch, pin_parent):
    # Run 4 had a fixed target deadline; evaluate the waits as of one hour before it.
    deadline = datetime.fromisoformat(gate.policy(store.get_task(TASK))['target_deadline']).timestamp()
    monkeypatch.setattr(gate, 'time', SimpleNamespace(time=lambda: deadline - 3600))
    finalize(store)
    assert [item['node_id'] for item in scheduler.next_work(store, TASK)['runnable']] == ['pin_inputs']
    for name, args in [('builder.submit', {'request': {}, 'idem_key': 'build', 'node_id': 'build_image'}),
                       ('lab_manager.compose', {'node_id': 'deliver_to_lab'}),
                       ('capped_runner.start', {'recipe': 'r11_cache_lab', 'node_id': 'check_seeding_premise'}),
                       ('lab.submit', {'node_id': 'check_seeding_premise'})]:
        with pytest.raises(ValueError):
            api.dispatch(store, TASK, name, dict(inputs=args))
    checks = NodeChecks(store, reviewer=RoleReviewer())
    close_pin, _ = pin_parent
    pin = close_pin(checks)
    task = store.get_task(TASK)
    checkpoint = task['constraints']['seeding_checkpoint']
    assert gate.external_wait(store, task, checkpoint)[0].startswith('Awaiting operator')

    def premise_check(**candidate):
        result = checks.start(TASK, 'check_seeding_premise', 'cc:engine.build_expert_weight_cache',
                              candidates={'premise': candidate}, step_claim='Check the premise', background=False)
        assert not result['passed']
        return result['reason']
    refs = {'evidence_ids': [pin]}
    assert 'only host-imported' in premise_check(refs=refs, verifier_inputs={'request': {}})
    assert 'operator-imported seeding_trace' in premise_check(refs=refs)


def test_sealed_negative_premise_keeps_build_and_unlinked_stop_closed(store, monkeypatch, pin_parent):
    finalize(store)
    reviewer = RoleReviewer()
    checks = NodeChecks(store, reviewer=reviewer)
    close_pin, profile = pin_parent
    pin = close_pin(checks)
    profile.mkdir()
    (profile / 'trace.mct').write_bytes(b'fixture trace; capsule replay is stubbed')
    task = store.get_task(TASK)
    prescribed = gate.calibration_requests(load_for_task(task, TASK))
    manifest = dict(requests=[
        dict(id=row['id'], cohort='calibration', cache_prompt=False, generated_n=row['n_predict'],
             prompt_sha256=gate.digest(row['rendered_prompt'].encode()),
             **{key: row[key] for key in ('token_ids_sha256',) if key in row})
        for row in prescribed
    ])
    (profile / 'manifest.json').write_bytes(gate.profile_bytes(manifest))
    supplied = [pin, *gate.import_profile(store, task)]
    negative = dict(format=gate.PREMISE_SCHEMA, may_build=False, reason='No held-out cache benefit')

    def replay_fixture(request, _work):
        verifier = request['verifier']
        assert verifier['capability'] == 'check_seeding_premise'
        gate.verifier_call(store, task, task['constraints']['seeding_checkpoint'], request)
        return dict(release=verifier['release'], capability=verifier['capability'], state='succeeded',
                    call='fixture-replay', outputs=dict(done=True, premise=negative, checks=[
                        dict(name='fixture_replay', status='pass', stage='native CC execution')]))

    monkeypatch.setattr(checks, '_call_verifier', replay_fixture)
    verdict = close_output(checks, 'check_seeding_premise', 'premise', supplied)
    nodes = gate.graph(store, TASK)
    sealed, = accepted_tool_receipts(store, TASK, nodes['check_seeding_premise'], 'premise')
    check, result = gate.premise(store, TASK, task['constraints']['seeding_checkpoint'], nodes)
    assert (check['obs_id'], result) == (sealed['obs_id'], negative)
    assert [packet['role'] for packet in reviewer.packets] == ['checker', 'node_verifier'] * 2
    with pytest.raises(ValueError, match='refused candidate work: No held-out cache benefit'):
        taskgraph.dispatch_precondition(store, TASK, 'implement_seeding')
    stop = dict(type='stop_missing_prerequisite', reason='The sealed premise found no headroom.')
    with pytest.raises(ValueError, match='cited sealed result'):
        publish(store, stop, [pin])
    with pytest.raises(ValueError, match='cited sealed result'):
        publish(store, stop, [verdict['obs_id']])
    assert publish(store, stop, [sealed['obs_id']])['action'] == stop


def test_lab_draft_has_same_image_scopes_exact_container_mount_and_receipts(store):
    task = store.get_task(TASK)
    contract = load_for_task(task, TASK)
    manager = LabManager(store, route='mailbox')
    draft = manager.draft_task(TASK, dict(AQBC='engine', AQBCE='engine'),
        dict(engine=dict(kind='container_image', identity=dict(id='candidate')), seeding_profile=dict(
            kind='artifact', identity=dict(artifact_id='test-profile'), transfer='attach')))
    assert not draft['problems']
    spec = draft['lab_task']
    assert {item['name'] for item in spec['deliverables']['files']} == set(gate.EVIDENCE_FILES)
    coverage = {(metric, arm, req) for test in spec['tests'] for metric in test.get('measure', [])
                for arm in test['arms'] for req in test.get('requests', [None])}
    assert coverage == gate.required_measurements(contract)
    spec['arms']['AQBCE']['env'] = dict(gate.policy(task)['profile_env'])
    verified = task_problems(spec, contract, task['constraints']['contract_sha256'])
    assert not verified
    spec['arms']['AQBCE']['env']['LLAMA_EXPERT_CACHE_NATIVE_PROFILE_PATH'] = '/opt/unsafe-other-path'
    assert any('absolute host path' in text for text in task_problems(spec, contract, task['constraints']['contract_sha256']))


def test_pinned_calibration_rejects_short_profile():
    task = json.loads((TASKS / f'{TASK}.json').read_text())
    contract = load_for_task(task, TASK)
    with pytest.raises(ValueError, match='specifies 16 requests, trace contains 2'):
        gate.verify_calibration_binding(contract, {'requests': [{'cohort': 'calibration'}] * 2})


def test_rendered_calibration_compares_each_request(tmp_path, monkeypatch):
    import shutil

    folder = Path('jiuwenswarm/factory/demo/fixtures/prompts')
    target = tmp_path / folder
    target.mkdir(parents=True)
    for filename in ('chat_template.jinja', 'MANIFEST.json'):
        shutil.copy(Path(gate.__file__).with_name('fixtures') / 'prompts' / filename, target / filename)
    monkeypatch.setattr(gate, '__file__', str(tmp_path / 'jiuwenswarm/factory/demo/muse_r11_gate.py'))
    source = target / 'fixture.jsonl'
    prompt = 'Rendered fixture with a trailing newline.\n'
    record = {'id': 'fixture', 'rendered_prompt': prompt, 'n_predict': 32, 'token_ids_sha256': 'a' * 64}
    source.write_text(json.dumps(record) + '\n')
    sha = gate.digest(source.read_bytes())
    spec = dict(repo_path=str(source.relative_to(tmp_path)), size=source.stat().st_size, sha256=sha)
    contract = {'inputs': {'calibration_prompts': spec}}
    row = dict(id='fixture', cohort='calibration', prompt_sha256=gate.digest(prompt.encode()),
               generated_n=32, cache_prompt=False, token_ids_sha256=record['token_ids_sha256'])
    assert gate.verify_calibration_binding(contract, {'requests': [row]}) == sha
    for field, other in [('id', 'other'), ('prompt_sha256', '0' * 64), ('generated_n', 31),
                         ('cache_prompt', True), ('token_ids_sha256', 'b' * 64)]:
        with pytest.raises(ValueError, match='differs|differ'):
            gate.verify_calibration_binding(contract, {'requests': [{**row, field: other}]})


def test_owner_032_preserves_all_other_contract_inputs_and_requirements():
    original = read_snapshot(TASK)
    amended = read_snapshot(TASK + '-amendment-032')
    expected = json.loads(json.dumps(original))
    evidence = amended['extensions']['muse.r11-calibration-amendment']
    expected['version'] = 12
    expected['inputs']['calibration_prompts'] = amended['inputs']['calibration_prompts']
    expected['extensions']['muse.r11-calibration-amendment'] = evidence
    assert amended == expected
    assert evidence['previous_calibration'] == original['inputs']['calibration_prompts']
    assert evidence['previous_contract_sha256'] == gate.digest(original.path.read_bytes())
    rows = gate.calibration_requests(amended)
    assert len(rows) == 2
    assert [gate.digest(row['rendered_prompt'].encode()) for row in rows] == evidence['request_sha256']
