"""History/verdict checks use real immutable packages, blobs and report ingestion."""
from copy import deepcopy
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import sqlite3
from threading import Barrier

import pytest

from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.lab_control.history import (
    HistoryStore, SQLiteHistoryStore, compatibility_problems, digest, version_id,
)
from jiuwenswarm.factory.lab_control.interfaces import LabFeedback
from jiuwenswarm.factory.lab_control.verification import (
    ReportVerifier, evidence_plan_digest, paired_deltas, telemetry_problems,
)


def lineage(**overrides):
    value = dict(team_id='team-a', target_id='spark-team-a', plan_version='plan-1',
                 test_graph_rev='graph-1', knowledge_rev='knowledge-1', release_digest='a' * 64,
                 engine=dict(source_base_commit='b' * 40, source_head_tree='c' * 40,
                             patch_sha256='d' * 64, image_manifest_digest='e' * 64, executable_sha256='f' * 64),
                 model=dict(checkpoint_revision='checkpoint-1', pack_members_sha256='1' * 64,
                            chat_template_sha256='2' * 64, effective_compute_dtype='W=NVFP4,A=Q8,KV=F16'),
                 contract_sha256='3' * 64,
                 runtime=dict(target_profile='spark-gb10', cache_state='warm_mmap', driver_cuda_os='pinned-1',
                              launch_digest='4' * 64),
                 workload=dict(digest='5' * 64), tool_versions=dict(ifbench='pinned-1'))
    value.update(overrides)
    return value


def test_history_is_durable_canonical_and_idempotent(tmp_path):
    path = tmp_path / 'history.sqlite'
    history = SQLiteHistoryStore(path)
    assert isinstance(history, HistoryStore)
    first = history.put_version(lineage())
    assert first == history.put_version(dict(reversed(list(lineage().items()))))
    reopened = SQLiteHistoryStore(path)
    assert reopened.get_version(first)['version_id'] == first
    changed = lineage(knowledge_rev='knowledge-2')
    assert version_id(changed) != first
    with pytest.raises(ValueError, match='canonical lineage'):
        reopened.put_version(dict(changed, version_id=first))
    history.pin_baseline('scale-patched', first)
    assert reopened.get_baseline('scale-patched')['version_id'] == first
    assert reopened.is_pinned_baseline(first)
    history.idempotency_put('scheduler', 'same', {'commit': 'a'}, {'ack': True})
    assert reopened.idempotency_get('scheduler', 'same', {'commit': 'a'}) == {'ack': True}
    with pytest.raises(ValueError, match='IDEMPOTENCY_CONFLICT'):
        reopened.idempotency_get('scheduler', 'same', {'commit': 'b'})


def test_concurrent_image_binding_selects_one_immutable_digest(tmp_path):
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    version = history.put_version(lineage())
    images = ['sha256:' + digit * 64 for digit in '12']
    start = Barrier(2)

    def bind(image):
        peer = SQLiteHistoryStore(history.path)
        start.wait(timeout=10)
        try:
            peer.record_image(version, image)
        except ValueError as exc:
            assert 'image identity' in str(exc)
            return None
        return image

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(bind, images))
    assert results.count(None) == 1
    winner = history.get_image(version)
    assert winner in images and winner in results
    history.record_image(version, winner)
    assert SQLiteHistoryStore(history.path).get_image(version) == winner


