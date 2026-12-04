"""Offline CPU stand-in: real source, OCI bytes, HTTP/mailbox, agent and evidence.

The toy engine calculates sum-of-squares. Its baseline loops and its candidate
uses the equivalent formula. Timings are measured by the command subprocess;
none of these tests claim a Docker, GPU, Spark or production ifbench execution.
"""
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest

from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.lab_control.history import SQLiteHistoryStore
from jiuwenswarm.factory.lab_control.interfaces import LabFeedback
from jiuwenswarm.factory.lab_control.lifecycle import consume_directives
from jiuwenswarm.factory.lab_control.planning import PlanBuilder
from jiuwenswarm.factory.lab_control.service import LabControl
from jiuwenswarm.factory.lab_control.targets import Target, TargetRegistry

from test_lab_control_history import lineage
from test_lab_control_policy import loop_request, policy_setup  # noqa: F401
from test_lab_release import oci_layout


BASE = b'def run(n):\n    return sum(i * i for i in range(n))\n'
CANDIDATE = b'def run(n):\n    return n * (n - 1) * (2 * n - 1) // 6\n'
RUNNER = r'''
import json, runpy, sys, time, tracemalloc
from pathlib import Path
from jiuwenswarm.factory.lab_build import _unpack, _mirror, _checkout
from jiuwenswarm.factory.lab_control.verification import evidence_plan_digest

package = json.loads(Path(sys.argv[1]).read_text())
out = Path(sys.argv[2])
payloads = json.loads(Path(sys.argv[3]).read_text())
mode = sys.argv[4]
plan = package['lab_task']['extensions']['factory.lab-control']
context = plan['context']
functions = {}
for name, payload in payloads.items():
    files = out / ('unpacked-' + name)
    files.mkdir()
    doc = _unpack(Path(payload['path']), files)
    spec = doc['source']
    assert spec['head_tree'] == package['subjects'][name]['identity']['head_tree']
    seconds = {}
    mirror = _mirror(out / 'source-cache', spec, files, seconds)
    checkout = out / ('source-' + name)
    _checkout(mirror, spec, files, checkout, seconds)
    functions[name] = runpy.run_path(str(checkout / 'engine.py'))['run']

results, checks, paired, executions = [], [], [], []
profile_tests = {test_id for run in plan['passes'] if run['profiled'] for test_id in run['test_ids']}
def execute(arm, test_id, repeat):
    fn = functions[package['lab_task']['arms'][arm]['subject']]
    started = time.perf_counter_ns()
    value = fn(20000)
    duration = max(1, time.perf_counter_ns() - started)
    assert value == 20000 * 19999 * 39999 // 6
    identity = f'{context["run_id"]}-{test_id}-{repeat}-{arm}'
    executions.append(dict(id=identity, result=value, elapsed_ns=duration, profiled=tracemalloc.is_tracing()))
    return 20000 * 1e9 / duration, identity

for test in package['lab_task']['tests']:
    if test['id'] in profile_tests:
        tracemalloc.start()
    else:
        tracemalloc.stop()
    if 'check' in test:
        for arm in test['arms']:
            fn = functions[package['lab_task']['arms'][arm]['subject']]
            if test['check'] == 'smoke':
                passed = all(fn(n) == sum(i*i for i in range(n)) for n in (0, 3, 100))
            elif test['check'] == 'memory':
                was_tracing = tracemalloc.is_tracing()
                if not was_tracing:
                    tracemalloc.start()
                fn(100)
                passed = tracemalloc.get_traced_memory()[1] < 32 * 1024 * 1024
                if not was_tracing:
                    tracemalloc.stop()
            else:
                raise ValueError('Unimplemented registered check')
            checks.append(dict(test_id=test['id'], check=test['check'], arm=arm,
                               verdict='pass' if passed else 'fail'))
    for metric in test.get('measure', []):
        for request in test.get('requests') or [None]:
            values = {arm: [] for arm in test['arms']}
            compare = test.get('compare')
            repeats = test.get('repeats', 2)
            for repeat in range(repeats):
                order_name = ('AB' if package['contract']['document']['measurement']['protocol']['order'] == 'AB'
                              or repeat % 2 == 0 else 'BA')
                order = test['arms'] if order_name == 'AB' else list(reversed(test['arms']))
                ids = {}
                for arm in order:
                    measured, ids[arm] = execute(arm, test['id'], repeat)
                    values[arm].append(measured)
                if compare:
                    base, candidate = compare['base'], compare['candidate']
                    paired.append(dict(test_id=test['id'], metric=metric, request=request, repeat=repeat,
                        base_arm=base, candidate_arm=candidate, base=values[base][-1], candidate=values[candidate][-1],
                        base_execution_id=ids[base], candidate_execution_id=ids[candidate],
                        baseline_version_id=context['baseline_version_id'],
                        base_release_digest=context['baseline_release_digest'], profiled=tracemalloc.is_tracing(),
                        order=order_name))
            for arm in test['arms']:
                row = dict(test_id=test['id'], arm=arm, metric=metric, samples=values[arm],
                           unit=package['contract']['document']['measurement']['metrics'][metric]['unit'])
                if request is not None:
                    row['request'] = request
                results.append(row)
telemetry = {name: dict(status=expected['status'], value=None if expected['status']=='unavailable' else 1,
                       reason='No T3 hooks in this offline toy engine' if expected['status']=='unavailable' else 'CPU stand-in')
             for name, expected in plan['expected_telemetry'].items()}
if mode == 'invalid-telemetry':
    telemetry['expert_tier'] = dict(status='unavailable', value=0, reason='deliberately malformed evidence')
evidence = dict(schema='factory.lab-control-evidence/1', version_id=context['version_id'], run_id=context['run_id'],
    target_id=context['target_id'], proposal_id=context['proposal_id'], plan_sha256=evidence_plan_digest(plan),
    telemetry=telemetry, failure_class='none', readiness='ready', paired_samples=paired)
(out / 'files' / 'control-evidence.json').write_text(json.dumps(evidence))
(out / 'files' / 'raw-cpu-executions.json').write_text(json.dumps(executions))
report = dict(outcome='completed', summary='Offline sum-of-squares CPU command adapter execution',
    results=results, checks=checks, limits=['CPU toy workload; no production engine, Docker or GPU execution'],
    sections=dict(setup='Reconstructed pinned Git source; executed Python on CPU.',
                  results='Raw CPU execution timings and exact sum-of-squares checks are attached.',
                  deviations='Offline command adapter stand-in; no production engine or GPU run.'))
(out / 'report.json').write_text(json.dumps(report))
'''


