"""Native bounded CC Factory fixtures using explicit in-process role substitutes."""
import asyncio
import copy
import hashlib
import json
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import cc_factory, cc_selection, node_contract, scheduler_actions
from jiuwenswarm.factory.scheduler import host_record
from jiuwenswarm.factory.store import NotFound, Store
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan


CC = 'fixture.token_accounting'
TARGET = 'serving.token_accounting'
ARGUMENT = {'get': ['tokens']}
CORRECT = {'max': [ARGUMENT, {'value': 0}]}
SHARD = {'floor_div': [ARGUMENT, {'get': ['shard_size']}]}
OPERATIONS = {'reserve': 'Clamp reservation at zero', 'shards': 'Count complete shards'}


def case(name, operation, tokens, expected, **arguments):
    return dict(id=name, operation=operation, argument=dict(tokens=tokens, **arguments), expected=expected)


@pytest.fixture
def intake(tmp_path):
    upstream = tmp_path / 'upstream'
    upstream.mkdir()
    source = b'def reserve_tokens(tokens):\n    return max(tokens, 0)\n'
    (upstream / 'account.py').write_bytes(source)
    git = ['git', '-C', str(upstream)]
    for args in [['init', '-q'], ['add', 'account.py'],
                 ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                  'commit', '-qm', 'fixture']]:
        subprocess.run(git + args, check=True)
    rev = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    # Dirty worktree bytes cannot replace the pinned source blob.
    (upstream / 'account.py').write_text('dirty working copy')
    return dict(source=dict(kind='repository', locator='https://example.invalid/accounting',
        local_path=str(upstream), revision=rev, license='MIT', reuse_approved=True,
        file='account.py', sha256=hashlib.sha256(source).hexdigest()),
        targets=[dict(target=TARGET, cc=CC, scope='mapped', version='1.0.0', symbol='reserve_tokens',
            changes='Account for reserved tokens', preserves='Preserve nonnegative capacities',
            stock_fixture='Object argument contains tokens and optionally shard_size. Return one integer.',
            operations=OPERATIONS, reference_programs={'reserve': CORRECT, 'shards': SHARD},
            training=[case('reserve-train', 'reserve', 3, 3),
                      case('shards-train', 'shards', 14, 2, shard_size=5)],
            held_out=[case('reserve-held', 'reserve', 19, 19),
                      case('shards-held', 'shards', 47, 6, shard_size=7)])])


def test_repository_excerpt_binds_large_blob_and_exact_lines(intake, tmp_path):
    source = intake['source']
    upstream = source['local_path']
    git = ['git', '-C', upstream]
    target = b'def reserve_tokens(tokens):\r\n    return max(tokens, 0)\r\n'
    large = b'# never supplied to author\n' + target + b'# padding\n' * 8000
    source_file = tmp_path / 'upstream' / source['file']
    source_file.write_bytes(large)
    subprocess.run(git + ['-c', 'core.autocrlf=false', 'add', source['file']], check=True)
    subprocess.run(git + ['-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid',
                          'commit', '-qm', 'large source'], check=True)
    source['revision'] = subprocess.check_output(git + ['rev-parse', 'HEAD'], text=True).strip()
    source['sha256'] = hashlib.sha256(large).hexdigest()
    source_file.write_bytes(b'# dirty worktree bytes\n')

    with pytest.raises(ValueError, match='small pinned source blob'):
        cc_factory._source(source, time.time() + 10)
    source['excerpt'] = {'first_line': 2, 'last_line': 3}
    calls = []
    with Store(tmp_path / 'store') as store:
        create_task(store)
        result = cc_factory.run(store, 'task', intake, runner=role_runner(calls=calls))
    assert result['outcome'] == 'experimental_admitted'
    provenance = result['candidates'][0]['source']
    assert provenance['sha256'] == hashlib.sha256(large).hexdigest()
    expected_excerpt = {**source['excerpt'], 'sha256': hashlib.sha256(target).hexdigest()}
    assert provenance['excerpt'] == expected_excerpt
    assert calls[1][2]['source_text'] == target.decode()
    assert calls[2][2]['references']['excerpt'] == expected_excerpt

    with pytest.raises(ValueError, match='Pinned source bytes differ'):
        cc_factory._source(dict(source, sha256=hashlib.sha256(target).hexdigest()), time.time() + 10)
    with pytest.raises(ValueError, match='exceeds the pinned blob'):
        cc_factory._source(dict(source, excerpt={'first_line': 2, 'last_line': 9000}), time.time() + 10)
    with pytest.raises(ValueError, match='exceed the intake limit'):
        cc_factory._source(dict(source, excerpt={'first_line': 2, 'last_line': 5000}), time.time() + 10)


