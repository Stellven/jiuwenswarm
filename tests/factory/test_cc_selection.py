"""Request-scoped selection of a real, existing CCv2 capsule."""
import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import CCError, Host, load
from jiuwenswarm.factory import (
    cc_factory, cc_qualification as qualification, cc_selection, node_contract, scheduler, scheduler_actions,
)
from jiuwenswarm.factory.node_worker import actor_catalog
from jiuwenswarm.factory.store import NotFound, ScopeDenied, Store
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan
from test_cc_qualification import pair_v2

CC = 'engine.strata_prefill_chunk'
POLICY = 'chunk-policy'
UNIT = 'profile-single-change-v2'
SOURCE = Path(qualification.__file__).with_name('ccs') / 'strata_prefill_chunk'


@pytest.fixture
def intake(tmp_path):
    with Store(tmp_path / 'factory') as store:
        host = Host(store.home / 'ccstore', session_grants=[])
        original = host.prepare(SOURCE)
        # Exercise the revision path with the existing package's unchanged behavior.
        # The copy and its version bump exist only in this test workspace.
        candidate = tmp_path / 'candidate'
        shutil.copytree(SOURCE, candidate)
        manifest = candidate / 'cc.yaml'
        declaration = yaml.safe_load(manifest.read_text())
        prefix, patch = declaration['version'].rsplit('.', 1)
        declaration['version'] = f'{prefix}.{int(patch) + 1}'
        manifest.write_text(yaml.safe_dump(declaration, sort_keys=False))
        release = host.prepare(candidate)
        policy = dict(id=POLICY, release=release, capabilities=['apply'],
                      required_units=[UNIT], allowed_effects=['process.exec'])
        store.create_task(dict(task_id='task', objective='Select an existing capsule',
                               constraints={'cc_qualification': {'policies': [policy]}}))
        yield store, original, release


def request(store, original, target=CC, version=None, capability=None):
    if version is None:
        version = Host(store.home / 'ccstore').release(original)[0]['version']
    return scheduler.host_record(
        store, 'task', 'cc_request',
        dict(kind='revise', target={'cc': target}, target_release=original, target_version=version,
             capability=capability),
        by='scheduler', module='scheduler_actions', limitations='Test scheduler request')['obs_id']


def verify(store, release, chunk=1024):
    evidence = store.append_observation('task', dict(kind='profile_pair', values=pair_v2(chunk)))
    return qualification.verify_unit(store, 'task', release, UNIT, evidence['obs_id'])['observation_id']


def test_command_registers_existing_capsule_and_resolves_exact_bytes(intake):
    store, original, release = intake
    request_id = request(store, original)
    verification = verify(store, release)
    assert cc_selection.resolve(store, 'task', request_id) is None
    process = subprocess.run(
        [sys.executable, '-m', 'jiuwenswarm.factory.cc_selection', str(store.home), POLICY, verification],
        input=json.dumps(dict(task_id='task', request_id=request_id, target={'cc': 'ignored'})),
        text=True, capture_output=True, check=True)
    with Store(store.home) as reader:
        selected = cc_selection.resolve(reader, 'task', request_id)
        assert selected == json.loads(process.stdout)
        assert cc_selection.register(reader, 'task', request_id, POLICY, [verification]) == selected
        assert selected['capabilities'] == ['apply']
        assert selected['qualification']['runtime_qualified'] is False
        assert not reader.get_task('task')['allowed_effects']
        declaration, bundle = Host(reader.home / 'ccstore').release(release)
        assert (selected['cc'], selected['version'], selected['release']) == (CC, declaration['version'], release)
        assert declaration['id'] == CC
        assert Path(selected['folder']) == bundle
        source_version = load(SOURCE / 'cc.yaml')['version']
        assert Host(reader.home / 'ccstore').release(original)[0]['version'] == source_version
        assert declaration['version'] != source_version
        assert reader._db.execute('SELECT count(*) FROM attempts').fetchone()[0] == 0


def test_wrong_request_and_failed_qualification_do_not_register(intake):
    store, original, release = intake
    passing = verify(store, release)
    failing = verify(store, release, chunk=256)
    wrong = request(store, original, target='test.unrelated')
    with pytest.raises(ValueError, match='targets test.unrelated'):
        cc_selection.register(store, 'task', wrong, POLICY, [passing])
    candidate_version = Host(store.home / 'ccstore').release(release)[0]['version']
    same_version = request(store, original, version=candidate_version)
    with pytest.raises(ValueError, match='new version and release'):
        cc_selection.register(store, 'task', same_version, POLICY, [passing])
    wrong_capability = request(store, original, capability=f'{CC}.coverage')
    with pytest.raises(ValueError, match='requested capability coverage is outside'):
        cc_selection.register(store, 'task', wrong_capability, POLICY, [passing])
    missing_bare = request(store, original, capability='absent_operation')
    with pytest.raises(ValueError, match='requested capability absent_operation is outside'):
        cc_selection.register(store, 'task', missing_bare, POLICY, [passing])
    assert cc_selection.resolve(store, 'task', missing_bare) is None
    valid = request(store, original)
    with pytest.raises(ValueError, match='Required verification units not passed'):
        cc_selection.register(store, 'task', valid, POLICY, [failing])
    assert all(cc_selection.resolve(store, 'task', rid) is None
               for rid in (wrong, same_version, wrong_capability, valid))