def test_legacy_ambiguous_images_are_retained_and_isolated(tmp_path):
    path = tmp_path / 'legacy.sqlite'
    old_version = version_id(lineage())
    images = ['sha256:' + digit * 64 for digit in '123']
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE images(version TEXT, target TEXT, digest TEXT, PRIMARY KEY(version,digest))')
        db.executemany('INSERT INTO images VALUES (?,?,?)',
                       [(old_version, 'spark-team-a', image) for image in images[:2]])
    history = SQLiteHistoryStore(path)
    assert history.put_version(lineage()) == old_version
    with pytest.raises(ValueError, match='Conflicting stored image bindings'):
        history.get_image(old_version)
    with pytest.raises(ValueError, match='Conflicting stored image bindings'):
        history.record_image(old_version, images[0])
    assert all(history.is_pinned_image('spark-team-a', image) for image in images[:2])
    healthy = history.put_version(lineage(release_digest='b' * 64))
    history.record_image(healthy, images[2])
    assert history.get_image(healthy) == images[2]
    with sqlite3.connect(path) as db, pytest.raises(sqlite3.IntegrityError, match='conflicting image binding'):
        db.execute('INSERT OR IGNORE INTO images VALUES (?,?,?)', (healthy, 'spark-team-a', images[0]))


def test_one_proposal_keeps_multiple_purposes_and_repeat_requests(tmp_path):
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    version = history.put_version(lineage())
    for request, purpose in [('r1', 'fast_screening'), ('r2', 'diagnostic_profiling'),
                             ('r3', 'acceptance_validation'), ('r4', 'fast_screening')]:
        history.put_feedback(version, 'same-proposal', {'purpose': purpose}, request_id=request)
    assert history.get_feedback(version, 'same-proposal') == {'purpose': 'fast_screening'}
    with pytest.raises(ValueError, match='immutable'):
        history.put_feedback(version, 'same-proposal', {'purpose': 'diagnostic_profiling'}, request_id='r1')


@pytest.mark.parametrize('section,key,value', [
    ('model', 'chat_template_sha256', '9' * 64),
    ('model', 'effective_compute_dtype', 'F32'),
    ('model', 'checkpoint_revision', 'different'),
    ('runtime', 'cache_state', 'cold'),
    ('runtime', 'target_profile', 'other-target'),
    ('tool_versions', 'ifbench', 'other-version'),
])
def test_baseline_compatibility_checks_real_lineage_fields(section, key, value):
    baseline, candidate = lineage(), lineage()
    candidate[section][key] = value
    assert compatibility_problems(candidate, baseline, paired=True)


def test_paired_speedups_require_same_physical_spark():
    candidate, baseline = lineage(target_id='spark-team-b'), lineage()
    assert compatibility_problems(candidate, baseline, paired=False) == []
    assert 'same physical target' in compatibility_problems(candidate, baseline, paired=True)[0]


def test_evidence_eviction_requires_actual_factory_sha256_ack(tmp_path):
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    version = history.put_version(lineage())
    data = b'raw local trace; never discard before Factory has it'
    sha256 = hashlib.sha256(data).hexdigest()
    reference = dict(name='trace.nsys-rep', sha256=sha256, size=len(data), ingest_ack=True)
    history.record_artifact(version, reference)
    assert not history.can_evict_evidence(version, sha256)
    with pytest.raises(ValueError, match='eviction is forbidden'):
        history.acknowledge_artifact(version, sha256, b'corrupt copy')
    factory_copy = tmp_path / 'factory-trace'
    factory_copy.write_bytes(data)
    assert history.acknowledge_artifact(version, sha256, factory_copy)['ingest_ack']
    assert history.all_artifacts_synced(version)
    assert SQLiteHistoryStore(history.path).can_evict_evidence(version, sha256)


@pytest.mark.parametrize('entry', [
    {'status': 'unavailable', 'value': 0, 'reason': 'no hook'},
    {'status': 'ok', 'value': None},
    {'status': 'ok', 'value': float('nan')},
    {'status': 'not_applicable', 'value': None},
    {'status': 'missing', 'value': None},
])
def test_telemetry_never_turns_unavailable_into_zero(entry):
    assert telemetry_problems({'L3.step': entry}, {'L3.step': {'status': 'unavailable'}})


def test_telemetry_preserves_finite_structured_measurements():
    rows = {'memory.layers': dict(status='ok', value={'layers': [1.5, 2.5]})}
    assert telemetry_problems(rows, {}) == []
    rows['memory.layers']['value']['layers'][0] = float('inf')
    assert telemetry_problems(rows, {})


