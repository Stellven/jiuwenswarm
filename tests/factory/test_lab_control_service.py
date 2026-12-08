"""Control boundary regressions using the real offline engine and transports."""
from copy import deepcopy
import sys

import pytest

from jiuwenswarm.factory.lab_agent import CommandAdapter, serve
from jiuwenswarm.factory.lab_control.interfaces import ControlError, LabFeedback
from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore
from jiuwenswarm.factory.lab_control.lifecycle import consume_directives
from jiuwenswarm.factory.lab_control.service import LabControl, _teardown_disposition
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry

import test_lab_control_e2e
from test_lab_control_e2e import code_ready, dispatch, execute, cleanup, git
from test_lab_control_history import lineage
from test_lab_control_policy import loop_request, policy_setup  # noqa: F401

control_system = test_lab_control_e2e.control_system


def test_local_responses_cannot_mutate_frozen_source_or_saved_feedback(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    original_source = deepcopy(code['source'])
    code['source']['subject']['identity']['head_tree'] = '0' * 40
    sent = dispatch(system, dict(code, source=original_source), 'response-isolation')
    collected = execute(system, sent)
    assert collected['feedback']['report_validity'] == 'valid'
    assert system['control']._codes[code['code_id']]['bundle'] == original_source
    saved = deepcopy(collected['feedback'])
    collected['feedback']['report_validity'] = 'invalid'
    collected['feedback']['artifact_refs'].clear()
    assert system['control'].collect(sent['run_id'])['feedback'] == saved
    cleanup(system, sent)


def test_foreign_delivery_cannot_record_feedback_or_start_cleanup(control_system, monkeypatch):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'origin-check')
    rid, target = sent['request_id'], sent['target_id']
    adapter = CommandAdapter(f'"{sys.executable}" "{system["script"]}" {{package}} {{output}} {{payloads}} valid',
                             system['tmp'] / 'command-work', verify_blobs=True)
    for _ in range(2):
        serve(system['agent'], adapter, once=True)

    mailbox = system['manager'].mailbox
    before = system['registry'].snapshot(target)
    thread = mailbox.thread(rid)
    assert thread['state'] == 'reported'
    foreign = dict(mailbox.package(rid), origin={'task_id': 'another-factory-task'})
    with monkeypatch.context() as changed:
        changed.setattr(mailbox, 'package', lambda _: foreign)
        rejected = system['control'].collect(sent['run_id'])
    assert not rejected['ack'] and rejected['error_code'] == 'SCOPE_DENIED'
    assert system['registry'].snapshot(target) == before
    assert mailbox.thread(rid) == thread
    assert system['history'].get_feedback(sent['version_id'], 'origin-check') is None

    result = system['control'].collect(sent['run_id'])
    assert result['ack'] and result['feedback']['report_validity'] == 'valid'
    cleanup(system, sent)


def seed_baseline(system):
    code, _, _ = code_ready(system, candidate=False)
    seed = dispatch(system, code, 'seed')
    execute(system, seed)
    cleanup(system, seed)
    system['history'].pin_baseline('baseline', seed['version_id'])
    return code, seed


def test_cancelled_run_cleans_up_without_inventing_engine_failure(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'cancel-before-command')
    assert system['control'].cancel(sent['run_id'], 'RSI stopped this experiment')['ack']
    adapter = CommandAdapter('never-executed {package} {output}', system['tmp'] / 'cancel-work')
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    thread = system['manager'].mailbox.thread(sent['request_id'])
    assert thread['state'] == 'cancelled'
    result = system['control'].finish_failure(sent['run_id'], 'none')
    assert result['ack'], result
    assert result['feedback']['failure_class'] == 'none'
    assert result['feedback']['acceptance_verdict'] == 'inconclusive'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'cleaning'
    cleanup(system, sent)
    assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'


