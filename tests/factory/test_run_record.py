"""Stored run provenance, from scheduler history through the lab mailbox."""
import copy
import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from jiuwenswarm.factory import cli, release, scheduler, scheduler_actions
from jiuwenswarm.factory.blobstore import BlobStore
from jiuwenswarm.factory.contract_v2 import schema
from jiuwenswarm.factory.lab_http import RemoteMailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.node_finalize import digest
from jiuwenswarm.factory.store import PersistenceFailed
from jiuwenswarm.factory.taskgraph import seed_plan

from test_lab_manager import lab_task
from test_lab_release import FACTORY, pack, server  # noqa: F401
from test_node_contracts import write_contract
from test_node_finalize import good_final, preliminary_nodes
from test_scheduler_revise import revised_final


@pytest.fixture
def checked(store, tmp_path):
    nodes = preliminary_nodes()
    path = Path(write_contract(tmp_path, nodes))
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    task = store.create_task(dict(task_id='run', objective='Check the gate', contract_id=str(path),
                                  constraints={'contract_sha256': sha}, budget={'max_turns': 8}))
    seed_plan(store, task)
    store.put_artifact('run', 'operator-contract', raw, 'application/json', None)
    turn = scheduler.issue_turn(store, 'run', 'integrate', 1, deadline_s=600)
    invalid = scheduler.finalize(store, 'run', 'integrate', None, 'missing proposal', turn=turn['token'])
    assert not invalid['admitted']
    assert scheduler.finalize(store, 'run', 'integrate', good_final(), 'first final', turn=turn['token'])['admitted']
    scheduler.close_turn(store, 'run', turn['turn_id'], 0)
    evidence = store.append_observation('run', dict(kind='measurement', values={'count': 2}))
    artifact = store.put_artifact('run', 'sample', b'measured', 'text/plain', None)

    def check(passed):
        status = 'pass' if passed else 'fail'
        return store.append_observation('run', dict(kind='node_check', source_artifacts=['sample'], values=dict(
            node_id='integrate', output='change', passed=passed, state='finished', outcome=status,
            refs={'evidence_ids': [evidence['obs_id']]}, verifier=dict(cc='test.build_thing', capability='verify',
                release=sha, stage_reached='native CC execution' if passed else None,
                checks=[dict(name='gate_off', status=status, stage='native CC execution', detail='gate comparison')]))))

    failed = check(False)
    turn = scheduler.issue_turn(store, 'run', 'integrate', 2, deadline_s=600, mode='revise', check_id=failed['obs_id'])
    assert scheduler_actions.revise_final(store, 'run', 'integrate', revised_final(), 'narrow tolerance',
                                          turn=turn['token'])['admitted']
    scheduler.close_turn(store, 'run', turn['turn_id'], 0)
    check(True)
    path.unlink()  # neither export entry point may reload the checked-in contract
    return store, sha, evidence, artifact


def test_record_retains_both_verdicts_and_the_contract_between_them(checked):
    from jiuwenswarm.factory.run_record import run_record
    store, sha, evidence, artifact = checked
    record = run_record(store, 'run')
    assert record['task']['contract']['sha256'] == sha
    assert record['task']['budget'] == {'max_turns': 8}
    assert record['graph']['rev'] == len(record['graph']['history']) == 4
    node = next(n for n in record['nodes'] if n['node_id'] == 'integrate')
    assert node['preliminary_digest'] == digest(preliminary_nodes()['nodes'][0])
    assert [f['digest'] for f in node['finals']] == [digest(good_final()), digest(revised_final())]
    assert node['finals'][1]['rationale'] == 'narrow tolerance' and node['finals'][1]['diff']
    assert node['revisions'][0]['previous_digest'] == node['finals'][0]['digest']
    assert [t['mode'] for t in node['turns']] == ['finalize', 'revise']
    assert [o['outcome'] for o in node['turn_outcomes']] == ['admitted', 'revised']
    assert record['actions'][0]['kind'] == scheduler.REFUSAL_KIND
    failed, passed = node['checks']
    assert node['revisions'][0]['failed_check'] == failed['obs_id']
    assert [(c['passed'], c['outcome']) for c in (failed, passed)] == [(False, 'fail'), (True, 'pass')]
    assert failed['verifier']['release'] == sha and passed['verifier']['capability'] == 'verify'
    assert passed['verifier']['stage_reached'] == 'native CC execution'
    assert failed['verifier']['checks'][0]['status'] == 'fail'
    assert passed['evidence'] == [dict(id=evidence['obs_id'], sha256=release.digest_of(evidence))]
    assert passed['artifacts'] == [dict(id='sample', sha256=artifact['sha256'])]
    assert run_record(store, 'run') == record
    validator = Draft202012Validator(schema('run-record-1.schema.json'))
    validator.check_schema(validator.schema)
    validator.validate(record)
    invalid = copy.deepcopy(record)
    del invalid['nodes'][0]['checks'][0]['passed']
    assert not validator.is_valid(invalid)