@pytest.mark.parametrize(('kind', 'excerpt'), [
    ('paper', {'first_line': 1, 'last_line': 2}),
    ('repository', {'first_line': 2, 'last_line': 1}),
    ('repository', {'first_line': True, 'last_line': 2}),
    ('repository', {'first_line': 0, 'last_line': 2}),
    ('repository', {'first_line': 1, 'last_line': 2, 'sha256': 'caller-supplied'}),
])
def test_repository_excerpt_rejects_invalid_ranges(intake, kind, excerpt):
    with pytest.raises(ValueError):
        cc_factory._source(dict(intake['source'], kind=kind, excerpt=excerpt), time.time() + 10)


def create_task(store, contract=None, **factory):
    config = dict(component_map=[TARGET], max_seconds=60, **factory)
    kwargs = {'contract_id': str(contract)} if contract else {}
    store.create_task(dict(task_id='task', objective='Account for tokens',
                          constraints={'cc_factory': config}, allowed_effects=['process.exec'], **kwargs))


def role_runner(*, reserve=CORRECT, builder_reserve=None, calls=None):
    async def run(role, session_id, payload, timeout):
        if calls is not None:
            calls.append((role, session_id, copy.deepcopy(payload), timeout))
        if role == 'checker_author':
            assert 'skill' not in payload and 'source_text' not in payload and 'held_out' not in payload
            return dict(rules='Compare exact canonical JSON with the independently reproduced expected value.',
                        faults=[dict(case=row['id'], wrong_output=-100, reason='Wrong count')
                                for row in payload['training']])
        if role == 'actor_author':
            assert 'checker' not in payload and 'held_out' not in payload
            return dict(skill='Count completed shards by floor division. Clamp reservation at zero.',
                        operations=OPERATIONS, tools={'reserve': reserve, 'shards': SHARD})
        assert role == 'qualifier'
        assert set(payload) == {'skill', 'operations', 'references', 'fixture', 'expression_interface', 'instruction'}
        return dict(programs={'reserve': reserve if builder_reserve is None else builder_reserve, 'shards': SHARD})
    return run


def request(store, previous=None, *, deadline=None):
    return host_record(store, 'task', 'cc_request', dict(kind='fix' if previous else 'new', target={'cc': CC},
        target_release=previous, target_version='1.0.0' if previous else None, capability='reserve',
        node_id='assembly', at=time.time(), deadline=deadline if deadline is not None else time.time() + 60),
        by='scheduler', module=scheduler_actions.MODULE,
        limitations='Native fixture scheduler request')['obs_id']


@pytest.mark.skipif(not hasattr(os, 'mkfifo'), reason='FIFO creation requires POSIX')
def test_file_intake_rejects_fifo_and_symlink_to_fifo(intake, tmp_path):
    fifo = tmp_path / 'fifo'
    alias = tmp_path / 'alias'
    os.mkfifo(fifo)
    alias.symlink_to(fifo)
    source = dict(intake['source'], kind='paper', revision='10.1000/fixture', local_path=str(alias))
    subprocess.run([sys.executable, '-c', '''
import json
import sys
import time
from jiuwenswarm.factory import cc_factory

reads = [(cc_factory._read_intake, (sys.argv[1],)),
         (cc_factory._source, (json.loads(sys.argv[2]), time.time() + 10))]
for read, args in reads:
    try:
        read(*args)
    except ValueError as error:
        assert 'regular file' in str(error), error
    else:
        raise AssertionError('The nonregular input was accepted')
''', str(fifo), json.dumps(source)], check=True, timeout=10)


