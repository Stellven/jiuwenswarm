"""Real local leases, lifecycle policy, and unchanged mailbox directive envelopes."""
import hashlib
import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry
from jiuwenswarm.factory.lab_control.lifecycle import (
    LifecycleController, consume_directives, emit_directive, validate_directive,
)

from test_lab_manager import good_report, lab_task


IMAGE = 'sha256:' + hashlib.sha256(b'candidate image fixture').hexdigest()
BASELINE_IMAGE = 'sha256:' + hashlib.sha256(b'protected baseline image fixture').hexdigest()


def request(key, purpose='fast_screening', team='team-a', affinity=None):
    return dict(proposal_id=key, team_id=team, target_affinity=affinity,
                purpose=purpose, idem_key=key)


def registry(**kwargs):
    return TargetRegistry([Target('spark-team-a', 'team-a'), Target('spark-team-b', 'team-b')], **kwargs)


def test_team_pinning_spillover_and_one_lease_per_target():
    targets = registry()
    first = targets.enqueue(request('first'))
    assert targets.dispatch_next().run_id == first
    targets.enqueue(request('second'))
    assert targets.dispatch_next() is None
    assert targets.snapshot('spark-team-b')['state'] == 'ready'
    with pytest.raises(ValueError, match='Cross-team'):
        targets.enqueue(request('cross', affinity='spark-team-b'))
    targets.allow_spillover = True
    spill = targets.dispatch_next()
    assert spill.target_id == 'spark-team-b'
    assert targets.dispatch_next() is None


@pytest.mark.parametrize('value', ['false', 'true', 0, 1, None, [], {}])
def test_spillover_requires_an_explicit_boolean_opt_in(value):
    with pytest.raises(ValueError, match='boolean'):
        registry(allow_spillover=value)
    targets = registry()
    with pytest.raises(ValueError, match='boolean'):
        targets.allow_spillover = value
    assert targets.allow_spillover is False


@pytest.mark.parametrize('post_build_identity', [False, True])
def test_persisted_baseline_protects_shared_image_after_coordinator_restart(tmp_path, post_build_identity):
    from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore
    from test_lab_control_history import lineage
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    base = lineage()
    base['engine']['image_manifest_digest'] = None if post_build_identity else IMAGE
    baseline = history.put_version(base)
    if post_build_identity:
        history.record_image(baseline, IMAGE)
    history.pin_baseline('baseline', baseline)
    reopened = SQLiteHistoryStore(history.path)
    controller = LifecycleController(evidence_synced=lambda _: True, image_pinned=reopened.is_pinned_image,
                                     candidate_cap=0)
    # The persisted baseline is deliberately absent from the recreated controller's volatile cache.
    controller.register_candidate('another-version', 'spark-team-a', IMAGE, active_frontier=False)
    assert controller.enforce_lru('spark-team-a') == []
    assert controller.lifecycle('another-version', 'discard', reason='RSI discard', idem_key='discard') == []
    assert reopened.is_pinned_image('spark-team-a', IMAGE)
    assert not reopened.is_pinned_image('spark-team-b', IMAGE)


def test_priority_is_nonpreemptive_and_max_wait_aging_beats_new_screening():
    clock = [0.0]
    targets = registry(clock=lambda: clock[0], max_wait_s=10)
    acceptance = targets.enqueue(request('accept', 'acceptance_validation'))
    diagnostic = targets.enqueue(request('diagnostic', 'diagnostic_profiling'))
    screening = targets.enqueue(request('screen'))
    lease = targets.dispatch_next()
    assert lease.run_id == screening
    assert targets.dispatch_next() is None  # Queued work cannot preempt this run.
    targets.transition(lease.target_id, lease.run_id, 'cleaning')
    targets.finish(lease.target_id, lease.run_id)
    lease = targets.dispatch_next()
    assert lease.run_id == diagnostic
    targets.transition(lease.target_id, lease.run_id, 'cleaning')
    targets.finish(lease.target_id, lease.run_id)
    clock[0] = 11
    targets.enqueue(request('new-screen'))
    assert targets.dispatch_next().run_id == acceptance


def test_queue_idempotency_survives_completion_and_concurrent_intake():
    targets = registry()
    with ThreadPoolExecutor(max_workers=8) as pool:
        ids = list(pool.map(lambda _: targets.enqueue(request('same')), range(32)))
    assert len(set(ids)) == 1 and targets.pending() == [ids[0]]
    lease = targets.dispatch_next()
    targets.transition(lease.target_id, lease.run_id, 'cleaning')
    targets.finish(lease.target_id, lease.run_id)
    assert targets.enqueue(request('same')) == ids[0]
    assert targets.dispatch_next() is None
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        targets.enqueue(request('same', 'diagnostic_profiling'))