def test_incomplete_or_unreadable_inputs_stop_export(checked):
    from jiuwenswarm.factory.run_record import run_record
    store, _, _, artifact = checked
    with pytest.raises(ValueError, match='contract'):
        run_record(store, 't')
    (store.home / artifact['location']).write_bytes(b'changed')
    with pytest.raises(PersistenceFailed, match='integrity'):
        run_record(store, 'run')


def test_cli_writes_the_same_record_and_digest_it_prints(checked, capsys, tmp_path):
    store = checked[0]
    args = ['run-record', 'run', '--home', str(store.home)]
    cli.main(args)
    stdout = capsys.readouterr().out
    result = json.loads(stdout)
    assert result['sha256'] == release.digest_of(result['record'])
    assert result['record']['schema'] == 'factory.run-record/1'
    out = tmp_path / 'record.json'
    cli.main([*args, '--out', str(out)])
    assert json.loads(out.read_bytes()) == result


def test_delivery_contains_the_canonical_run_record(checked, server, tmp_path):
    store = checked[0]
    path = Path(store.get_task('run')['contract_id'])
    path.write_bytes(store.artifact_bytes('run', 'operator-contract'))
    url, served = server
    manager = LabManager(store, RemoteMailbox(url, FACTORY, cache=tmp_path / 'cache'))
    sealed = manager.release('run', pack_files=pack(tmp_path))
    subjects = dict(stock=dict(kind='stock', identity={'name': 'stock'}),
                    cache=dict(kind='artifact', identity={'artifact_id': 'sample'}))
    composed = manager.compose('run', lab_task(subjects), release=sealed['release_digest'])
    manager.send('run', composed['package_id'], 'run-record')
    row, = [b for b in release.blobs(sealed['document']) if b['role'] == 'run-record']
    assert row['media_type'] == 'application/vnd.factory.run-record+json'
    from jiuwenswarm.factory.run_record import run_record
    raw = BlobStore(served / 'blobs').path(row['sha256']).read_bytes()
    record = run_record(store, 'run')
    assert raw == release.canonical(record).encode()
    assert hashlib.sha256(raw).hexdigest() == row['sha256'] == release.digest_of(record)
    assert record['task']['contract'] == sealed['document']['contract']


def host_observation(store, kind, values):
    return scheduler.host_record(store, 'run', kind, values, by='controller', module=__name__, limitations='fixture')