@pytest.fixture
def loop(store, tmp_path):
    contract_path = tmp_path / 'control-contract.json'
    contract = json.loads((Path(__file__).resolve().parents[2] /
                           'jiuwenswarm/factory/contracts/star-deepseek-v2.json').read_text())
    contract['extensions'] = {'factory.lab-control': {
        'thresholds': {'client_ttft_ms': {'max': 100, 'min_speedup': 1.1}}, 'thresholds_frozen': True}}
    contract['measurement']['protocol']['repeats'] = 2
    contract_path.write_text(json.dumps(contract), encoding='utf-8')
    store.create_task(dict(task_id='control', objective='real offline report verification', contract_id=str(contract_path)))
    manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')
    agent = LabAgent(manager.mailbox, 'spark-team-a', 'operator', 'spark-gb10')
    history = SQLiteHistoryStore(tmp_path / 'history.sqlite')
    verifier = ReportVerifier(history)
    subjects = {}
    for name, executable in [('base', 'a' * 64), ('candidate', 'a' * 64)]:
        attempt = store.create_attempt('control', dict(kind='build', idem_key=name, fingerprint=name, request={}))
        store.put_artifact('control', attempt['attempt_id'] + ':receipt',
                           json.dumps(dict(delivery='native', executable=dict(sha256=executable))).encode(),
                           'application/json', attempt['attempt_id'])
        store.transition_attempt('control', attempt['attempt_id'], 'running')
        store.transition_attempt('control', attempt['attempt_id'], 'succeeded')
        subjects[name] = dict(kind='native_build', identity=dict(executable_sha256=executable),
                              build_attempt_id=attempt['attempt_id'])
    pack = tmp_path / 'model.gguf'
    pack.write_bytes(b'GGUF-local-offline-fixture')
    release = manager.release('control', pack_files=[pack])
    sequence = []

    def run(purpose='fast_screening', baseline=None, mutate_evidence=None, mutate_report=None,
            mutate_lineage=None, profile_only=False, corrupt_attachment=False, wrong_admission=False,
            mutate_task=None, without_attachments=False, before_verify=None):
        proposal = 'proposal-' + str(len(sequence))
        sequence.append(proposal)
        draft = manager.draft_task('control', {'A': 'base', 'C1': 'candidate'}, subjects)
        task = draft['lab_task']
        task['lab_task_id'] = proposal
        task['purpose'] = purpose
        task['tests'] = [dict(id='smoke', check='gate_unset_parity', arms=['C1']),
                         dict(id='speed', measure=['client_ttft_ms'], arms=['A', 'C1'], requests=['p512'],
                              compare=dict(base='A', candidate='C1', rounds=2))]
        policy = dict(schema='factory.lab-control-plan/1', purpose=purpose, plan_version='plan-1',
                      thresholds=contract['extensions']['factory.lab-control']['thresholds'],
                      phase_caps=dict(admit_build_s=10, smoke_s=10, benchmark_s=10, profile_s=10),
                      smoke_gate=dict(tests=['smoke'], early_abort=True),
                      passes=[dict(id='smoke', test_ids=['smoke'], profiled=False),
                              dict(id='profile' if profile_only else 'scored', test_ids=['speed'], profiled=profile_only)],
                      context=dict(run_id='run-' + proposal),
                      expected_telemetry={'L3.step': {'status': 'unavailable', 'required_hooks': ['step_hook']}})
        policy['plan_sha256'] = evidence_plan_digest(policy)
        task['extensions'] = {'factory.lab-control': policy}
        task['deliverables'] = dict(raw_samples=True, files=[dict(name='control-evidence.json')])
        _, contract_sha = manager._contract(store.get_task('control'), None)
        candidate = lineage(contract_sha256=contract_sha, release_digest=release['release_digest'])
        candidate['engine']['executable_sha256'] = 'a' * 64
        if mutate_lineage:
            mutate_lineage(candidate)
        version = history.put_version(candidate)
        policy['context'].update(version_id=version, target_id=candidate['target_id'], proposal_id=proposal)
        if baseline:
            base = history.get_baseline(baseline)
            policy['context'].update(baseline_version_id=base['version_id'], baseline_release_digest=base['release_digest'])
        if mutate_task:
            mutate_task(task)
        policy['plan_sha256'] = evidence_plan_digest(policy)
        package = manager.compose('control', task, release=release['release_digest'])
        sent = manager.send('control', package['package_id'], proposal)
        request = sent['request_id']
        agent.accept(request)
        assert agent.admit(request, verify=True)['decision'] == 'admitted'
        evidence = dict(schema='factory.lab-control-evidence/1', version_id=version, target_id=candidate['target_id'],
                        run_id=policy['context']['run_id'],
                        proposal_id=proposal, plan_sha256=evidence_plan_digest(policy), failure_class='none', readiness='ready',
                        telemetry={'L3.step': dict(status='unavailable', value=None, reason='step_hook not instrumented')})
        if baseline:
            base = history.get_baseline(baseline)
            evidence['paired_samples'] = [
                dict(test_id='speed', metric='client_ttft_ms', request='p512', repeat=index,
                     base_arm='A', candidate_arm='C1', baseline_version_id=base['version_id'],
                     base_release_digest=base['release_digest'], base_execution_id=f'{proposal}-base-{index}',
                     candidate_execution_id=f'{proposal}-candidate-{index}', base=50 + index, candidate=25 + index,
                     profiled=False, order='AB' if index == 0 else 'BA') for index in range(2)]
        if mutate_evidence:
            mutate_evidence(evidence)
        raw = tmp_path / (proposal + '.json')
        raw.write_text(json.dumps(evidence), encoding='utf-8')
        report = dict(outcome='completed', summary='Measured offline fixture through the real mailbox',
                      results=[dict(test_id='speed', arm='A', request='p512', metric='client_ttft_ms', unit='ms', samples=[50, 51]),
                               dict(test_id='speed', arm='C1', request='p512', metric='client_ttft_ms', unit='ms', samples=[25, 26])],
                      checks=[dict(test_id='smoke', check='gate_unset_parity', arm='C1', verdict='pass')])
        if mutate_report:
            mutate_report(report)
        if wrong_admission:
            attached = manager.mailbox.attach(request, raw, 'control-evidence.json', 'application/json')
            filled = agent.complete_report(request, report, [attached])
            filled['admission']['release_digest'] = '0' * 64
            # Untrusted Lab peers can post malformed evidence; Manager must reject it.
            manager.mailbox.post(request, 'lab', 'report', filled, [attached])
        else:
            message = agent.report(request, report, {} if without_attachments else {'control-evidence.json': raw})
            if corrupt_attachment:
                cached = manager.mailbox.file_path(request, message['files'][0])
                cached.chmod(0o644)
                cached.write_bytes(b'x' * cached.stat().st_size)
        if before_verify:
            before_verify()
        feedback = verifier.verify(manager, 'control', request, version_id=version,
                                   request=dict(proposal_id=proposal, team_id='team-a', purpose=purpose, baseline_ref=baseline))
        LabFeedback.from_dict(feedback)
        return feedback

    return run, history, verifier