@pytest.mark.parametrize('image_id', ['sha256:' + 'a' * 64, 'mutable-image:latest'])
def test_source_only_candidate_build_receipt_drives_gc(control_system, image_id):
    """Real CPU source execution; explicit image-build receipt fixture, no Docker."""
    system = control_system
    _, signal, _ = code_ready(system)
    signal['idem_key'] = 'source-only'
    code = system['control'].code_ready(signal)
    assert code['ack'], code
    # The image receipt is a stand-in for build_summary; all package, report,
    # source-tree and cleanup validation below uses the real delivery spine.
    script = system['script'].read_text()
    marker = "(out / 'report.json').write_text(json.dumps(report))"
    script = script.replace(marker,
        "report['builds'] = {'candidate': dict(head_tree=package['subjects']['candidate']['identity']['head_tree'], "
        f"image_id={image_id!r})}}\n" + marker)
    system['script'].write_text(script)
    sent = dispatch(system, code, 'source-only-gc')
    result = execute(system, sent)
    if image_id == 'mutable-image:latest':
        assert result['feedback']['report_validity'] == 'invalid', result
        assert any('image_id' in problem for problem in result['problems'])
        cleanup(system, sent)
        return
    assert result['feedback']['report_validity'] == 'valid', result
    assert not system['agent'].admission(sent['request_id']).get('image')
    cleanup(system, sent)
    discarded = system['control'].candidate_lifecycle(dict(version_id=sent['version_id'], action='discard',
        reason='Source-built candidate no longer active', idem_key='discard-source-only'))
    assert discarded['ack'], discarded
    assert [row['image_digest'] for row in discarded['directives']] == [image_id]
    operations = []
    consume_directives(system['agent'], sent['request_id'], lambda row: operations.append(row) or {'ack': True})
    assert [row['image_digest'] for row in operations] == [image_id]


def submit(system, code, subject, proposal):
    request = loop_request(proposal_id=proposal, idem_key=proposal, baseline_ref='baseline',
                           requested_tests=['speed'], requested_telemetry=['expert_tier'])
    args = dict(lineage=lineage(), arm_subjects=dict(A='base', B='candidate'), subjects={'base': subject})
    return system['control'].submit(code['code_id'], request, **args), request, args


def test_dispatch_rejection_releases_reservation_and_replay_returns_error(control_system):
    system = control_system
    base, seed = seed_baseline(system)
    bad = deepcopy(system['history'].get_version(seed['version_id']))
    bad.pop('version_id')
    bad['model']['chat_template_sha256'] = '0' * 64
    system['history'].pin_baseline('baseline', system['history'].put_version(bad))
    candidate, _, _ = code_ready(system)
    submitted, request, args = submit(system, candidate, base['source']['subject'], 'wrong-template')
    assert submitted['ack']
    error = system['control'].dispatch_next()
    assert error['error_code'] == 'INCOMPATIBLE_BASELINE'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'
    assert system['control'].submit(candidate['code_id'], request, **args) == error
    assert system['control'].status(submitted['run_id']) == error
    assert len(system['manager'].mailbox.requests()) == 1


def test_paired_baseline_cannot_substitute_candidate_source_and_pin_blocks_gc(control_system):
    system = control_system
    base, seed = seed_baseline(system)
    candidate, _, _ = code_ready(system)
    submitted, _, _ = submit(system, candidate, candidate['source']['subject'], 'wrong-baseline-source')
    assert submitted['ack']
    error = system['control'].dispatch_next()
    assert error['error_code'] == 'BASELINE_SUBJECT_MISMATCH'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'
    discarded = system['control'].candidate_lifecycle(dict(version_id=seed['version_id'], action='discard',
                                                            reason='stale RSI discard', idem_key='discard-pinned'))
    assert discarded['error_code'] == 'PINNED_BASELINE'
    assert not any(m['type'] == 'question' and 'gc_image' in m['body']['text']
                   for m in system['manager'].mailbox.thread(seed['request_id'])['messages'])


def test_unbound_cleanup_ack_never_releases_physical_lease(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'cleanup-ack-binding')
    collected = execute(system, sent)
    system['agent'].answer(sent['request_id'], collected['cleanup_question'],
                          'Generic response is not a cleanup receipt.', data={'ack': True})
    rejected = system['control'].complete_cleanup(sent['run_id'])
    assert rejected['error_code'] == 'CLEANUP_NOT_ACKNOWLEDGED'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'cleaning'
    assert system['registry'].snapshot('spark-team-b')['state'] == 'ready'