def git(root, *args):
    return subprocess.run(['git', '-C', str(root), '-c', 'user.name=offline-fixture',
                           '-c', 'user.email=offline@example.invalid', *args],
                          check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(params=['mailbox', 'http'])
def control_system(policy_setup, tmp_path, request, monkeypatch):  # noqa: F811
    fixture = policy_setup
    repo_root = str(Path(__file__).resolve().parents[2])
    monkeypatch.setenv('PYTHONPATH', os.pathsep.join(filter(None, (repo_root, os.environ.get('PYTHONPATH')))))
    store = fixture['manager'].store
    served = Mailbox(tmp_path / 'spark-a')
    server = thread = None
    if request.param == 'http':
        server = MailboxServer(('127.0.0.1', 0), served,
                               dict(factory='offline-factory-token', lab='offline-lab-token'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        url = f'http://127.0.0.1:{server.server_port}'
        factory_box = RemoteMailbox(url, 'offline-factory-token', cache=tmp_path / 'factory-http', retries=1)
        lab_box = RemoteMailbox(url, 'offline-lab-token', cache=tmp_path / 'agent-http', retries=1)
    else:
        factory_box = lab_box = served
    manager = LabManager(store, factory_box, route='mailbox')
    peer = LabManager(store, Mailbox(tmp_path / 'spark-b'), route='mailbox')
    registry = TargetRegistry([Target('spark-team-a', 'team-a'), Target('spark-team-b', 'team-b')])
    history = SQLiteHistoryStore(tmp_path / 'control-history.sqlite')
    root = tmp_path / 'shared-engine'
    root.mkdir()
    git(root, 'init', '-q')
    (root / 'engine.py').write_bytes(BASE)
    git(root, 'add', 'engine.py')
    git(root, 'commit', '-q', '-m', 'baseline engine')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'engine.py').write_bytes(CANDIDATE)
    git(root, 'add', 'engine.py')
    git(root, 'commit', '-q', '-m', 'equivalent candidate algorithm')
    head = git(root, 'rev-parse', 'HEAD')
    planner = PlanBuilder(fixture['catalog'], fixture['agreed'], fixture['telemetry'])
    control = LabControl({'spark-team-a': manager, 'spark-team-b': peer}, registry, planner, history, shared_roots=[root])
    agent = LabAgent(lab_box, 'spark-team-a', 'command', 'spark-gb10', cache=tmp_path / 'agent-blobs', state=tmp_path / 'agent-state')
    script = tmp_path / 'offline-command-adapter.py'
    script.write_text(RUNNER, encoding='utf-8')
    system = dict(control=control, agent=agent, manager=manager, history=history, registry=registry,
                  script=script, root=root, base=base, head=head, tmp=tmp_path, fixture=fixture,
                  served=served, cleanup_actions=[])
    try:
        yield system
    finally:
        if server:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)


def code_ready(system, candidate=True, **changes):
    content = CANDIDATE if candidate else BASE
    commit = system['head'] if candidate else system['base']
    label = 'candidate' if candidate else 'baseline'
    layout = oci_layout(system['tmp'] / ('oci-' + label), executable=content)
    signal = dict(task_id='control', node_id='deliver', team_id='team-a', idem_key='source-' + label,
                  source_ref=dict(checkout=str(system['root']), commit=commit, base=system['base'], recipe='llama-cpu-smoke'),
                  contract_ref=system['fixture']['ref'])
    signal.update(changes)
    release_options = dict(engine=dict(oci_layout=str(layout), platform='linux/arm64', profile='spark-gb10',
                                      executable=dict(path='/opt/llamacpp/llama-server', sha256=hashlib.sha256(content).hexdigest())))
    result = system['control'].code_ready(signal, release_options=release_options)
    return result, signal, release_options


def dispatch(system, code, proposal, *, purpose='fast_screening', baseline=None, subject=None, telemetry=True, idem_key=None):
    request = loop_request(proposal_id=proposal, idem_key=idem_key or proposal, purpose=purpose, baseline_ref=baseline,
                           requested_tests=['profile'] if purpose == 'diagnostic_profiling' else ['speed'],
                           requested_telemetry=['expert_tier'] if telemetry else [])
    submitted = system['control'].submit(code['code_id'], request, lineage=lineage(),
        arm_subjects=dict(A='base', B='candidate'), subjects={'base': subject or code['source']['subject']})
    assert submitted['ack'], submitted
    # Identical retries do not enqueue a second job or duplicate packaging.
    assert submitted == system['control'].submit(code['code_id'], request, lineage=lineage(),
        arm_subjects=dict(A='base', B='candidate'), subjects={'base': subject or code['source']['subject']})
    dispatched = system['control'].dispatch_next()
    assert dispatched['ack'], dispatched
    assert system['registry'].snapshot('spark-team-a')['state'] == 'admitting_building'
    assert system['registry'].snapshot('spark-team-b')['state'] == 'ready'
    return dispatched


def execute(system, dispatched, mode='valid'):
    adapter = CommandAdapter(f'"{sys.executable}" "{system["script"]}" {{package}} {{output}} {{payloads}} {mode}',
                             system['tmp'] / 'command-work', verify_blobs=True)
    messages = []
    serve(system['agent'], adapter, once=True, log=messages.append)
    serve(system['agent'], adapter, once=True, log=messages.append)
    state = system['manager'].mailbox.thread(dispatched['request_id'])
    assert state['state'] == 'reported', (state, messages)
    assert system['agent'].admission(dispatched['request_id'])['decision'] == 'admitted'
    feedback = system['control'].collect(dispatched['run_id'])
    assert feedback['ack'], feedback
    return feedback


def cleanup(system, dispatched):
    before = system['control'].complete_cleanup(dispatched['run_id'])
    assert before['state'] == 'cleaning'
    assert system['registry'].snapshot('spark-team-a')['state'] == 'cleaning'
    def executor(directive):
        system['cleanup_actions'].append(directive)
        return dict(ack=True, executor='offline-lifecycle-stand-in')
    consume_directives(system['agent'], dispatched['request_id'], executor, target_id='spark-team-a')
    done = system['control'].complete_cleanup(dispatched['run_id'])
    assert done['ack'] and done['target']['state'] == 'ready', done
    return done


def test_scheduler_rsi_agent_loop_and_discard_gc_over_both_transports(control_system):
    system = control_system
    baseline, _, _ = code_ready(system, candidate=False)
    assert baseline['ack'], baseline
    seed = dispatch(system, baseline, 'seed-historical-baseline')
    seeded = execute(system, seed)
    assert seeded['feedback']['report_validity'] == 'valid', seeded
    assert seeded['feedback']['acceptance_verdict'] == 'inconclusive'
    cleanup(system, seed)
    system['history'].pin_baseline('baseline', seed['version_id'])
    # Dirty shared files cannot enter the frozen source bundle.
    (system['root'] / 'engine.py').write_text('raise RuntimeError("uncommitted poison")\n')
    candidate, signal, options = code_ready(system)
    assert candidate['ack'], candidate
    assert system['control'].code_ready(signal, release_options=options)['code_id'] == candidate['code_id']
    assert system['control'].code_ready(signal, release_options=options)['source'] == candidate['source']
    versions = []
    for purpose, expected in [('fast_screening', 'screening_pass'), ('diagnostic_profiling', 'diagnostic_only'),
                              ('acceptance_validation', 'pass')]:
        dispatched = dispatch(system, candidate, 'candidate-loop', purpose=purpose, idem_key=purpose,
                              baseline='baseline', subject=baseline['source']['subject'])
        result = execute(system, dispatched)
        feedback = result['feedback']
        assert feedback['report_validity'] == 'valid', result
        assert feedback['acceptance_verdict'] == expected, (purpose, result['problems'], feedback)
        assert LabFeedback.from_dict(feedback).to_dict() == feedback
        assert feedback['telemetry']['expert_tier']['status'] == 'unavailable'
        assert feedback['telemetry']['expert_tier']['value'] is None
        assert feedback['artifact_refs'] and all(system['history'].can_evict_evidence(dispatched['version_id'], row['sha256'])
                                                  for row in feedback['artifact_refs'])
        if purpose == 'fast_screening':
            promote = system['control'].candidate_lifecycle(dict(version_id=dispatched['version_id'], action='promote',
                                                                reason='premature', idem_key='premature-promote'))
            assert promote['error_code'] == 'PROMOTION_REQUIRES_ACCEPTANCE'
        if purpose == 'acceptance_validation':
            assert feedback['comparison_mode'] == 'paired_ab'
            assert feedback['baseline_deltas']['speed/p/speed/B']['speedup'] > 1
        versions.append(dispatched['version_id'])
        cleanup(system, dispatched)
    assert len(set(versions)) == 1  # one immutable candidate used for independent purposes
    signal = dict(version_id=versions[-1], action='discard', reason='RSI ended this candidate loop', idem_key='discard-1')
    gc = system['control'].candidate_lifecycle(signal)
    assert gc['ack'] and [row['action'] for row in gc['directives']] == ['gc_image'], gc
    assert system['control'].candidate_lifecycle(signal) == gc
    assert gc['directives'][0]['image_digest'].startswith('sha256:')
    consumed = consume_directives(system['agent'], dispatched['request_id'],
                                 lambda row: system['cleanup_actions'].append(row) or dict(ack=True), target_id='spark-team-a')
    assert consumed
    assert [row['action'] for row in system['cleanup_actions']].count('teardown_container') == 4
    assert system['cleanup_actions'][-1]['action'] == 'gc_image'


def test_source_pin_and_idempotency_conflicts_fail_before_delivery(control_system):
    system = control_system
    good, signal, options = code_ready(system)
    assert good['ack'], good
    other = deepcopy(signal)
    other['source_ref']['commit'] = system['base']
    conflict = system['control'].code_ready(other, release_options=options)
    assert not conflict['ack'] and 'IDEMPOTENCY_CONFLICT' in conflict['detail']
    wrong = deepcopy(signal)
    wrong['idem_key'] = 'wrong-contract'
    wrong['contract_ref']['sha256'] = '0' * 64
    assert system['control'].code_ready(wrong, release_options=options)['error_code'] == 'CONTRACT_PIN_MISMATCH'
    assert system['manager'].mailbox.requests() == []


def test_three_state_violation_is_invalid_real_report_and_does_not_quarantine(control_system):
    system = control_system
    code, _, _ = code_ready(system)
    assert code['ack'], code
    dispatched = dispatch(system, code, 'malformed-telemetry')
    result = execute(system, dispatched, mode='invalid-telemetry')
    assert result['feedback']['report_validity'] == 'invalid'
    assert result['feedback']['acceptance_verdict'] == 'inconclusive'
    assert any('telemetry/expert_tier' in problem for problem in result['problems'])
    cleanup(system, dispatched)
    assert system['registry'].snapshot('spark-team-a')['state'] == 'ready'
    assert system['registry'].snapshot('spark-team-b')['state'] == 'ready'


def test_replayed_control_evidence_cannot_pass_new_request_same_proposal(control_system):
    system = control_system
    base, _, _ = code_ready(system, candidate=False)
    seed = dispatch(system, base, 'replay-baseline-seed')
    assert execute(system, seed)['feedback']['report_validity'] == 'valid'
    cleanup(system, seed)
    system['history'].pin_baseline('baseline', seed['version_id'])
    candidate, _, _ = code_ready(system)
    first = dispatch(system, candidate, 'same-proposal', purpose='acceptance_validation',
                     baseline='baseline', subject=base['source']['subject'], idem_key='acceptance-first')
    accepted = execute(system, first)
    assert accepted['feedback']['acceptance_verdict'] == 'pass', accepted
    cleanup(system, first)
    previous = next(message for message in system['agent'].mailbox.thread(first['request_id'])['messages']
                    if message['type'] == 'report')
    second = dispatch(system, candidate, 'same-proposal', purpose='acceptance_validation',
                      baseline='baseline', subject=base['source']['subject'], idem_key='acceptance-repeat')
    assert second['version_id'] == first['version_id']
    assert second['run_id'] != first['run_id']
    agent = system['agent']
    agent.accept(second['request_id'])
    assert agent.admit(second['request_id'], verify=True)['decision'] == 'admitted'
    files = {row['name']: agent.mailbox.file_path(first['request_id'], row) for row in previous['files']}
    with pytest.raises(MailboxError, match='package_id|request_id|lab_task_id'):
        agent.report(second['request_id'], previous['body'], files)
    assert agent.mailbox.thread(second['request_id'])['state'] == 'accepted'
    # A buggy runner can also submit the old evidence bytes under a freshly
    # correlated envelope. LabControl must still reject the old run identity.
    replay = deepcopy(previous['body'])
    for key in ('request_id', 'package_id', 'lab_task_id', 'admission'):
        replay.pop(key)
    agent.report(second['request_id'], replay, files)
    assert system['manager'].report('control', second['request_id'])['valid'] is True
    rejected = system['control'].collect(second['run_id'])
    assert rejected['ack'], rejected
    assert rejected['feedback']['report_validity'] == 'invalid', rejected
    assert rejected['feedback']['acceptance_verdict'] == 'inconclusive'
    assert any('control-evidence/run_id' in problem for problem in rejected['problems'])
    cleanup(system, second)