def test_real_ingest_historical_screening_never_promotes(loop):
    run, history, verifier = loop
    initial = run()
    assert initial['report_validity'] == 'valid'
    assert initial['acceptance_verdict'] == 'inconclusive'
    history.pin_baseline('reference', initial['version_id'])
    feedback = run(baseline='reference')
    assert feedback['acceptance_verdict'] == 'screening_pass'
    assert feedback['comparison_mode'] == 'historical'
    assert feedback['telemetry']['L3.step']['value'] is None
    assert feedback['artifact_refs'] and all(row['ingest_ack'] for row in feedback['artifact_refs'])
    assert verifier.last_problems == []


def test_partial_retry_preserves_latest_complete_baseline_measurements(loop):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    # The newer complete sample is slower but still within the configured absolute bound.
    run(mutate_report=lambda report: report['results'][1].update(samples=[75, 76]))
    def partial(report):
        report.update(outcome='partial', results=[], not_run=[dict(test_id='speed', reason='cancelled')])
    interrupted = run(mutate_report=partial)
    assert history.get_feedback(initial['version_id']) == interrupted
    assert interrupted['acceptance_verdict'] == 'inconclusive'
    feedback = run(baseline='reference')
    assert feedback['comparison_mode'] == 'historical', verifier.last_problems
    cell = feedback['baseline_deltas']['client_ttft_ms/p512/speed/C1']
    assert (cell['base'], cell['candidate']) == (75.5, 25.5)
    assert history.get_feedback(initial['version_id'], interrupted['proposal_id']) == interrupted
    isolated = run(mutate_report=partial, mutate_lineage=lambda line: line.update(target_id='spark-team-b'))
    assert history.get_measurements(isolated['version_id']) == []