@pytest.mark.parametrize('failure', ['build_failed', 'smoke_failed', 'test_failed', 'contaminated', 'none', 'infra_failed'])
def test_failure_attribution_requires_cleanup_and_never_quarantines_peer(failure):
    targets = registry()
    targets.enqueue(request('run'))
    lease = targets.dispatch_next()
    targets.transition(lease.target_id, lease.run_id, 'admitting_building')
    with pytest.raises(ValueError, match='Cleanup'):
        targets.finish(lease.target_id, lease.run_id, failure)
    with pytest.raises(ValueError, match='Lease owner'):
        targets.transition(lease.target_id, 'other', 'cleaning')
    targets.transition(lease.target_id, lease.run_id, 'cleaning')
    targets.finish(lease.target_id, lease.run_id, failure)
    assert targets.snapshot('spark-team-a')['state'] == ('quarantined' if failure == 'infra_failed' else 'ready')
    assert targets.snapshot('spark-team-b')['state'] == 'ready'
    if failure == 'infra_failed':
        with pytest.raises(ValueError, match='readiness'):
            targets.unlock('spark-team-a', readiness_verified=False, reason='probe failed')
        targets.unlock('spark-team-a', readiness_verified=True, reason='local readiness probe passed')
        assert targets.snapshot('spark-team-a')['state'] == 'ready'


def test_gc_defers_discard_while_run_active_and_tears_down_unknown_build():
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', IMAGE)
    controller.start_run('v1', 'run1')
    assert controller.lifecycle('v1', 'discard', reason='next candidate', idem_key='discard') == []
    teardown = controller.finish_run('v1', 'run1', failure_class='build_failed')
    assert teardown['action'] == 'teardown_container'
    with pytest.raises(ValueError, match='acknowledgement'):
        controller.acknowledge_teardown('v1', 'run1', acknowledgement={'ack': False})
    gc = controller.acknowledge_teardown('v1', 'run1', acknowledgement={'ack': True})
    assert [d['action'] for d in gc] == ['gc_image'] and gc[0]['image_digest'] == IMAGE
    failed_build = controller.finish_run('v-no-image', 'failed-run', target_id='spark-team-b', failure_class='build_failed')
    assert failed_build['action'] == 'teardown_container' and 'image_digest' not in failed_build
    assert controller.acknowledge_teardown('v-no-image', 'failed-run', acknowledgement={'ack': True}) == []


def test_failed_image_waits_for_real_hash_ingest_and_raw_evidence_remains_guarded(tmp_path):
    from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore
    from test_lab_control_history import lineage
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    version = history.put_version(lineage())
    content = b'raw evidence retained on Spark'
    sha = hashlib.sha256(content).hexdigest()
    history.record_artifact(version, dict(name='trace', sha256=sha, size=len(content)))
    controller = LifecycleController(evidence_synced=history.all_artifacts_synced)
    controller.register_candidate(version, 'spark-team-a', IMAGE)
    controller.start_run(version, 'run')
    controller.finish_run(version, 'run', failure_class='smoke_failed')
    assert controller.acknowledge_teardown(version, 'run', acknowledgement={'ack': True}) == []
    assert not history.can_evict_evidence(version, sha)
    with pytest.raises(ValueError):
        history.acknowledge_artifact(version, sha, b'corrupted transfer')
    assert controller.collect_failed(version) == []
    history.acknowledge_artifact(version, sha, content)
    assert history.can_evict_evidence(version, sha)
    assert [d['action'] for d in controller.collect_failed(version)] == ['gc_image']


def test_lru_protects_baselines_frontier_and_shared_resources():
    controller = LifecycleController(evidence_synced=lambda _: False, candidate_cap=0)
    for index, label in enumerate(('baseline', 'frontier', 'base', 'cuda', 'warm_slot', 'model_pack', 'old')):
        digest = 'sha256:' + hashlib.sha256(label.encode()).hexdigest()
        controller.register_candidate(label, 'spark-team-a', digest, active_frontier=label == 'frontier',
                                      pinned_baseline=label == 'baseline')
        if label in {'base', 'cuda', 'warm_slot', 'model_pack'}:
            controller.protect_resource('spark-team-a', digest, kind=label)
    assert [d['version_id'] for d in controller.enforce_lru('spark-team-a')] == ['old']
    assert controller.lifecycle('baseline', 'discard', reason='RSI stale request', idem_key='base-drop') == []
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        controller.lifecycle('baseline', 'keep', reason='changed retry', idem_key='base-drop')


@pytest.fixture
def directive_mailbox(store, tmp_path, request):
    store.create_task(dict(task_id='gc', objective='offline lifecycle protocol', contract_id='star-deepseek-v2'))
    subjects = dict(stock=dict(kind='container_image', identity=dict(id=BASELINE_IMAGE)),
                    cache=dict(kind='container_image', identity=dict(id=IMAGE)))
    manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')
    task = lab_task(subjects)
    context = getattr(request, 'param', dict(version_id='v1', run_id='run1', target_id='spark-team-a'))
    task['extensions'] = {'factory.lab-control': {'context': context}}
    composed = manager.compose('gc', task)
    request_id = manager.send('gc', composed['package_id'], 'gc-protocol')['request_id']
    agent = LabAgent(manager.mailbox, name='spark-team-a', kind='operator', state=tmp_path / 'agent')
    agent.accept(request_id)
    evidence = tmp_path / 'samples.json'
    evidence.write_text('[50, 49, 23, 24]')
    agent.report(request_id, good_report(), {'samples': evidence})
    assert manager.report('gc', request_id)['valid']
    return manager, agent, request_id