def test_selection_rejects_agent_registration_cross_task_and_changed_checker(intake, monkeypatch):
    store, original, release = intake
    verification = verify(store, release)
    request_id = request(store, original)
    scoped = store.scoped('task')
    forged = scoped.append_observation('task', dict(kind='cc_request', values={'target': {'cc': CC}}))
    with pytest.raises(ValueError, match='host capsule request'):
        cc_selection.register(store, 'task', forged['obs_id'], POLICY, [verification])
    with pytest.raises(ScopeDenied, match='reserved'):
        scoped.append_observation('task', dict(obs_id=f'cc-registration:{request_id}', kind=cc_selection.KIND))
    with pytest.raises(TypeError, match='trusted Factory store'):
        cc_selection.register(scoped, 'task', request_id, POLICY, [verification])
    selected = cc_selection.register(store, 'task', request_id, POLICY, [verification])
    store.create_task(dict(task_id='other', objective='Another task'))
    with pytest.raises(NotFound):
        cc_selection.resolve(store, 'other', request_id)
    later = verify(store, release, chunk=512)
    with pytest.raises(ValueError, match='already pins another qualification'):
        cc_selection.register(store, 'task', request_id, POLICY, [later])
    assert cc_selection.resolve(store, 'task', request_id) == selected
    original_hash = qualification._file
    monkeypatch.setattr(qualification, '_file', lambda path:
        '0' * 64 if Path(path).name == 'strata_prefill.py' else original_hash(path))
    with pytest.raises(ValueError, match='stale'):
        cc_selection.resolve(store, 'task', request_id)


def test_provider_registration_requires_qa_resolved_operation(intake):
    from jiuwenswarm.factory import rsi_cc_requests
    store, _, release = intake
    capability = 'Apply the appropriate behavioral change'
    proposal = scheduler.host_record(store, 'task', rsi_cc_requests.KIND,
        dict(mode='new', cc=CC, node_id='inspect', capability=capability, rsi_resolution_operation='coverage'),
        **rsi_cc_requests.ORIGIN, limitations='QA resolved the required operation')['obs_id']
    request_id = scheduler.host_record(store, 'task', 'cc_request', dict(
        kind='new', target={'cc': CC}, node_id='inspect', capability=capability,
        rsi_proposal_id=proposal, evidence_ids=[proposal]), by='scheduler', module=scheduler_actions.MODULE,
        limitations='Test admitted RSI request')['obs_id']
    with pytest.raises(ValueError, match='QA-resolved operation coverage'):
        cc_selection.register(store, 'task', request_id, POLICY, [verify(store, release)])
    assert cc_selection.resolve(store, 'task', request_id) is None


def test_selection_refuses_tampered_sealed_bundle(intake):
    store, original, release = intake
    request_id = request(store, original)
    selected = cc_selection.register(store, 'task', request_id, POLICY, [verify(store, release)])
    (Path(selected['folder']) / 'CHECKER.md').write_text('Tampered checker')
    with pytest.raises(CCError) as error:
        cc_selection.resolve(store, 'task', request_id)
    assert error.value.code == 'DIGEST_MISMATCH'


def test_late_registration_stays_expired_on_each_poll(intake):
    store, original, release = intake
    now = time.time()
    request_id = scheduler.host_record(
        store, 'task', 'cc_request',
        dict(kind='revise', target={'cc': CC}, target_release=original, node_id='inspect',
             at=now - 2, deadline=now - 1),
        by='scheduler', module='scheduler_actions', limitations='Test scheduler request')['obs_id']
    cc_selection.register(store, 'task', request_id, POLICY, [verify(store, release)])

    assert scheduler_actions.poll_cc_requests(store, 'task') == []
    assert scheduler_actions.poll_cc_requests(store, 'task') == []
    assert [row['obs_id'] for row in scheduler_actions.open_cc_requests(store, 'task')] == [request_id]
    assert not scheduler_actions.selected_capsules(store, 'task', 'inspect')
    expired = scheduler._host_records(store, 'task', 'cc_request_expired')
    assert [value['request_id'] for _, value, _ in expired] == [request_id]