def test_repository_intake_disables_fetch_and_remote_transports(intake, monkeypatch):
    check_output = subprocess.check_output
    git_environments = []

    def read(command, **kwargs):
        git_environments.append(kwargs['env'])
        return check_output(command, **kwargs)

    monkeypatch.setattr(subprocess, 'check_output', read)
    _, source = cc_factory._source(intake['source'], time.time() + 10)
    assert 'def reserve_tokens' in source
    assert git_environments and all(env['GIT_NO_LAZY_FETCH'] == '1' and env['GIT_ALLOW_PROTOCOL'] == ''
                                    for env in git_environments)


def test_deeply_nested_intake_returns_validation_error(tmp_path):
    path = tmp_path / 'nested.json'
    data = [{'label': '\\"' + '[' * cc_factory.MAX_INTAKE_NESTING}]
    path.write_bytes(json.dumps(data).encode('utf-16'))
    assert cc_factory._read_intake(path) == data

    depth = cc_factory.MAX_INTAKE_NESTING + 1
    path.write_text('[' * depth + '0' + ']' * depth)
    with pytest.raises(ValueError, match='nesting exceeds'):
        cc_factory._read_intake(path)


def test_enrolled_intake_rejects_ambiguous_fixture_member(intake, tmp_path):
    path = tmp_path / 'intake.json'
    raw = json.dumps(intake).replace('"expected": 3', '"expected": 3.0, "expected": 3', 1).encode()
    path.write_bytes(raw)
    with pytest.raises(ValueError, match='Duplicate JSON member: expected'):
        cc_factory._read_intake(path, hashlib.sha256(raw).hexdigest())


def test_batch_admits_qualified_release_and_records_unmapped_target(intake, tmp_path):
    unmapped = dict(intake['targets'][0], target='serving.unmapped', cc='fixture.unmapped')
    intake['targets'].append(unmapped)
    calls = []
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        result = cc_factory.run(store, 'task', intake, runner=role_runner(calls=calls))
        assert result['outcome'] == 'experimental_admitted', result
        admitted, proposed = result['candidates']
        assert proposed['status'] == 'atlas_proposal' and proposed['release'] is None
        assert admitted['status'] == 'experimental' and admitted['registration_id'] is None
        proof = store.read('task', admitted['qualification_id'])['values']
        assert len({call[1] for call in calls}) == 3
        assert [call[0] for call in calls] == ['checker_author', 'actor_author', 'qualifier']
        assert {check['suite'] for check in proof['checks']} == {
            'training', 'held_out', 'tool_training', 'tool_held_out', 'planted_fault'}
        assert all(check['passed'] for check in proof['checks'])
        transfer = admitted['actor_kit_transfer']
        assert transfer['source_only_comparison'] == 'not_run'
        assert transfer['helper_expressions_supplied_to_builder'] is False
        assert transfer['operations']['reserve'] == dict(
            fresh_builder={'passed': 1, 'total': 1}, sealed_helper={'passed': 1, 'total': 1},
            behavioral_mutants={'passed': 0, 'total': 0}, helper_expression_match=True)
        _, bundle = Host(store.home / 'ccstore').release(admitted['release'])
        assert '19' not in (bundle / 'TRAINING.json').read_text()
        assert not (bundle / 'PROGRAMS.json').exists()