@pytest.fixture
def terminal_spark_teardown():
    run = dict(request_id='request', package_id='package', terminal_without_report=True,
               cleanup_directive=dict(idem_key='directive'),
               feedback=dict(report_validity='invalid', machine_readiness='degraded'),
               lab_task=dict(extensions={'spark.agent-v1': dict(attempt_id='attempt')}))
    result = dict(ack=True, cleanup_status='not_started', removed_container_ids=[],
                  request_id='request', package_id='package', attempt_id='attempt')
    return run, dict(ack=True, idem_key='directive', action='teardown_container', result=result)


def test_spark_plan_without_attempt_cannot_reserve_a_target(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    request = loop_request(proposal_id='missing-attempt', idem_key='missing-attempt', baseline_ref=None,
                           requested_tests=['speed'], requested_telemetry=[])
    result = system['control'].submit(code['code_id'], request, lineage=lineage(),
        arm_subjects=dict(A='base', B='candidate'), subjects={'base': code['source']['subject']},
        spark_plan={'target': 'spark-team-a'})
    assert result['error_code'] == 'INVALID_REQUEST' and 'spark_plan/attempt_id' in result['detail']
    assert system['registry'].pending() == []


@pytest.mark.parametrize('changed', [
    {'attempt_id': 'other'}, {'request_id': 'other'}, {'package_id': 'other'}, {'cleanup_status': 'clean'},
    {'removed_container_ids': ['existing']}, {'ack': 1},
])
def test_terminal_native_cleanup_requires_exact_no_start_proof(terminal_spark_teardown, changed):
    run, proof = terminal_spark_teardown
    assert _teardown_disposition(run, proof) == 'clean'
    proof['result'].update(changed)
    with pytest.raises(ControlError, match='this exact container teardown'):
        _teardown_disposition(run, proof)


def test_negative_cleanup_answers_are_scoped_and_legacy_infra_failure_can_be_recovered(terminal_spark_teardown):
    run, proof = terminal_spark_teardown
    proof['ack'] = proof['result']['ack'] = False
    proof['result']['cleanup_status'] = 'uncertain'
    del proof['result']['removed_container_ids']
    assert _teardown_disposition(run, proof) == 'quarantined'
    for changed in ({'action': 'gc_image'}, {'idem_key': 'old'}, {'result': {}}, {'result': ['wrong shape']}):
        with pytest.raises(ControlError):
            _teardown_disposition(run, dict(proof, **changed))
    with pytest.raises(ControlError):
        _teardown_disposition(run, {'ack': False})
    run['terminal_without_report'] = False
    run['feedback'] = dict(report_validity='valid', machine_readiness='quarantined', failure_class='infra_failed')
    assert _teardown_disposition(run, {'ack': False}) == 'quarantined'


def test_reported_native_cleanup_requires_attempt_and_verified_manifest(terminal_spark_teardown):
    run, proof = terminal_spark_teardown
    run['terminal_without_report'] = False
    manifest = dict(name='spark-manifest.json', sha256='a' * 64, ingest_ack=True)
    run['feedback']['artifact_refs'] = [manifest]
    proof['result'] = dict(ack=True, attempt_id='attempt', manifest_sha256=manifest['sha256'],
                           removed_container_ids=['b' * 64])
    assert _teardown_disposition(run, proof) == 'clean'
    for changed in ({'attempt_id': 'other'}, {'manifest_sha256': 'c' * 64}):
        with pytest.raises(ControlError):
            _teardown_disposition(run, dict(proof, result=dict(proof['result'], **changed)))
    manifest['ingest_ack'] = False
    with pytest.raises(ControlError):
        _teardown_disposition(run, proof)


def test_discard_during_run_waits_for_teardown_then_emits_gc(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'deferred-discard')
    requested = system['control'].candidate_lifecycle(dict(version_id=sent['version_id'], action='discard',
                                                          reason='RSI selected another candidate', idem_key='defer-gc'))
    assert requested['ack'] and requested['directives'] == []
    execute(system, sent)
    cleanup(system, sent)
    operations = []
    consumed = consume_directives(system['agent'], sent['request_id'],
                                   lambda row: operations.append(row) or {'ack': True})
    assert consumed and [row['action'] for row in operations] == ['gc_image']


def test_agent_reconnect_reuses_successful_directive_receipt(control_system, monkeypatch):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'cleanup-answer-loss')
    execute(system, sent)
    original_answer = system['agent'].answer
    operations = []
    def executor(row):
        operations.append(row)
        return {'ack': True}
    def disconnected(*args, **kwargs):
        raise OSError('offline fixture: connection lost before answer')
    monkeypatch.setattr(system['agent'], 'answer', disconnected)
    try:
        consume_directives(system['agent'], sent['request_id'], executor)
    except OSError as error:
        assert 'connection lost' in str(error)
    else:
        raise AssertionError('Expected a genuine delivery failure')
    assert len(operations) == 1
    monkeypatch.setattr(system['agent'], 'answer', original_answer)
    system['agent']._control_directive_results.clear()  # Reload the durable receipt after reconnect.
    consume_directives(system['agent'], sent['request_id'], executor)
    assert len(operations) == 1
    assert system['control'].complete_cleanup(sent['run_id'])['target']['state'] == 'ready'