def test_wait_uses_committed_registration_time_even_when_polling_late(intake, monkeypatch):
    store, original, release = intake
    now = time.time()
    request_id = scheduler.host_record(
        store, 'task', 'cc_request',
        dict(kind='revise', target={'cc': CC}, target_release=original, node_id='inspect', at=now, deadline=now + 60),
        by='scheduler', module='scheduler_actions', limitations='Test scheduler request')['obs_id']
    claim = cc_factory.claim_rsi_wait(store, 'task', request_id, 'rsi', 'session-1', 30)
    cc_selection.register(store, 'task', request_id, POLICY, [verify(store, release)])
    monkeypatch.setattr(time, 'time', lambda: claim['deadline'] + 1)
    resolved, = scheduler_actions.poll_cc_requests(store, 'task')
    assert resolved['request_id'] == request_id
    assert cc_factory.rsi_wait(store, 'task', request_id)['status'] == 'finished'


def test_scheduler_request_holds_then_resolves_factory_registration(intake, monkeypatch, tmp_path):
    store, _, release = intake
    contract = json.loads((SOURCE.parents[1] / 'contracts' / 'star-deepseek-v2.json').read_text())
    inspect = dict(node_id='inspect', kind='inspect', objective='Inspect the profile change', hands_to='deliver',
                   stage='preliminary',
                   outputs=[dict(name='result', kind='evidence', criteria=['Only the chunk setting changes.'])],
                   ccs=[dict(cc=CC, outputs=['result'], checker={'tools': []})], verifier={'review': True})
    deliver = dict(node_id='deliver', kind='deliver', objective='Hand the candidate to the lab', hands_to='lab_manager',
                   predecessors=['inspect'], outputs=[dict(name='lab', kind='lab_request')],
                   ccs=[dict(cc='factory.lab_manager', outputs=['lab'], checker={'tools': []})],
                   verifier={'review': False})
    contract['extensions'][node_contract.EXTENSION] = dict(format='factory.node-contracts/2', nodes=[inspect, deliver])
    contract_file = tmp_path / 'contract.json'
    contract_file.write_text(json.dumps(contract))
    task_id, node_id = 'scheduled', 'inspect'
    store.create_task(dict(task_id=task_id, objective=inspect['objective'], contract_id=str(contract_file),
                           allowed_effects=['process.exec'], constraints=store.get_task('task')['constraints']))
    task = store.get_task(task_id)
    seed_plan(store, task)
    baseline = pair_v2()['baseline_profile']
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[2]))
    host = Host(store.home / 'ccstore', session_grants=['process.exec'])
    applied = host.call(release, 'apply', {'base_profile': baseline, 'chunk_tokens': 1024})
    assert applied['state'] == 'succeeded', applied
    evidence = store.append_observation(task_id, dict(kind='profile_pair', values=dict(
        baseline_profile=baseline, candidate_profile=applied['outputs']['profile'])))
    verification = qualification.verify_unit(store, task_id, release, UNIT, evidence['obs_id'])['observation_id']
    command = [sys.executable, '-m', 'jiuwenswarm.factory.cc_selection', str(store.home), POLICY, verification]
    monkeypatch.setenv('FACTORY_CC_FACTORY', shlex.join(command))
    sent = scheduler_actions.request_cc(store, task_id, node_id, dict(
        kind='revise', target={'cc': CC}, capability='apply', evidence_ids=[verification],
        why='Use the independently verified prefill chunk setting'))
    assert sent['admitted'] and sent['sent']['returncode'] == 0, sent
    request_id = sent['request_id']
    held = next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    assert held['hold'].endswith(request_id)
    selected = cc_selection.resolve(store, task_id, request_id)
    assert selected['release'] == release
    resolved, = scheduler_actions.poll_cc_requests(store, task_id)
    assert resolved['request_id'] == request_id
    assert resolved['selected']['registration'] == selected['registration']
    from jiuwenswarm.factory.scheduler_brief import _registration_scope
    scope = _registration_scope(store, task_id, resolved['selected'])
    assert scope['runtime_qualified'] is False
    assert scope['verification_ids'] == [verification]
    with pytest.raises(ValueError, match='differs from the trusted registration'):
        _registration_scope(store, task_id, dict(resolved['selected'], capabilities=['coverage']))
    assert resolved['selected']['release'] == release
    assert not scheduler_actions.open_cc_requests(store, task_id)
    resumed = next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    assert not resumed.get('hold')

    preliminary = scheduler.preliminary_for(task, resumed, node_contract.for_task(task))
    final = dict(preliminary, stage='final', work={'capability': f'{CC}.apply'})
    admitted = scheduler.finalize(store, task_id, node_id, final, 'Bind the qualified capsule')
    assert admitted['admitted'], admitted
    node = next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    binding = scheduler.bind_dispatch(store, task_id, node)
    assert binding['final_digest'] == admitted['digest']
    assert binding['releases'][CC]['release'] == release
    assert scheduler.actor_kits(store, binding)[CC]['capabilities'] == ['apply']
    host = Host(store.home / 'ccstore')
    assert 'coverage' in host.describe(release)['capabilities']

    scheduler.host_record(store, task_id, cc_factory.STAGE,
                          dict(stage='cc_defect', status='completed', details={'release': release}),
                          **cc_factory.PROVENANCE, limitations='Fixture defect in the frozen release')
    assert CC not in scheduler.selected_catalog(store, task_id, node_id)
    assert scheduler.actor_kits(store, binding)[CC]['capabilities'] == ['apply']
    actor = actor_catalog([SOURCE.parent], store.home / 'ccstore', ['process.exec'], tmp_path,
                          store.home, task_id, node_id)
    assert list(actor.host.describe(release)['capabilities']) == ['apply']