def test_failed_held_out_cannot_register_and_good_new_creates_exact_pin(intake, tmp_path, monkeypatch):
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        failed_request = request(store)
        broken = {'value': 3}
        failed = cc_factory.run(store, 'task', intake, failed_request, runner=role_runner(builder_reserve=broken))
        assert failed['outcome'] == 'capability_gap_unfilled', failed
        assert cc_selection.resolve(store, 'task', failed_request) is None
        candidate = failed['candidates'][0]
        proof = store.read('task', candidate['qualification_id'])['values']
        assert any(check['case'] == 'reserve-held' and not check['passed'] for check in proof['checks'])
        reserve = candidate['actor_kit_transfer']['operations']['reserve']
        assert reserve['fresh_builder'] == {'passed': 0, 'total': 1}
        assert reserve['sealed_helper'] == {'passed': 1, 'total': 1}
        assert not reserve['helper_expression_match']
        good_request = request(store)
        alternative = {'add': [CORRECT, {'value': 0}]}
        good = cc_factory.run(store, 'task', intake, good_request, runner=role_runner(builder_reserve=alternative))
        assert good['outcome'] == 'experimental_admitted', good
        registered = cc_selection.resolve(store, 'task', good_request)
        admitted = good['candidates'][0]
        assert registered['release'] == admitted['release']
        reserve = admitted['actor_kit_transfer']['operations']['reserve']
        assert reserve['fresh_builder'] == reserve['sealed_helper'] == {'passed': 1, 'total': 1}
        assert not reserve['helper_expression_match']
        from jiuwenswarm.factory import scheduler_brief
        scope = scheduler_brief._registration_scope(store, 'task', registered)
        assert scope['actor_kit_transfer'] == admitted['actor_kit_transfer']
        read = store.read

        def missing_proof(task_id, record_id):
            if record_id == admitted['qualification_id']:
                raise NotFound('Fixture qualification is unavailable')
            return read(task_id, record_id)

        with monkeypatch.context() as patch:
            patch.setattr(store, 'read', missing_proof)
            unavailable = scheduler_brief._registration_scope(store, 'task', registered)
            assert unavailable['actor_kit_transfer_unavailable'] is True
            assert unavailable['runtime_qualified'] is False
        calls = store.home / 'ccstore' / 'calls.sqlite'
        backup = calls.with_suffix('.retained')
        calls.rename(backup)
        try:
            unavailable = scheduler_brief._registration_scope(store, 'task', registered)
            assert unavailable['actor_kit_transfer_unavailable'] is True
            assert not calls.exists()
        finally:
            backup.rename(calls)
        with pytest.raises(ValueError, match='another release'):
            cc_factory.actor_kit_transfer_evidence(store, 'task', admitted['qualification_id'], 'a' * 64)
        assert registered['qualification']['status'] == 'experimental'
        assert cc_factory.run(store, 'task', intake, good_request, runner=role_runner()) == good
        with pytest.raises(ValueError, match='atomic Factory result'):
            cc_selection.register(store, 'task', failed_request, cc_factory.POLICY,
                                  [good['candidates'][0]['qualification_id']])

        cert = store.read('task', good['candidates'][0]['qualification_id'])['values']
        host = Host(store.home / 'ccstore')
        key = cert['native_calls']['actor_tools']['reserve-held']
        receipt = host.status(key)
        receipt['outputs']['result'] = 'altered'
        with host.db() as db:
            db.execute('UPDATE calls SET receipt=? WHERE key=?', (json.dumps(receipt), key))
        with pytest.raises(ValueError, match='receipt no longer matches'):
            cc_selection.resolve(store, 'task', good_request)


def test_exact_fixture_types_bind_candidate_output_and_native_input(intake, tmp_path):
    numerically_equal_float = {'div': [CORRECT, {'value': 1}]}
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        wrong_request = request(store)
        wrong = cc_factory.run(store, 'task', intake, wrong_request,
                               runner=role_runner(reserve=numerically_equal_float))
        assert wrong['outcome'] == 'capability_gap_unfilled', wrong
        assert cc_selection.resolve(store, 'task', wrong_request) is None
        proof = store.read('task', wrong['candidates'][0]['qualification_id'])['values']
        held = [row for row in proof['checks'] if row['case'] == 'reserve-held']
        assert {row['suite'] for row in held} == {'held_out', 'tool_held_out'}
        assert all(not row['passed'] and type(row['actual']) is float and type(row['expected']) is int
                   for row in held)

        corrected_request = request(store)
        corrected = cc_factory.run(store, 'task', intake, corrected_request, runner=role_runner())
        assert corrected['outcome'] == 'experimental_admitted', corrected
        candidate = corrected['candidates'][0]
        assert cc_selection.resolve(store, 'task', corrected_request)['release'] == candidate['release']
        cert = store.read('task', candidate['qualification_id'])['values']
        host = Host(store.home / 'ccstore')
        key = cert['native_calls']['actor_tools']['reserve-held']
        receipt = host.status(key)
        receipt['provenance']['inputs']['argument']['tokens'] = 19.0
        with host.db() as db:
            db.execute('UPDATE calls SET receipt=? WHERE key=?', (json.dumps(receipt), key))
        with pytest.raises(ValueError, match='receipt no longer matches'):
            cc_selection.resolve(store, 'task', corrected_request)