def test_diagnostic_profile_has_no_scored_thresholds_or_promotion(loop):
    run, _, verifier = loop
    feedback = run(purpose='diagnostic_profiling', profile_only=True)
    assert feedback['acceptance_verdict'] == 'diagnostic_only'
    assert feedback['comparison_mode'] == 'none'
    assert verifier.last_problems == []


def test_real_report_paired_acceptance_and_exact_samples(loop):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    passed = run('acceptance_validation', baseline='reference')
    assert passed['acceptance_verdict'] == 'pass'
    assert passed['baseline_deltas']['client_ttft_ms/p512/speed/C1']['pairs'] == 2
    refused = run('acceptance_validation', baseline='reference',
                  mutate_evidence=lambda e: e['paired_samples'][0].update(candidate=7))
    assert refused['acceptance_verdict'] == 'inconclusive'
    assert any('raw report samples' in problem for problem in verifier.last_problems)


@pytest.mark.parametrize('field', ['telemetry', 'failure_class', 'readiness'])
def test_acceptance_requires_explicit_control_status_fields(loop, field):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    feedback = run('acceptance_validation', baseline='reference',
                   mutate_task=lambda task: task['extensions']['factory.lab-control'].update(expected_telemetry={}),
                   mutate_evidence=lambda evidence: evidence.pop(field))
    assert feedback['report_validity'] == 'invalid'
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert feedback['machine_readiness'] == 'degraded'
    assert any(field in problem for problem in verifier.last_problems)


@pytest.mark.parametrize('mutation', [
    lambda e: e.update(paired_samples=[]),
    lambda e: e['paired_samples'][0].update(profiled=True),
    lambda e: e['paired_samples'][0].update(base_release_digest='0' * 64),
    lambda e: e['paired_samples'][1].update(base_execution_id=e['paired_samples'][0]['base_execution_id']),
    lambda e: e['paired_samples'][1].update(order='AB'),
    lambda e: e['paired_samples'][0].pop('repeat'),
    lambda e: e['paired_samples'][0].update(metric=[]),
])
def test_acceptance_rejects_unpaired_profiled_or_misattributed_evidence(loop, mutation):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    feedback = run('acceptance_validation', baseline='reference', mutate_evidence=mutation)
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert verifier.last_problems


def test_acceptance_binds_baseline_subject_to_historical_engine(loop):
    run, history, verifier = loop
    initial = run(mutate_lineage=lambda line: line['engine'].update(executable_sha256='d' * 64))
    history.pin_baseline('different-engine', initial['version_id'])
    feedback = run('acceptance_validation', baseline='different-engine')
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert any('immutable engine identity' in problem for problem in verifier.last_problems)