def test_actions_and_integration_are_host_records(checked):
    from jiuwenswarm.factory import parallel
    from jiuwenswarm.factory.run_record import run_record
    store, _, _, artifact = checked
    # Agent notes with a scheduler kind are not host decisions.
    store.append_observation('run', dict(kind='cc_request', values={'why': 'agent note'}))
    check = store.query('run', kinds=['node_check'])['items'][-1]['id']
    request = host_observation(store, 'cc_request', dict(node_id='integrate', kind='fix',
                               evidence_ids=[check], why='fix the check', by='scheduler'))
    host_observation(store, 'cc_request_dispatch', dict(request_id=request['obs_id'], to='cc_factory', returncode=0))
    host_observation(store, 'cc_request_resolved', dict(request_id=request['obs_id'], node_id='integrate', how='fixed'))
    replan = host_observation(store, 'replan_request', dict(node_id='integrate', reason='split node',
                              evidence_ids=[check], by='scheduler'))
    host_observation(store, 'replan_result', dict(request_id=replan['obs_id'], outcome='no_plan'))
    change = dict(node_id='integrate', output='change', check=check, diff_sha256=artifact['sha256'])
    success = host_observation(store, parallel.INTEGRATION_KIND, dict(base='a' * 40, stamp='s1', applied=[change],
                               failed=None, commit='b' * 40, ref='refs/factory/run/integrated',
                               artifact_id='sample', diff_sha256=artifact['sha256']))
    record = run_record(store, 'run')
    assert record['integration'] == success
    assert [a['kind'] for a in record['actions']] == [
        scheduler.REFUSAL_KIND, 'cc_request', 'cc_request_dispatch', 'cc_request_resolved', 'replan_request', 'replan_result']
    conflict = host_observation(store, parallel.INTEGRATION_KIND, dict(base='a' * 40, stamp='s2', applied=[], failed=change))
    assert run_record(store, 'run')['integration'] == conflict