def test_expired_job_records_timeout_without_running_roles(intake, tmp_path):
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        request_id = request(store, deadline=time.time() - 1)
        calls = []
        result = cc_factory.run(store, 'task', intake, request_id, runner=role_runner(calls=calls))
        assert result['outcome'] == 'timed_out'
        assert not calls and not result['candidates']
        assert cc_selection.resolve(store, 'task', request_id) is None


def test_cannot_register_after_qualification_recheck_crosses_deadline(intake, tmp_path, monkeypatch):
    verify_selection = cc_factory.verify_selection

    def verify_then_expire(store, task_id, request_id, refs, **policy):
        proof = verify_selection(store, task_id, request_id, refs, **policy)
        deadline = cc_factory.pending_job(store, task_id, request_id)['deadline']
        monkeypatch.setattr(time, 'time', lambda: deadline + 1)
        return proof

    monkeypatch.setattr(cc_factory, 'verify_selection', verify_then_expire)
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        request_id = request(store)
        result = cc_factory.run(store, 'task', intake, request_id, runner=role_runner())
        assert result['outcome'] == 'timed_out'
        assert result['candidates'][0]['status'] == 'rejected'
        assert cc_selection.resolve(store, 'task', request_id) is None


def test_repair_reproduces_defect_and_preserves_prior_cases(intake, tmp_path):
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        original = cc_factory.run(store, 'task', intake, request(store),
                                  runner=role_runner(reserve=ARGUMENT))['candidates'][0]
        version2 = copy.deepcopy(intake)
        target = version2['targets'][0]
        target.update(version='1.0.1', defect_case='negative-reservation')
        target['held_out'].append(case('negative-reservation', 'reserve', -9, 0))
        repair_request = request(store, original['release'])
        result = cc_factory.run(store, 'task', version2, repair_request, runner=role_runner())
        assert result['outcome'] == 'experimental_admitted', result
        repaired = result['candidates'][0]
        defect = store.read('task', repaired['defect_id'])
        assert defect['values']['details']['actual'] == -9
        assert repaired['release'] != original['release']
        assert cc_selection.resolve(store, 'task', repair_request)['version'] == '1.0.1'
        assert Host(store.home / 'ccstore').release(original['release'])[0]['version'] == '1.0.0'

        import runpy
        from pathlib import Path
        trace = runpy.run_path(str(Path(__file__).resolve().parents[2] /
                                  'packages/software-factory-rsi/integrations/m2/trace.py'))
        run_id = trace['factory_run_id'](str(store.home), 'task')
        lifecycle = trace['trace_run'](store.home, run_id, verify_files=True)
        event, = lifecycle['cc_release_quarantines']
        assert event['release'] == original['release']
        assert event['observation_id'] == repaired['defect_id']
        assert repaired['release'] not in cc_factory.quarantined_releases(store, 'task')

        target['version'] = '1.0.2'
        target['held_out'][-1] = case('negative-reservation', 'reserve', -10, 0)
        # Original release is correct for this new held-out input, so this is not a repair.
        not_a_defect = request(store, repaired['release'])
        target['held_out'].append(case('prior-negative-reservation', 'reserve', -9, 0))
        rejected = cc_factory.run(store, 'task', version2, not_a_defect, runner=role_runner())
        assert rejected['outcome'] == 'repair_rejected', rejected
        assert cc_selection.resolve(store, 'task', not_a_defect) is None


def test_indirect_repair_accepts_an_admitted_parent_from_an_earlier_task(intake, tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='origin', objective='Build the original release',
                               constraints={'cc_factory': {'component_map': [TARGET]}},
                               allowed_effects=['process.exec']))
        original = cc_factory.run(store, 'origin', intake, runner=role_runner(reserve=ARGUMENT))
        assert original['outcome'] == 'experimental_admitted'
        parent = original['candidates'][0]['release']
        create_task(store)
        repair = copy.deepcopy(intake)
        spec = repair['targets'][0]
        spec.update(version='1.0.1', defect_case='negative-reservation')
        spec['held_out'].append(case('negative-reservation', 'reserve', -9, 0))
        request_id = request(store, parent)
        candidate = cc_factory.run(store, 'task', repair, request_id, runner=role_runner())
        assert candidate['outcome'] == 'experimental_admitted', candidate
        assert cc_selection.resolve(store, 'task', request_id)['version'] == '1.0.1'

        spec['held_out'] = [row for row in spec['held_out'] if row['id'] != 'reserve-held']
        incomplete = cc_factory.run(store, 'task', repair, request(store, parent), runner=role_runner())
        assert incomplete['outcome'] == 'repair_rejected'
        assert 'retain all previous fixture expectations' in incomplete['candidates'][0]['reasons'][0]