@pytest.mark.parametrize('better,expected', [('higher', 2.0), ('lower', 0.5)])
def test_paired_speedup_direction_comes_from_contract(better, expected):
    baseline = dict(lineage(), version_id=version_id(lineage()))
    test = dict(id='speed', arms=['A', 'C'], measure=['rate'], compare=dict(base='A', candidate='C'))
    package = dict(lab_task=dict(tests=[test], extensions={'factory.lab-control': {
        'passes': [dict(test_ids=['speed'], profiled=False)]}}),
        contract=dict(document=dict(measurement=dict(metrics=dict(rate=dict(better=better)), protocol=dict(repeats=2)))))
    report = dict(results=[dict(test_id='speed', metric='rate', arm='A', samples=[10, 20]),
                           dict(test_id='speed', metric='rate', arm='C', samples=[20, 40])])
    evidence = dict(paired_samples=[dict(test_id='speed', metric='rate', base_arm='A', candidate_arm='C',
        baseline_version_id=baseline['version_id'], base_release_digest=baseline['release_digest'],
        base_execution_id=f'base-{index}', candidate_execution_id=f'candidate-{index}', repeat=index,
        base=10 * (index + 1), candidate=20 * (index + 1), profiled=False, order='AB' if index == 0 else 'BA')
        for index in range(2)])
    deltas, problems = paired_deltas(report, package, evidence, baseline)
    assert problems == []
    assert deltas['rate/all/speed/C']['speedup'] == expected


@pytest.mark.parametrize('mutation', [
    lambda e: e.update(target_id='spark-team-b'),
    lambda e: e.update(proposal_id='other'),
    lambda e: e.update(plan_sha256='0' * 64),
    lambda e: e.update(run_id='old-run'),
    lambda e: e['telemetry']['L3.step'].update(value=0),
    lambda e: e['telemetry'].update({'invalid metric id': {'status': 'ok', 'value': 1}}),
])
def test_verified_attachment_still_rejects_control_identity_or_telemetry_errors(loop, mutation):
    run, _, verifier = loop
    feedback = run(mutate_evidence=mutation)
    assert feedback['report_validity'] == 'invalid'
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert feedback['machine_readiness'] == 'degraded'
    assert verifier.last_problems


def test_verifier_detects_missing_candidate_arm_upstream_does_not(loop):
    run, _, verifier = loop
    feedback = run(mutate_report=lambda r: r['results'].pop())
    assert feedback['report_validity'] == 'invalid'
    assert any('missing cell' in problem for problem in verifier.last_problems)


def test_screening_requires_all_declared_repeats_for_each_measured_arm(loop):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    def omit_one_candidate_repeat(report):
        report['results'][1]['samples'].pop()

    feedback = run(baseline='reference', mutate_report=omit_one_candidate_repeat,
                   mutate_task=lambda task: task['tests'][1].update(repeats=2))
    assert feedback['report_validity'] == 'invalid'
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert any('speed/C1/client_ttft_ms/p512' in problem and 'repeat' in problem
               for problem in verifier.last_problems)


@pytest.mark.parametrize('failure', ['corrupt_attachment', 'wrong_admission'])
def test_verifier_delegates_real_digest_and_admission_rejection(loop, failure):
    run, history, verifier = loop
    feedback = run(**{failure: True})
    assert feedback['report_validity'] == 'invalid'
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert not history.all_artifacts_synced(feedback['version_id'])
    assert any('digest' in problem for problem in verifier.last_problems)


@pytest.mark.parametrize('failure,readiness,verdict', [
    ('build_failed', 'ready', 'fail'), ('smoke_failed', 'ready', 'fail'),
    ('test_failed', 'ready', 'fail'), ('contaminated', 'ready', 'inconclusive'),
    ('infra_failed', 'quarantined', 'fail'),
])
def test_report_failure_dimensions_are_orthogonal(loop, failure, readiness, verdict):
    run, _, _ = loop
    feedback = run(mutate_evidence=lambda e: e.update(failure_class=failure))
    assert feedback['report_validity'] == 'valid'
    assert feedback['failure_class'] == failure
    assert feedback['machine_readiness'] == readiness
    assert feedback['acceptance_verdict'] == verdict