def test_gc_uses_real_compose_send_report_question_answer_and_retries_once(directive_mailbox):
    manager, agent, request_id = directive_mailbox
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', IMAGE)
    directive = controller.lifecycle('v1', 'discard', reason='RSI rejected proposal', idem_key='discard')[0]
    posted = emit_directive(manager, 'gc', request_id, directive)
    assert emit_directive(manager, 'gc', request_id, directive) == posted
    assert manager.reply('gc', request_id, posted['question'])['state'] == 'pending'
    assert agent.auto_answer(request_id) == []  # Legacy agents never pretend to execute GC.
    executed = []
    def executor(value):
        executed.append(value)
        return {'ack': True, 'image_removed': value['image_digest']}
    assert consume_directives(agent, request_id, executor) == [posted['question']]
    assert consume_directives(agent, request_id, executor) == []
    answer = manager.reply('gc', request_id, posted['question'])
    assert answer['answer']['data']['ack'] is True and executed == [directive]
    assert manager.status('gc', request_id)['state'] == 'reported'


def test_gc_rejects_tags_wrong_target_unbound_digest_and_executor_failure(directive_mailbox):
    manager, agent, request_id = directive_mailbox
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', IMAGE)
    directive = controller.lifecycle('v1', 'discard', reason='drop', idem_key='discard')[0]
    with pytest.raises(ValueError, match='SHA-256'):
        validate_directive(dict(directive, image_digest='engine:latest; rm -rf /'))
    posted = emit_directive(manager, 'gc', request_id, directive)
    with pytest.raises(ValueError, match='another physical machine'):
        consume_directives(agent, request_id, lambda _: {'ack': True}, target_id='spark-team-b')
    with pytest.raises(ValueError, match='did not acknowledge'):
        consume_directives(agent, request_id, lambda _: {'ack': False})
    assert manager.reply('gc', request_id, posted['question'])['state'] == 'pending'
    consume_directives(agent, request_id, lambda _: {'ack': True})
    unbound = dict(directive, image_digest='sha256:' + '0' * 64, idem_key='bad-digest')
    emit_directive(manager, 'gc', request_id, unbound)
    with pytest.raises(ValueError, match='not bound'):
        consume_directives(agent, request_id, lambda _: {'ack': True})


@pytest.mark.parametrize('action,field,value', [
    ('teardown_container', 'run_id', 'another-active-run'),
    ('teardown_container', 'version_id', 'another-version'),
    ('gc_image', 'version_id', 'another-version'),
])
def test_directive_cannot_target_another_run_or_version_on_the_same_spark(directive_mailbox, action, field, value):
    manager, agent, request_id = directive_mailbox
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', IMAGE)
    if action == 'teardown_container':
        controller.start_run('v1', 'run1')
        directive = controller.finish_run('v1', 'run1')
    else:
        directive = controller.lifecycle('v1', 'discard', reason='RSI discard', idem_key='discard')[0]
    directive[field] = value
    posted = emit_directive(manager, 'gc', request_id, directive)
    executed = []
    with pytest.raises(ValueError, match='sealed execution context'):
        consume_directives(agent, request_id, lambda row: executed.append(row) or {'ack': True})
    assert executed == []
    assert manager.reply('gc', request_id, posted['question'])['state'] == 'pending'


@pytest.mark.parametrize('directive_mailbox', [{}, {'version_id': 'v1', 'target_id': 'spark-team-a'}], indirect=True)
def test_directive_refuses_missing_sealed_execution_context(directive_mailbox):
    manager, agent, request_id = directive_mailbox
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', IMAGE)
    controller.start_run('v1', 'run1')
    directive = controller.finish_run('v1', 'run1')
    posted = emit_directive(manager, 'gc', request_id, directive)
    executed = []
    with pytest.raises(ValueError, match='sealed execution context'):
        consume_directives(agent, request_id, lambda row: executed.append(row) or {'ack': True})
    assert executed == []
    assert manager.reply('gc', request_id, posted['question'])['state'] == 'pending'


def test_gc_cannot_delete_the_baseline_subject_of_a_valid_request(directive_mailbox):
    manager, agent, request_id = directive_mailbox
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('v1', 'spark-team-a', BASELINE_IMAGE)
    directive = controller.lifecycle('v1', 'discard', reason='mismatched image identity', idem_key='wrong-image')[0]
    posted = emit_directive(manager, 'gc', request_id, directive)
    executed = []
    with pytest.raises(ValueError, match='not bound'):
        consume_directives(agent, request_id, lambda row: executed.append(row) or {'ack': True})
    assert executed == []
    assert manager.reply('gc', request_id, posted['question'])['state'] == 'pending'


def test_verified_source_version_can_promote_without_a_docker_image():
    controller = LifecycleController(evidence_synced=lambda _: False)
    controller.register_candidate('native-version', 'spark-team-a')
    assert controller.current_image('native-version') is None
    assert controller.lifecycle('native-version', 'promote', reason='verified acceptance', idem_key='promote') == []
    assert controller.enforce_lru('spark-team-a') == []