def test_scheduler_waits_until_registration_and_preserves_rsi_claim(intake, tmp_path, monkeypatch):
    from test_cc_selection import SOURCE

    contract = json.loads((SOURCE.parents[1] / 'contracts' / 'star-deepseek-v2.json').read_text())
    node = dict(node_id='assembly', kind='inspect', objective='Account for tokens', hands_to='deliver',
                stage='preliminary', outputs=[dict(name='result', kind='evidence', criteria=['Correct counts'])],
                ccs=[], slots=[dict(id='bind', at='ccs', kind='ccs', **{'from': 'catalog'})],
                verifier={'review': True})
    deliver = dict(node_id='deliver', kind='deliver', objective='Pass results', hands_to='lab_manager',
                   predecessors=['assembly'], outputs=[dict(name='lab', kind='lab_request')],
                   ccs=[dict(cc='factory.lab_manager', outputs=['lab'], checker={'tools': []})],
                   verifier={'review': False})
    contract['extensions'][node_contract.EXTENSION] = dict(format='factory.node-contracts/2', nodes=[node, deliver])
    contract_path = tmp_path / 'contract.json'
    contract_path.write_text(json.dumps(contract))
    intake_file = tmp_path / 'intake.json'
    intake_file.write_text(json.dumps(intake))
    entry = dict(path=str(intake_file), sha256=hashlib.sha256(intake_file.read_bytes()).hexdigest())
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    with Store(tmp_path / 'factory') as store:
        create_task(store, contract_path, request_intakes={CC: entry}, max_rsi_wait_seconds=20)
        seed_plan(store, store.get_task('task'))
        evidence = store.append_observation('task', dict(kind='fixture_gap', values={}))
        sent = scheduler_actions.request_cc(store, 'task', 'assembly', dict(
            kind='new', target={'cc': CC}, capability='reserve', evidence_ids=[evidence['obs_id']],
            why='Require independently reproduced token accounting'))
        assert sent['admitted'], sent
        request_id = sent['request_id']
        assert sent['sent']['queued']
        claim = cc_factory.claim_rsi_wait(store, 'task', request_id, 'rsi', 'session-1', 120)
        assert claim['deadline'] - claim['at'] <= 20
        assert scheduler_actions.poll_cc_requests(store, 'task') == []
        assert cc_factory.pending_job(store, 'task', request_id) is None
        with pytest.raises(ValueError, match='transferred or renewed'):
            cc_factory.claim_rsi_wait(store, 'task', request_id, 'rsi', 'session-2', 20)
        assert cc_factory.run(store, 'task', intake, request_id, runner=role_runner())['outcome'] == 'awaiting_rsi'
        original_clock = time.time
        monkeypatch.setattr(time, 'time', lambda: original_clock() + 21)
        assert cc_factory.rsi_wait(store, 'task', request_id)['status'] == 'timed_out'
        run = cc_factory.run
        monkeypatch.setattr(cc_factory, 'run', lambda connection, task_id, spec, ref:
                            run(connection, task_id, spec, ref, runner=role_runner()))
        assert scheduler_actions.poll_cc_requests(store, 'task') == []
        result = None
        deadline = time.monotonic() + 20
        while not result and time.monotonic() < deadline:
            result = cc_factory.result(store, 'task', request_id=request_id)
            if not result:
                time.sleep(0.1)
        assert result and result['outcome'] == 'experimental_admitted', result
        request_deadline = store.read('task', request_id)['values']['deadline']
        monkeypatch.setattr(time, 'time', lambda: request_deadline + 1)
        resolved, = scheduler_actions.poll_cc_requests(store, 'task')
        assert resolved['selected']['release'] == result['candidates'][0]['release']
        refreshed = next(row for row in plan_get(store, 'task')['nodes'] if row['node_id'] == 'assembly')
        assert not refreshed.get('hold')

        advice, = scheduler_actions.planner_capsule_advice(store, 'task', 'assembly')
        assert advice['release'] == resolved['selected']['release']
        assert advice['registration'] == resolved['selected']['registration']
        assert advice['operations'] == OPERATIONS and 'folder' not in advice
        assert advice['qualification']['verification_ids'] == [result['candidates'][0]['qualification_id']]
        assert advice['qualification']['runtime_qualified'] is False
        assert scheduler_actions.planner_capsule_advice(store, 'task', 'deliver') == []
        store.create_task(dict(task_id='other', objective='Separate task'))
        assert scheduler_actions.planner_capsule_advice(store, 'other', 'assembly') == []

        assert scheduler_actions.request_replan(
            store, 'task', 'assembly', 'Plan how to use the qualified read-only helper',
            [advice['registration']])['admitted']
        received = []

        def planner(_task, _contract, _nodes, request):
            received.extend(request['capsule_advice'])
            return {'outcome': 'surfaced'}

        monkeypatch.setattr(scheduler_actions, '_replanner', lambda: planner)
        replanned, = scheduler_actions.run_replans(store, 'task')
        assert received == [advice] == replanned['capsule_advice']
        assert replanned['outcome'] == 'surfaced'