@pytest.mark.parametrize('repeat_field', ['test_repeats', 'compare_rounds'])
def test_acceptance_enforces_sealed_test_repeats_above_contract_minimum(loop, repeat_field):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    def require_more_repeats(task):
        if repeat_field == 'test_repeats':
            task['tests'][1]['repeats'] = 5
        else:
            task['tests'][1]['compare']['rounds'] = 5
    feedback = run('acceptance_validation', baseline='reference', mutate_task=require_more_repeats)
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert any('5 required' in problem for problem in verifier.last_problems)


def test_later_passing_test_cannot_hide_earlier_failure_of_same_metric(loop):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    def another_scored_test(task):
        task['tests'].append(dict(deepcopy(task['tests'][1]), id='speed-later'))
        task['extensions']['factory.lab-control']['passes'][1]['test_ids'].append('speed-later')
    def split_results(report):
        later = [dict(deepcopy(row), test_id='speed-later') for row in report['results']]
        report['results'][1]['samples'] = [101, 102]  # Both frozen latency and speedup limits fail here.
        report['results'].extend(later)
    def split_pairs(evidence):
        later = [dict(deepcopy(row), test_id='speed-later', base_execution_id=row['base_execution_id'] + '-later',
                      candidate_execution_id=row['candidate_execution_id'] + '-later')
                 for row in evidence['paired_samples']]
        for row in evidence['paired_samples']:
            row['candidate'] = 101 + row['repeat']
        evidence['paired_samples'].extend(later)
    feedback = run('acceptance_validation', baseline='reference', mutate_task=another_scored_test,
                   mutate_report=split_results, mutate_evidence=split_pairs)
    assert feedback['acceptance_verdict'] == 'fail'
    assert len(feedback['baseline_deltas']) == 2
    assert any('violates frozen threshold' in problem for problem in verifier.last_problems)


def test_fully_covered_higher_repeat_count_is_accepted(loop):
    run, history, verifier = loop
    initial = run()
    history.pin_baseline('reference', initial['version_id'])
    def require_more_repeats(task):
        task['tests'][1]['repeats'] = 5
        task['tests'][1]['compare']['rounds'] = 5
    def report_five(report):
        report['results'][0]['samples'] = list(range(50, 55))
        report['results'][1]['samples'] = list(range(25, 30))
    def pair_five(evidence):
        sample = evidence['paired_samples'][0]
        evidence['paired_samples'] = [dict(sample, repeat=index, base=50 + index, candidate=25 + index,
            base_execution_id=f'base-{index}', candidate_execution_id=f'candidate-{index}',
            order='AB' if index % 2 == 0 else 'BA') for index in range(5)]
    feedback = run('acceptance_validation', baseline='reference', mutate_task=require_more_repeats,
                   mutate_report=report_five, mutate_evidence=pair_five)
    assert feedback['acceptance_verdict'] == 'pass', verifier.last_problems
    assert feedback['baseline_deltas']['client_ttft_ms/p512/speed/C1']['pairs'] == 5


def test_screening_thresholds_do_not_pool_different_candidate_arms(loop):
    run, history, verifier = loop
    def add_candidate(task):
        task['arms']['C2'] = dict(subject='candidate')
        for test in task['tests']:
            test['arms'].append('C2')
    def divergent_results(report):
        report['results'].append(dict(report['results'][1], arm='C2', samples=[150, 150]))
        report['checks'].append(dict(report['checks'][0], arm='C2'))
    def baseline_results(report):
        report['results'].append(dict(report['results'][1], arm='C2', samples=[25, 26]))
        report['checks'].append(dict(report['checks'][0], arm='C2'))
    initial = run(mutate_task=add_candidate, mutate_report=baseline_results)
    history.pin_baseline('reference', initial['version_id'])
    feedback = run(baseline='reference', mutate_task=add_candidate, mutate_report=divergent_results)
    assert feedback['acceptance_verdict'] == 'fail'
    assert feedback['failure_class'] == 'test_failed'
    assert any('violates frozen threshold' in problem for problem in verifier.last_problems)