def test_qualified_operator_request_policy_is_immutable_and_scoped(intake):
    store, original, release = intake
    first = request(store, original)
    second = request(store, original)
    with pytest.raises(TypeError, match='trusted'):
        cc_selection.admit_policy(store.scoped('task'), 'task', first, release, ['apply'], [UNIT], [])
    with pytest.raises(ValueError, match='exceeds task effects'):
        cc_selection.admit_policy(store, 'task', first, release, ['apply'], [UNIT], ['process.exec'])
    pinned = cc_selection.admit_policy(store, 'task', first, release, ['apply'], [UNIT], [])
    assert cc_selection.admit_policy(store, 'task', first, release, ['apply'], [UNIT], []) == pinned
    with pytest.raises(ValueError, match='different operator'):
        cc_selection.admit_policy(store, 'task', first, release, ['apply'], ['new-unit'], [])
    verification = verify(store, release)
    with pytest.raises(ValueError, match='different request'):
        cc_selection.register(store, 'task', second, pinned, [verification])
    with pytest.raises(ValueError, match='exceeds policy'):
        cc_selection.register(store, 'task', first, pinned, [verification])


def test_inspector_registration_rechecks_real_bytes(tmp_path):
    import hashlib
    from jiuwenswarm.factory.release import engine_section
    from test_lab_release import EXECUTABLE, oci_layout
    home = tmp_path / 'home'
    task, node = 'inspect-task', 'inspect'
    caps = ['measure_executable']
    units = ['executable-measurement-v1']
    effects = ['process.exec', 'workspace.read']
    with Store(home) as store:
        store.create_task(dict(task_id=task, objective='Measure executable', allowed_effects=effects))
        layout = oci_layout(home / 'agent-workspace' / 'image')
        pin = dict(path='/opt/llamacpp/llama-server', sha256=hashlib.sha256(EXECUTABLE).hexdigest())
        engine, _ = engine_section(layout, 'linux/arm64', executable=pin)
        store.put_artifact(task, 'args', json.dumps(dict(engine=dict(oci_layout=str(layout),
            platform='linux/arm64', executable=pin))).encode(), 'application/json', None)
        provenance = store.append_observation(task, dict(kind='operator_input', host_run={'by': 'operator'},
            values=dict(node_id=node, provenance=dict(image=engine)), source_artifacts=['args']))
        evidence = store.append_observation(task, dict(values=dict(node_id=node,
            provenance_id=provenance['obs_id'], release_args_id='args')))
        req = scheduler.host_record(store, task, 'cc_request', dict(node_id=node, kind='new',
            target={'cc':'factory.engine_inspector'}, capability='measure_executable'),
            by='scheduler', module='scheduler_actions', limitations='Unit test')['obs_id']
        host = Host(home / 'ccstore')
        release = host.prepare(qualification.MEASURE_DIR)
        policy = cc_selection.admit_policy(store, task, req, release, caps, units, effects)
        verification = qualification.verify_unit(store, task, release, units[0], evidence['obs_id'])
        assert verification['verification']['observed']['sha256'] == pin['sha256']
        registered = cc_selection.register(store, task, req, policy, [verification['observation_id']])
        assert cc_selection.resolve(store, task, req) == registered
        blob = layout / 'blobs' / 'sha256' / engine['layers'][0]['digest'][7:]
        data = blob.read_bytes()
        blob.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
        with pytest.raises(ValueError, match='independent check'):
            cc_selection.resolve(store, task, req)
        candidate = tmp_path / 'altered'
        shutil.copytree(qualification.MEASURE_DIR, candidate)
        (candidate / 'measure.py').write_text('raise AssertionError("untrusted release must never run")')
        with pytest.raises(ValueError, match='shipped inspector'):
            qualification.inspect_package(store, host.prepare(candidate))