def test_registration_published_after_poll_snapshot_is_reconciled_on_next_poll(intake, tmp_path, monkeypatch):
    from jiuwenswarm.factory import run_pause

    with Store(tmp_path / 'factory') as store:
        create_task(store)
        request_id = request(store)
        reconcile = cc_factory.reconcile_request

        def publish_after_snapshot(connection, task_id, ref):
            snapshot = reconcile(connection, task_id, ref)
            assert snapshot['registered_at'] is None and snapshot['terminal'] is None
            monkeypatch.setattr(cc_factory, 'reconcile_request', reconcile)
            with Store(connection.home) as worker:
                result = cc_factory.run(worker, task_id, intake, ref, runner=role_runner())
                assert result['outcome'] == 'experimental_admitted'
            return snapshot

        monkeypatch.setattr(cc_factory, 'reconcile_request', publish_after_snapshot)
        assert scheduler_actions.poll_cc_requests(store, 'task') == []
        assert run_pause.current(store, 'task') is None
        resolved, = scheduler_actions.poll_cc_requests(store, 'task')
        assert resolved['request_id'] == request_id


def test_controller_wait_preserves_ready_siblings_and_continues_after_resolution(intake, tmp_path):
    pytest.importorskip('fcntl')
    from jiuwenswarm.factory.controller import Controller

    with Store(tmp_path / 'factory') as store:
        create_task(store)
        request_id = request(store)
        cc_factory.claim_rsi_wait(store, 'task', request_id, 'rsi', 'controller-test', 20)
        sleeps, written = [], []

        async def sleep(delay):
            sleeps.append(delay)

        controller = SimpleNamespace(sleep=sleep, store=store,
                                     _save=lambda task_id, state: written.append(dict(state)))
        state = {}
        work = dict(runnable=[{'node_id': 'independent'}], delivered=False)
        assert not asyncio.run(Controller._wait_for_cc(controller, 'task', state, 5, work))
        assert not sleeps
        work = dict(runnable=[], to_finalize=[{'node_id': 'independent'}], delivered=False)
        assert not asyncio.run(Controller._wait_for_cc(controller, 'task', state, 5, work))
        assert not sleeps
        work['to_finalize'].clear()
        assert asyncio.run(Controller._wait_for_cc(controller, 'task', state, 0.5, work))
        assert sleeps == [0.5]
        assert written[-1]['stop_reason'].startswith('Awaiting RSI')

        host_record(store, 'task', 'cc_request_resolved', dict(request_id=request_id, node_id='assembly'),
                    by='controller', module=scheduler_actions.MODULE, limitations='Fixture request resolved')
        # A resumed controller reads the last persisted wait status and spends no further wait time.
        resumed_state = written[-1]
        assert not asyncio.run(Controller._wait_for_cc(controller, 'task', resumed_state, 5, work))
        assert 'stop_reason' not in resumed_state
        assert sleeps == [0.5]