def test_feedback_artifact_refs_belong_only_to_current_request(loop):
    run, history, _ = loop
    first, second = run(), run()
    assert len(first['artifact_refs']) == len(second['artifact_refs']) == 1
    assert first['artifact_refs'][0]['artifact_id'] != second['artifact_refs'][0]['artifact_id']
    assert len(history.artifacts(second['version_id'])) == 2
    failed = run(mutate_report=lambda report: report.update(outcome='failed'), without_attachments=True)
    assert failed['report_validity'] == 'invalid' and failed['artifact_refs'] == []
    assert history.all_artifacts_synced(failed['version_id'])  # Does not grant this run an ACK.


@pytest.mark.parametrize('samples', [[10 ** 1000, 10 ** 1000], [1e308, 1e308]])
def test_malformed_numeric_samples_return_invalid_feedback_instead_of_crashing(loop, samples):
    run, _, verifier = loop
    feedback = run(mutate_report=lambda report: report['results'][1].update(samples=samples))
    assert feedback['report_validity'] == 'invalid'
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert any('finite' in problem for problem in verifier.last_problems)


def test_overflowing_paired_ratio_cannot_create_infinite_speedup(loop):
    run, history, verifier = loop
    first = run()
    history.pin_baseline('reference', first['version_id'])
    def tiny_candidate(report):
        report['results'][0]['samples'] = [10, 10]
        report['results'][1]['samples'] = [1e-308, 1e-308]
    def matching_pairs(evidence):
        for row in evidence['paired_samples']:
            row.update(base=10, candidate=1e-308)
    feedback = run('acceptance_validation', baseline='reference', mutate_report=tiny_candidate,
                   mutate_evidence=matching_pairs)
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert feedback['baseline_deltas'] == {}
    assert any('finite' in problem for problem in verifier.last_problems)


def test_historical_comparison_uses_dispatched_baseline_even_after_alias_changes(loop):
    run, history, verifier = loop
    first = run()
    second = run(mutate_lineage=lambda line: line.update(knowledge_rev='second-baseline'),
                 mutate_report=lambda report: report['results'][1].update(samples=[75, 76]))
    history.pin_baseline('reference', first['version_id'])
    feedback = run(baseline='reference',
                   before_verify=lambda: history.pin_baseline('reference', second['version_id']))
    assert feedback['acceptance_verdict'] == 'screening_pass', verifier.last_problems
    assert feedback['baseline_deltas']['client_ttft_ms/p512/speed/C1']['base'] == 25.5


@pytest.mark.parametrize('field,value', [
    ('version_id', 'ver-other'), ('target_id', 'spark-team-b'), ('proposal_id', 'other-proposal'),
])
def test_verifier_context_must_match_selected_history_and_request(loop, field, value):
    run, _, verifier = loop
    feedback = run(mutate_task=lambda task: task['extensions']['factory.lab-control']['context'].update({field: value}))
    assert feedback['report_validity'] == 'invalid'
    assert any('context/' + field in problem for problem in verifier.last_problems)


def test_historical_screening_requires_baseline_for_every_requested_cell(loop):
    run, history, verifier = loop
    first = run()
    history.pin_baseline('reference', first['version_id'])
    def add_requested_test(task):
        task['tests'].append(dict(deepcopy(task['tests'][1]), id='new-speed-test'))
        task['extensions']['factory.lab-control']['passes'][1]['test_ids'].append('new-speed-test')
    def add_results(report):
        report['results'].extend(dict(deepcopy(row), test_id='new-speed-test') for row in list(report['results']))
    feedback = run(baseline='reference', mutate_task=add_requested_test, mutate_report=add_results)
    assert feedback['acceptance_verdict'] == 'inconclusive'
    assert any('new-speed-test' in problem and 'baseline' in problem for problem in verifier.last_problems)