def test_old_run_ingest_ack_cannot_authorize_gc_after_invalid_new_report(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    first = dispatch(system, code, 'valid-first-run')
    execute(system, first)
    cleanup(system, first)
    assert system['history'].all_artifacts_synced(first['version_id'])
    second = dispatch(system, code, 'invalid-next-run')
    assert second['version_id'] == first['version_id']
    previous = next(m for m in system['manager'].mailbox.thread(first['request_id'])['messages']
                    if m['type'] == 'report')
    invalid = deepcopy(previous['body'])
    package = system['agent'].mailbox.package(second['request_id'])
    invalid.update(request_id=second['request_id'], package_id=second['package_id'],
                   lab_task_id=package['lab_task']['lab_task_id'])
    # A nonconforming remote agent reuses the previous admission receipt. The
    # actual mailbox accepts the envelope; LabManager must reject its binding.
    attached = []
    for reference in previous['files']:
        source = system['agent'].mailbox.file_path(first['request_id'], reference)
        attached.append(system['agent'].mailbox.attach(second['request_id'], source, reference['name']))
    invalid['files'] = attached
    system['agent'].accept(second['request_id'])
    system['agent'].mailbox.post(second['request_id'], 'lab', 'report', invalid, attached)
    rejected = system['control'].collect(second['run_id'])
    assert rejected['ack'] and rejected['feedback']['report_validity'] == 'invalid'
    assert rejected['feedback']['artifact_refs'] == []
    assert system['history'].all_artifacts_synced(first['version_id'])  # Prior run alone is insufficient.
    cleanup(system, second)
    messages = system['manager'].mailbox.thread(second['request_id'])['messages']
    assert not any(m['type'] == 'question' and 'gc_image' in m['body']['text'] for m in messages)


def test_missing_source_commit_and_factory_task_return_explicit_errors(control_system):
    system = control_system
    _, signal, options = code_ready(system)
    bad = deepcopy(signal)
    bad['idem_key'] = 'missing-git-commit'
    bad['source_ref']['commit'] = 'f' * 40
    rejected = system['control'].code_ready(bad, release_options=options)
    assert rejected['ack'] is False and rejected['error_code'] == 'CONTROL_REJECTED'
    missing_task = deepcopy(signal)
    missing_task.update(task_id='missing-task', idem_key='missing-task')
    rejected = system['control'].code_ready(missing_task, release_options=options)
    assert rejected['ack'] is False and rejected['error_code'] == 'NOT_FOUND'
    assert system['manager'].mailbox.requests() == []


def test_baseline_rejects_same_source_tree_with_different_build_flags(control_system):
    system = control_system
    baseline, _ = seed_baseline(system)
    candidate, _, _ = code_ready(system)
    git(system['root'], 'checkout', '--detach', system['base'])
    alternate = system['manager'].source_bundle('control', str(system['root']), system['base'],
        'llama-cpu-smoke', include_base=True, worktree=False, extra_flags=['-DDIFFERENT_BUILD=1'])
    assert alternate['subject']['identity']['head_tree'] == baseline['source']['subject']['identity']['head_tree']
    assert alternate['sha256'] != baseline['source']['sha256']
    submitted, _, _ = submit(system, candidate, alternate['subject'], 'different-baseline-build-flags')
    assert submitted['ack']
    rejected = system['control'].dispatch_next()
    assert rejected['error_code'] == 'BASELINE_SUBJECT_MISMATCH'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'


@pytest.mark.parametrize('failure_class,attach_logs', [
    ('build_failed', False), ('build_failed', True), ('contaminated', True), ('infra_failed', True),
])
def test_terminal_command_failure_persists_feedback_and_ingests_actual_logs(control_system, monkeypatch,
                                                                          failure_class, attach_logs):
    system = control_system
    code, _, _ = code_ready(system)
    sent = dispatch(system, code, 'command-failed')
    premature = system['control'].finish_failure(sent['run_id'], failure_class)
    assert premature['ack'] is False  # Caller cannot fabricate failure before the agent terminates.
    assert system['registry'].snapshot('spark-team-a')['state'] == 'admitting_building'
    script = system['tmp'] / 'failing-command.py'
    script.write_text('import sys\nprint("command started")\n'
                      'sys.stderr.write("offline engine command failed\\n")\nsys.exit(17)\n')
    work_root = system['tmp'] / 'failed-command-work'
    if attach_logs:
        def fail_with_logs(request_id, reason, problems=None):
            refs = [system['agent'].mailbox.attach(request_id, work_root / request_id / name, name)
                    for name in ('stdout.txt', 'stderr.txt')]
            return system['agent'].mailbox.post(request_id, 'lab', 'failed', {'reason': reason}, refs)
        monkeypatch.setattr(system['agent'], 'fail', fail_with_logs)
    adapter = CommandAdapter(f'"{sys.executable}" "{script}" {{package}} {{output}} {{payloads}}',
                             work_root, verify_blobs=True)
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    serve(system['agent'], adapter, once=True, log=lambda _: None)
    thread = system['manager'].mailbox.thread(sent['request_id'])
    assert thread['state'] == 'failed' and not any(row['type'] == 'report' for row in thread['messages'])
    assert 'exited 17 without a report' in next(row['body']['reason'] for row in thread['messages'] if row['type'] == 'failed')
    response = system['control'].finish_failure(sent['run_id'], failure_class)
    assert response['ack'] and response['state'] == 'cleaning'
    feedback = response['feedback']
    assert LabFeedback.from_dict(feedback).to_dict() == feedback
    assert feedback['report_validity'] == 'invalid' and feedback['failure_class'] == failure_class
    assert feedback['acceptance_verdict'] == ('inconclusive' if failure_class == 'contaminated' else 'fail')
    assert feedback['machine_readiness'] == ('quarantined' if failure_class == 'infra_failed' else 'degraded')
    assert feedback['comparison_mode'] == 'none' and feedback['baseline_deltas'] == {}
    assert feedback['telemetry']['expert_tier']['status'] == 'unavailable'
    assert feedback['telemetry']['expert_tier']['value'] is None
    assert system['history'].get_feedback(sent['version_id'], 'command-failed') == feedback
    assert system['control'].finish_failure(sent['run_id'], failure_class) == response
    if attach_logs:
        assert {row['name'] for row in feedback['artifact_refs']} == {'stdout.txt', 'stderr.txt'}
        for row in feedback['artifact_refs']:
            assert system['manager'].store.artifact_bytes('control', row['artifact_id']) == (work_root / sent['request_id'] / row['name']).read_bytes()
            assert system['history'].can_evict_evidence(sent['version_id'], row['sha256'])
    else:
        assert feedback['artifact_refs'] == []
    assert system['registry'].snapshot('spark-team-a')['state'] == 'cleaning'
    consume_directives(system['agent'], sent['request_id'], lambda _: {'ack': True})
    complete = system['control'].complete_cleanup(sent['run_id'])
    assert complete['target']['state'] == ('quarantined' if failure_class == 'infra_failed' else 'ready')
    assert system['registry'].snapshot('spark-team-b')['state'] == 'ready'
    assert system['control'].finish_failure(sent['run_id'], failure_class)['feedback'] == feedback
    conflict = system['control'].finish_failure(sent['run_id'], 'test_failed')
    assert conflict['error_code'] == 'FAILURE_ATTRIBUTION_CONFLICT'
def test_recreated_coordinator_protects_persisted_baseline_shared_image(control_system):
    from jiuwenswarm.factory.lab_control.service import LabControl
    from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
    system = control_system
    baseline, seed = seed_baseline(system)
    previous = system['control']
    registry = TargetRegistry([Target('spark-team-a', 'team-a'), Target('spark-team-b', 'team-b')])
    recreated = LabControl(previous.managers, registry, previous.planner, system['history'],
                           shared_roots=[system['root']])
    system.update(control=recreated, registry=registry)
    # Replay source intake only; no old queue/lease is recovered or bypassed.
    restored, _, _ = code_ready(system, candidate=False)
    request = loop_request(proposal_id='after-restart', idem_key='after-restart', baseline_ref=None,
                           requested_tests=['speed'], requested_telemetry=['expert_tier'])
    submitted = recreated.submit(restored['code_id'], request, lineage=lineage(knowledge_rev='knowledge-2'),
                                 arm_subjects=dict(A='base', B='candidate'),
                                 subjects={'base': baseline['source']['subject']})
    assert submitted['ack'], submitted
    sent = recreated.dispatch_next()
    assert sent['ack'], sent
    assert sent['version_id'] != seed['version_id']
    assert (system['history'].get_version(sent['version_id'])['engine']['image_manifest_digest']
            == system['history'].get_version(seed['version_id'])['engine']['image_manifest_digest'])
    execute(system, sent)
    cleanup(system, sent)
    discarded = recreated.candidate_lifecycle(dict(version_id=sent['version_id'], action='discard',
        reason='RSI moved on after host restart', idem_key='discard-after-restart'))
    assert discarded['ack'], discarded
    assert discarded['directives'] == []
    assert not any(m['type'] == 'question' and 'gc_image' in m['body']['text']
                   for m in system['manager'].mailbox.thread(sent['request_id'])['messages'])


def test_malformed_raw_builds_report_still_gets_invalid_feedback_and_cleanup(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    first = dispatch(system, code, 'well-formed-before-malformed')
    execute(system, first)
    cleanup(system, first)
    second = dispatch(system, code, 'malformed-builds')
    prior = next(message for message in system['manager'].mailbox.thread(first['request_id'])['messages']
                 if message['type'] == 'report')
    system['agent'].accept(second['request_id'])
    admission = system['agent'].admit(second['request_id'], verify=True)
    report = deepcopy(prior['body'])
    package = system['agent'].mailbox.package(second['request_id'])
    report.update(request_id=second['request_id'], package_id=second['package_id'],
                  lab_task_id=package['lab_task']['lab_task_id'], builds=['malformed build receipt'],
                  admission={key: value for key, value in admission.items() if key != 'transfer'})
    references = [system['agent'].mailbox.attach(second['request_id'],
        system['agent'].mailbox.file_path(first['request_id'], reference), reference['name'])
        for reference in prior['files']]
    report['files'] = references
    system['agent'].mailbox.post(second['request_id'], 'lab', 'report', report, references)
    response = system['control'].collect(second['run_id'])
    assert response['ack'], response
    assert response['feedback']['report_validity'] == 'invalid'
    assert response['feedback']['acceptance_verdict'] == 'inconclusive'
    assert response['feedback']['artifact_refs'] == []
    cleanup(system, second)


def test_source_only_acceptance_can_promote_an_immutable_version_without_docker(control_system):
    system = control_system
    _, base_signal, _ = code_ready(system, candidate=False)
    baseline = system['control'].code_ready(dict(base_signal, idem_key='native-baseline-source'))
    seed = dispatch(system, baseline, 'native-baseline')
    execute(system, seed)
    cleanup(system, seed)
    system['history'].pin_baseline('native-baseline', seed['version_id'])
    _, candidate_signal, _ = code_ready(system)
    candidate = system['control'].code_ready(dict(candidate_signal, idem_key='native-candidate-source'))
    sent = dispatch(system, candidate, 'native-acceptance', purpose='acceptance_validation',
                    baseline='native-baseline', subject=baseline['source']['subject'])
    result = execute(system, sent)
    assert result['feedback']['acceptance_verdict'] == 'pass', result
    assert system['control'].lifecycle.current_image(sent['version_id']) is None
    cleanup(system, sent)
    promoted = system['control'].candidate_lifecycle(dict(version_id=sent['version_id'], action='promote',
        reason='Verified source-only CPU acceptance', idem_key='promote-native'))
    assert promoted['ack'], promoted
    assert system['history'].is_pinned_baseline(sent['version_id'])


@pytest.mark.parametrize('pin_baseline,controller', [
    (True, 'same'), (False, 'same'), (True, 'restarted'), (False, 'stale-read'),
])
def test_source_build_image_identity_conflict_rejects_feedback_but_always_tears_down(
        control_system, pin_baseline, controller, monkeypatch):
    system = control_system
    _, signal, _ = code_ready(system)
    signal = dict(signal, idem_key='source-only-image-conflict')
    code = system['control'].code_ready(signal)
    original = system['script'].read_text()
    marker = "(out / 'report.json').write_text(json.dumps(report))"
    images = ['sha256:' + 'a' * 64, 'sha256:' + 'b' * 64]
    runs = []
    for index, image_id in enumerate(images):
        if index and controller == 'restarted':
            old = system['control']
            system['history'] = SQLiteHistoryStore(system['history'].path)
            system['registry'] = TargetRegistry(Target(row['target_id'], row['team_id'])
                                                for row in old.registry.snapshot().values())
            system['control'] = LabControl(old.managers, system['registry'], old.planner,
                                           system['history'], shared_roots=old.shared_roots)
            assert system['control'].lifecycle.current_image(runs[0]['version_id']) == images[0]
            code = system['control'].code_ready(signal)
        script = original.replace(marker,
            "report['builds'] = {'candidate': dict(head_tree=package['subjects']['candidate']['identity']['head_tree'], "
            f"image_id={image_id!r})}}\n" + marker)
        system['script'].write_text(script)
        sent = dispatch(system, code, f'source-image-{index}')
        runs.append(sent)
        if index and controller == 'stale-read':
            # Another verifier can commit the first binding after this one reads it.
            monkeypatch.setattr(system['control'].lifecycle, 'current_image', lambda _: None)
        result = execute(system, sent)
        assert result['feedback']['report_validity'] == ('valid' if index == 0 else 'invalid'), result
        if index:
            assert sent['version_id'] == runs[0]['version_id']
            assert system['history'].get_image(sent['version_id']) == images[0]
            assert system['history'].get_feedback(sent['version_id'], 'source-image-1')['report_validity'] == 'invalid'
            assert result['feedback']['acceptance_verdict'] == 'inconclusive'
            assert any('image' in problem for problem in result['problems'])
        cleanup(system, sent)
        assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'
        if index:
            assert not any(message['type'] == 'question' and 'gc_image' in message['body']['text']
                           for message in system['manager'].mailbox.thread(sent['request_id'])['messages'])
    if pin_baseline:
        system['history'].pin_baseline('verified-first-build', sent['version_id'])
        assert system['history'].is_pinned_image('spark-team-a', images[0])
        assert not system['history'].is_pinned_image('spark-team-a', images[1])
    else:
        discarded = system['control'].candidate_lifecycle(dict(version_id=sent['version_id'], action='discard',
            reason='Discard original verified image', idem_key='discard-image-conflict'))
        assert discarded['ack'], discarded
        operations = []
        consume_directives(system['agent'], runs[0]['request_id'], lambda row: operations.append(row) or {'ack': True})
        assert [row['image_digest'] for row in operations] == [images[0]]