def test_behavioral_mutant_requires_a_held_out_witness_before_registration(intake, tmp_path):
    target = intake['targets'][0]
    target['mutants'] = [dict(id='drops-clamp', operation='reserve', program=ARGUMENT)]
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        weak_request = request(store)
        failed = cc_factory.run(store, 'task', intake, weak_request, runner=role_runner())
        assert failed['outcome'] == 'capability_gap_unfilled', failed
        candidate = failed['candidates'][0]
        assert candidate['reasons'] == ['Held-out fixtures did not reject mutant:drops-clamp']
        proof = store.read('task', candidate['qualification_id'])['values']
        check = next(row for row in proof['checks'] if row['suite'] == 'behavioral_mutant')
        assert check['case'] == 'reserve-held' and check['actual'] == check['expected'] == 19
        assert not check['passed']
        assert cc_selection.resolve(store, 'task', weak_request) is None

        target['held_out'].append(case('reserve-negative', 'reserve', -11, 0))
        called = []
        good_request = request(store)
        good = cc_factory.run(store, 'task', intake, good_request, runner=role_runner(calls=called))
        assert good['outcome'] == 'experimental_admitted', good
        assert all('drops-clamp' not in str(payload) and 'reserve-negative' not in str(payload)
                   for _, _, payload, _ in called)
        proof = store.read('task', good['candidates'][0]['qualification_id'])['values']
        check = next(row for row in proof['checks'] if row['suite'] == 'behavioral_mutant')
        assert check['case'] == 'reserve-negative' and check['actual'] == -11 and check['expected'] == 0
        assert check['passed']
        selected = cc_selection.resolve(store, 'task', good_request)
        assert selected['qualification']['policy_id'] == cc_factory.POLICY
        assert selected['qualification']['runtime_qualified'] is False

        host = Host(store.home / 'ccstore')
        key = proof['native_calls']['negative_controls']['mutant:drops-clamp']
        receipt = host.status(key)
        assert receipt['provenance']['inputs'] == {'program': ARGUMENT, 'argument': {'tokens': -11}}
        receipt['provenance']['inputs']['program'] = {'value': -11}
        with host.db() as db:
            db.execute('UPDATE calls SET receipt=? WHERE key=?', (json.dumps(receipt), key))
        with pytest.raises(ValueError, match='receipt no longer matches'):
            cc_selection.resolve(store, 'task', good_request)


def test_planted_fault_evidence_is_native_and_legacy_policy_cannot_admit_new_request(intake, tmp_path, monkeypatch):
    with Store(tmp_path / 'factory') as store:
        create_task(store)
        request_id = request(store)
        candidate = cc_factory.run(store, 'task', intake, request_id, runner=role_runner())['candidates'][0]
        proof = store.read('task', candidate['qualification_id'])['values']
        host = Host(store.home / 'ccstore')
        receipt = host.status(proof['native_calls']['negative_controls']['fault:reserve-train'])
        assert receipt['capability'] == 'replay_fixture'
        assert receipt['provenance']['inputs'] == {
            'program': {'value': -100}, 'argument': {'tokens': 3}}
        assert receipt['outputs']['result'] == -100
        new_request = request(store)
        with store._transaction(), pytest.raises(ValueError, match='require native negative-control evidence'):
            cc_selection._register(store, 'task', new_request, cc_factory.LEGACY_POLICY,
                                   [candidate['qualification_id']])

        # Model a stored release from v1, which had no native negative controls.
        del proof['policy_id'], proof['mutants'], proof['native_calls']['negative_controls']
        for check in proof['checks']:
            check.pop('control', None)
        record = store.read('task', f'cc-registration:{request_id}')
        selection = record['values']
        selection['qualification']['policy_id'] = cc_factory.LEGACY_POLICY
        modern_read = store.read
        legacy_values = {candidate['qualification_id']: proof, record['obs_id']: selection}

        def read_legacy(task_id, obs_id):
            row = modern_read(task_id, obs_id)
            return dict(row, values=legacy_values.get(obs_id, row['values']))

        monkeypatch.setattr(store, 'read', read_legacy)
        resolved = cc_selection.resolve(store, 'task', request_id)
        assert resolved['qualification']['policy_id'] == cc_factory.LEGACY_POLICY
        assert resolved['release'] == candidate['release']