def test_dangling_turn_outcome_is_rejected(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    host_observation(store, scheduler.TURN_END_KIND, dict(turn_id='never-issued', node_id='integrate', attempt=3,
                                                          outcome='interrupted', at=5))
    with pytest.raises(ValueError, match='never-issued'):
        run_record(store, 'run')


def test_dangling_action_request_is_rejected(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    host_observation(store, 'replan_result', dict(request_id='missing-request', outcome='no_plan'))
    with pytest.raises(ValueError, match='missing-request'):
        run_record(store, 'run')


def test_missing_final_revision_receipt_is_rejected(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    # Simulate a damaged database, leaving the graph patch and revised final intact.
    with store._db:
        store._db.execute('DROP TRIGGER observations_delete')
        store._db.execute('DELETE FROM observations WHERE kind=?', (scheduler_actions.REVISION_KIND,))
    with pytest.raises(ValueError, match='revision'):
        run_record(store, 'run')


def test_missing_verifier_release_is_rejected(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    store.append_observation('run', dict(kind='node_check', values=dict(node_id='integrate', output='change',
                             state='finished', outcome='pass', passed=True, verifier={'cc': 'test', 'capability': 'verify'})))
    with pytest.raises(ValueError, match='release'):
        run_record(store, 'run')


def test_schema_validation_runs_before_writing_the_output(checked, tmp_path):
    store = checked[0]
    store.append_observation('run', dict(kind='node_check', values=dict(node_id='integrate', output='change',
                             state='finished', passed='yes', outcome='pass')))
    target = tmp_path / 'record.json'
    with pytest.raises(SystemExit) as exc:
        cli.main(['run-record', 'run', '--home', str(store.home), '--out', str(target)])
    assert exc.value.code == 2 and not target.exists()


def test_check_summary_counts_each_recorded_status(checked):
    from jiuwenswarm.factory.run_record import run_record
    record = run_record(checked[0], 'run')
    node = next(n for n in record['nodes'] if n['node_id'] == 'integrate')
    assert [c['verifier']['summary'] for c in node['checks']] == [{'fail': 1}, {'pass': 1}]


def test_seal_fails_before_storing_contract_under_the_wrong_digest(store):
    from jiuwenswarm.factory.run_record import retain_contract
    from jiuwenswarm.factory.contract import load
    from jiuwenswarm.factory.store import NotFound
    contract = load('star-deepseek-v2')
    sha = '0' * 64
    with pytest.raises(ValueError, match='changed'):
        retain_contract(store, store.get_task('t'), contract, sha)
    with pytest.raises(NotFound):
        store.read_artifact('t', 'release-contract:' + sha)


def test_a_passing_capsule_check_requires_its_verifier_result(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    store.append_observation('run', dict(kind='node_check', values=dict(node_id='integrate', output='change',
                             entry={'verifier': 'test.build_thing.verify'}, state='finished', passed=True,
                             outcome='pass', verifier=None)))
    with pytest.raises(ValueError, match='verifier result'):
        run_record(store, 'run')


def test_contract_credentials_are_never_copied_to_artifacts(store, tmp_path):
    from jiuwenswarm.factory.contract import Contract
    from jiuwenswarm.factory.run_record import retain_contract
    from jiuwenswarm.factory.store import NotFound
    contract = Contract(contract_id='private', env={'password': 'fixture-password'})
    contract.path = tmp_path / 'contract.json'
    data = release.canonical(contract).encode()
    contract.path.write_bytes(data)
    sha = hashlib.sha256(data).hexdigest()
    with pytest.raises(ValueError, match='credential'):
        retain_contract(store, store.get_task('t'), contract, sha)
    with pytest.raises(NotFound):
        store.read_artifact('t', 'release-contract:' + sha)


def test_run_record_role_belongs_only_to_the_run_record_section():
    descriptor = dict(role='run-record', name='run-record.json', media_type='application/vnd.factory.run-record+json',
                      size=1, sha256='a' * 64)
    assert not release.problems_of({'schema': release.SCHEMA, 'run_record': descriptor})
    assert release.problems_of({'schema': release.SCHEMA, 'workload': {'assets': [descriptor]}})


def test_revision_requires_the_actual_failed_check(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    failed = store.query('run', kinds=['node_check'])['items'][0]['id']
    with store._db:
        store._db.execute('DROP TRIGGER observations_delete')
        store._db.execute('DELETE FROM observations WHERE obs_id=?', (failed,))
    with pytest.raises(ValueError, match='missing failed check'):
        run_record(store, 'run')


def test_cli_does_not_initialize_a_missing_store(tmp_path):
    home = tmp_path / 'absent'
    with pytest.raises(SystemExit) as exc:
        cli.main(['run-record', 'run', '--home', str(home)])
    assert exc.value.code == 2 and not home.exists()


def test_evidence_digest_tracks_the_attempt_as_it_was_checked(checked):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    attempt = store.create_attempt('run', dict(attempt_id='build-one', kind='build', idem_key='once',
                                               fingerprint='fixture', request={'node_id': 'build'}))
    store.append_observation('run', dict(kind='node_check', values=dict(node_id='build', output='sources',
                             state='finished', passed=False, outcome='fail', refs={'build_attempt_id': 'build-one'})))
    store.transition_attempt('run', 'build-one', 'running')
    node = next(n for n in run_record(store, 'run')['nodes'] if n['node_id'] == 'build')
    assert node['checks'][0]['evidence'] == [{'id': 'build-one', 'sha256': release.digest_of(attempt)}]


def test_scheduler_gave_up_is_host_history_for_the_affected_node(checked):
    from jiuwenswarm.factory.run_record import run_record

    store = checked[0]
    turn = scheduler.turn_outcomes(store, 'run', 'integrate')[-1]
    failed = store.query('run', kinds=['node_check'])['items'][0]['id']
    limit = dict(node_id='integrate', mode='revise', reason='cap', check_id=failed,
                 generation=dict(final=digest(revised_final()), reopen=None, revision=4,
                                 contract=digest(preliminary_nodes()['nodes'][0])),
                 last_turn_outcome=turn['outcome'], last_turn_record=turn['obs_id'])
    before = release.digest_of(run_record(store, 'run'))
    first = host_observation(store, 'scheduler_gave_up', limit)
    store.append_observation('run', dict(kind='scheduler_gave_up', values=limit))
    second = host_observation(store, 'scheduler_gave_up', dict(limit, reason='budget'))
    record = run_record(store, 'run')
    nodes = {node['node_id']: node for node in record['nodes']}
    assert release.digest_of(record) != before
    assert nodes['integrate']['scheduler_gave_up'] == [first, second]
    assert nodes['build']['scheduler_gave_up'] == []
    del nodes['integrate']['scheduler_gave_up'][0]['reason']
    assert not Draft202012Validator(schema('run-record-1.schema.json')).is_valid(record)


@pytest.mark.parametrize('ref_type,field', [('artifact', 'artifact_ids'), ('evidence', 'evidence_ids')])
def test_failed_check_preserves_unresolved_reference_and_reason(checked, ref_type, field):
    from jiuwenswarm.factory.run_record import run_record
    store = checked[0]
    from jiuwenswarm.factory.node_check import NodeChecks
    task = store.get_task('run')
    Path(task['contract_id']).write_bytes(store.artifact_bytes('run', 'operator-contract'))
    build_node = next(n for n in scheduler._graph(store, 'run')['nodes'] if n['node_id'] == 'build')
    kind = 'source_bundle' if ref_type == 'artifact' else 'evidence'
    observed = NodeChecks(store).host_check(task, build_node, dict(name='sources', kind=kind), {field: ['absent']})
    values = store.read('run', observed['obs_id'])['values']
    assert values['outcome'] == 'fail'
    reason = values['reason']
    build = next(n for n in run_record(store, 'run')['nodes'] if n['node_id'] == 'build')
    check, = build['checks']
    assert check['unresolved'] == [dict(kind=ref_type, id='absent', reason=reason)]
    assert not check['artifacts'] and not check['evidence']
    if ref_type == 'artifact':
        store.put_artifact('run', 'absent', b'published later', 'text/plain', None)
    else:
        store.append_observation('run', dict(kind='measurement', obs_id='absent', values={'later': True}))
    later = next(n for n in run_record(store, 'run')['nodes'] if n['node_id'] == 'build')
    assert later['checks'] == [check]
    store.append_observation('run', dict(kind='node_check', values=dict(values, passed=True, outcome='pass',
                                                                        refs={field: ['still-absent']})))
    with pytest.raises(ValueError, match='Record not found'):
        run_record(store, 'run')


@pytest.mark.parametrize('retain_original', [False, True])
@pytest.mark.parametrize('repin', [False, True])
def test_replan_exports_retired_node_and_its_available_declaration(store, tmp_path, monkeypatch, retain_original, repin):
    from jiuwenswarm.factory.contract import load
    from jiuwenswarm.factory.run_record import retain_contract, run_record
    from jiuwenswarm.factory.taskgraph import operator_revise
    from test_operator_revise import v1, v2, write

    original = v1()
    path = Path(write_contract(tmp_path, original))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    current = load(str(path))
    contract_id = current['contract_id'] if repin else str(path)
    if repin:
        monkeypatch.setattr('jiuwenswarm.factory.contract.CONTRACTS', tmp_path)
        path.rename(tmp_path / (contract_id + '.json'))
        current = load(contract_id)
    task = store.create_task(dict(task_id='replan', objective='replace port', contract_id=contract_id,
                                  constraints={'contract_sha256': sha} if repin else {}))
    seed_plan(store, task)
    if retain_original:
        retain_contract(store, task, current, sha)
    revised = tmp_path / 'replacement.json' if repin else path
    revised.write_bytes(current.path.read_bytes())
    write(revised, v2())
    assert operator_revise(store, 'replan', 'move port to lab', contract_revision='replacement' if repin else None)['applied']
    retain_contract(store, store.get_task('replan'), load(str(revised)), hashlib.sha256(revised.read_bytes()).hexdigest())
    revised.unlink()
    if repin:
        current.path.unlink()
    record = run_record(store, 'replan')
    port = next(n for n in record['nodes'] if n['node_id'] == 'port')
    assert port['state'] == 'cancelled' and not port['finals']
    assert port['retired_declaration'] == (original['nodes'][1] if retain_original else None)


def test_pause_resume_and_task_decisions_change_release_identity(checked):
    from jiuwenswarm.factory import run_pause
    from jiuwenswarm.factory.run_record import run_record
    store, _, evidence, _ = checked
    before = run_record(store, 'run')
    pause = run_pause.pause(store, 'run', 'inspect the gate')
    paused = run_record(store, 'run')
    resume = run_pause.resume(store, 'run', 'gate inspected')
    resumed = run_record(store, 'run')
    decision = store.advance_decision('run', 0, dict(hypothesis='gate is ready', evidence_ids=[evidence['obs_id']]))
    decided = run_record(store, 'run')
    assert len({release.digest_of(r) for r in (before, paused, resumed, decided)}) == 4
    assert decided['pause_history'] == [pause, resume]
    assert decided['decisions'] == [store.read('run', decision['decision_id'])]
    assert decided == run_record(store, 'run')
