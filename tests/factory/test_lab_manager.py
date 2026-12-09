"""Contract format 2, the lab mailbox, the lab manager and the stand-in lab agents."""
import copy
import hashlib
import json
from pathlib import Path
import shlex
import sys
import threading
import time

import pytest

from jiuwenswarm.factory import contract, contract_v2
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, QueueAdapter, serve
from jiuwenswarm.factory.lab_http import RemoteError
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError, canonical, request_id_for
from jiuwenswarm.factory.lab_manager import DELIVERY_ORIGIN, LabManager, package_run_id, report_problems
from jiuwenswarm.factory.manager import Manager
from jiuwenswarm.factory.scheduler_handoff import compute_run_id
from jiuwenswarm.factory.store import NotFound, ScopeDenied, Store

from test_lab import IMAGE, lab  # noqa: F401  (fixture)

REPO = Path(__file__).resolve().parents[2]
V2 = REPO / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'
EXE = 'e' * 64


def v2():
    return json.loads(V2.read_text(encoding='utf-8'))


# ---- contract format 2 -----------------------------------------------------------------
def test_star_contract_v2_is_valid_and_loads_through_the_contract_loader():
    loaded = contract.load('star-deepseek-v2')
    assert loaded['schema'] == 'factory.contract/2' and contract_v2.problems(dict(loaded)) == []
    assert contract_v2.arms_for(loaded, ['candidate']) == ['C1', 'C2', 'C3', 'C4', 'C5']
    assert not contract_v2.is_frozen(loaded)


@pytest.mark.parametrize('keep_measurement', [True, False])
def test_contract_v2_rejects_stripped_measured_contract(keep_measurement):
    document = v2()
    missing = ['title', 'purpose', 'scope', 'workload', 'arms', 'correctness', 'execution']
    if not keep_measurement:
        missing.append('measurement')
    for field in missing:
        del document[field]
    del document['subject']['engine']['revision']

    errors = contract_v2.schema_errors(document, 'contract-2.schema.json')
    for field in [*missing, 'revision']:
        assert any(f"'{field}' is a required property" in error for error in errors), errors
    with pytest.raises(ValueError, match='Invalid factory.contract/2'):
        contract_v2.validate(document)


def test_contract_v2_inputs_match_the_repository_prompt_files():
    document = v2()
    binding = dict(model='/lab/model.gguf', inputs={name: str(REPO / spec['repo_path'])
                                                    for name, spec in document['inputs'].items()})
    assert contract_v2.verify_inputs(document, binding) == []
    resolved = contract_v2.resolve(document, binding)
    assert resolved['argv'][:2] == ['-m', '/lab/model.gguf']
    assert resolved['requests'][1]['input_path'].endswith('2048.txt')
    with pytest.raises(ValueError, match='no location'):
        contract_v2.resolve(document, dict(inputs={}))


@pytest.mark.parametrize('change,message', [
    (lambda d: d.__setitem__('arms', []), 'arms: [] should be non-empty'),
    (lambda d: d['scope'].__setitem__('source_only', True), 'False schema does not allow'),
    (lambda d: d['correctness']['checks'][0].__setitem__('applies_to', []), 'should be non-empty'),
    (lambda d: d['workload']['argv'].__setitem__(1, '/home/someone/model.gguf'), 'absolute host path'),
    (lambda d: d['arms'].append(dict(d['arms'][0])), "arm id 'A' is declared twice"),
    (lambda d: d['measurement'].__setitem__('primary', 'tokens'), 'not a declared metric'),
    (lambda d: d['correctness']['checks'][0].__setitem__('applies_to', ['nobody']), 'neither an arm nor a role'),
    (lambda d: d['workload']['requests'][0].__setitem__('input', 'prompt_9'), 'unknown input'),
    (lambda d: d['correctness']['reference'].__setitem__('output_sha256', 'a' * 64), 'needs frozen_at and run_ref'),
    (lambda d: d.__setitem__('notes', 'free text'), 'Additional properties'),
    (lambda d: d['measurement']['derived']['gap_closed'].__setitem__('uses', ['client_ttft_ms', 'Q']), 'neither a metric nor an arm'),
])
def test_contract_v2_names_each_problem(change, message):
    document = v2()
    change(document)
    assert any(message in problem for problem in contract_v2.problems(document)), contract_v2.problems(document)


def test_contract_v2_extensions_hold_anything_and_host_paths_there_are_allowed():
    document = v2()
    document['extensions']['spark.binding'] = {'model': '/home/lab/model.gguf'}
    assert contract_v2.problems(document) == []


def test_contract_v2_freezes_once(tmp_path):
    path = tmp_path / 'c.json'
    path.write_text(V2.read_text(encoding='utf-8'), encoding='utf-8')
    frozen = contract_v2.freeze(path, 'b' * 64, 'run-1')
    assert contract_v2.is_frozen(frozen) and contract_v2.is_frozen(json.loads(path.read_text()))
    with pytest.raises(ValueError, match='version\\+1'):
        contract_v2.freeze(path, 'c' * 64, 'run-2')
    assert not (tmp_path / 'c.json.lock').exists()


def test_story_header_names_the_format_2_model():
    from jiuwenswarm.factory.story import header
    data = dict(tasks=[dict(task_id='t', target='spark-gb10')], _contract=v2(),
                _meta=dict(budget_used=dict(turns=0, wall_clock_s=0), outcome=None))
    assert 'DeepSeek V4.1 Flash' in ''.join(header(data))


def test_factory_lab_queue_refuses_format_2(store, tmp_path):
    store.create_task(dict(task_id='q', objective='x', contract_id='star-deepseek-v2'))
    admission = dict(task_id='q', admission_id='admission:fixture', image=dict(tag='t', id=IMAGE))
    store.put_artifact('q', 'admission:fixture', json.dumps(admission).encode(), 'application/json', None)
    with pytest.raises(ValueError, match='lab_manager'):
        Manager(store, tmp_path / 'spool').submit_run('q', 'admission:fixture', 'star-deepseek-v2', {'env': {}}, 'k')


# ---- the lab manager with an operator lab agent ---------------------------------------
def build(store, task_id, executable=EXE):
    attempt = store.create_attempt(task_id, dict(kind='build', idem_key='b-' + executable[:6], fingerprint='f', request={}))
    receipt = dict(delivery='native', executable=dict(sha256=executable))
    store.put_artifact(task_id, attempt['attempt_id'] + ':receipt', json.dumps(receipt).encode(), 'application/json', attempt['attempt_id'])
    store.transition_attempt(task_id, attempt['attempt_id'], 'running')
    store.transition_attempt(task_id, attempt['attempt_id'], 'succeeded')
    return attempt['attempt_id']


@pytest.fixture
def setup(store, tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    store.create_task(dict(task_id='lt', objective='measure the cache build', contract_id='star-deepseek-v2'))
    stock, candidate = build(store, 'lt', 'a' * 64), build(store, 'lt', EXE)
    subjects = dict(stock=dict(kind='native_build', identity=dict(executable_sha256='a' * 64), build_attempt_id=stock),
                    cache=dict(kind='native_build', identity=dict(executable_sha256=EXE), build_attempt_id=candidate))
    manager = LabManager(store)
    agent = LabAgent(manager.mailbox, 'spark-lab', 'operator', 'spark-gb10')
    return manager, agent, subjects


def lab_task(subjects):
    return dict(schema='factory.lab-task/1', lab_task_id='ewc-01', purpose='Keep or drop the cache build.',
                contract=dict(id='star-deepseek-v2'), subjects=subjects,
                arms=dict(A=dict(subject='stock'), C3=dict(subject='cache', env={'LLAMA_EXPERT_WEIGHT_CACHE': '1'})),
                tests=[dict(id='parity', check='gate_unset_parity', arms=['C3']),
                       dict(id='ttft', measure=['client_ttft_ms'], arms=['A', 'C3'], requests=['p512'])],
                deliverables=dict(raw_samples=True, files=[dict(name='samples')]))


def good_report():
    return dict(outcome='completed', summary='C3 first token sooner at 512 tokens.',
                results=[dict(test_id='ttft', arm='A', request='p512', metric='client_ttft_ms', unit='ms', samples=[50.0, 49.0]),
                         dict(test_id='ttft', arm='C3', request='p512', metric='client_ttft_ms', unit='ms', samples=[23.0, 24.0])],
                checks=[dict(test_id='parity', check='gate_unset_parity', arm='C3', verdict='pass')],
                limits=['Two repeats in this test.'])


def test_same_task_and_idempotency_key_in_distinct_factory_runs(tmp_path, monkeypatch):
    box = Mailbox(tmp_path / 'mailbox')
    task_id, key = 'same-task', 'same-key'
    homes = [tmp_path / 'run-a', tmp_path / 'run-b']
    subjects = {name: dict(kind='stock', identity=dict(name=name)) for name in ('stock', 'cache')}
    deliveries = []
    for home in homes:
        with Store(home) as store:
            store.create_task(dict(task_id=task_id, objective='Compare the build', contract_id='star-deepseek-v2'))
            manager = LabManager(store, mailbox=box, route='mailbox')
            package_id = manager.compose(task_id, lab_task(subjects), node_id='deliver')['package_id']
            request_id = manager.send(task_id, package_id, key)['request_id']
            run_id = compute_run_id(home, task_id)
            assert package_run_id(box.package(request_id)) == run_id
            assert store.read(task_id, request_id + ':request')['values']['run_id'] == run_id
            deliveries.append((package_id, request_id))
    assert len({package_id for package_id, _ in deliveries}) == 2
    assert len({request_id for _, request_id in deliveries}) == 2
    assert len(box.delivery_queue()) == 2

    agent = LabAgent(box, 'spark-lab', 'operator', 'spark-gb10')
    sample = tmp_path / 'samples'
    sample.write_text('[1]')
    package_a, request_a = deliveries[0]
    package_b, request_b = deliveries[1]
    for request_id in (request_b, request_a):
        agent.accept(request_id)
        report = good_report()
        if request_id == request_b:
            report['checks'][0]['verdict'] = 'fail'
        agent.report(request_id, report, {'samples': sample})

    with Store(homes[0]) as first, Store(homes[1]) as second:
        manager_a = LabManager(first, mailbox=box, route='mailbox')
        manager_b = LabManager(second, mailbox=box, route='mailbox')
        assert manager_a.compose(task_id, lab_task(subjects), node_id='deliver')['package_id'] == package_a
        assert manager_a.send(task_id, package_a, key)['request_id'] == request_a
        foreign_artifact = 'lab-package:' + package_a
        second.put_artifact(task_id, foreign_artifact, first.artifact_bytes(task_id, foreign_artifact),
                            'application/json', None)
        with pytest.raises(ScopeDenied, match='sealed by another Factory run'):
            manager_b.send(task_id, package_a, 'new-key')
        assert len(box.delivery_queue()) == 2
        for manager, other in ((manager_a, request_b), (manager_b, request_a)):
            with pytest.raises(ScopeDenied, match='no stored delivery receipt'):
                manager.report(task_id, other)
            with pytest.raises(NotFound):
                manager.store.read(task_id, other + ':report')

        get = first._get

        def swapped_run(table, task, record_id):
            record = get(table, task, record_id)
            if table == 'observations' and record_id == request_a + ':request':
                return dict(record, values=dict(record['values'], run_id=package_run_id(box.package(request_b))))
            return record

        with monkeypatch.context() as patch:
            patch.setattr(first, '_get', swapped_run)
            with pytest.raises(ScopeDenied, match='differs from its stored delivery receipt'):
                manager_a.report(task_id, request_a)
            with pytest.raises(NotFound):
                first.read(task_id, request_a + ':report')
        saved_b = manager_b.report(task_id, request_b)
        saved_a = manager_a.report(task_id, request_a)
        assert (saved_a['report']['package_id'], saved_a['report']['verdict']) == (package_a, 'pass')
        assert (saved_b['report']['package_id'], saved_b['report']['verdict']) == (package_b, 'fail')
        assert manager_b.report(task_id, request_b) == saved_b


def test_legacy_sealed_package_can_still_send_and_collect(setup, tmp_path):
    manager, agent, subjects = setup
    newer_id = manager.compose('lt', lab_task(subjects))['package_id']
    legacy = json.loads(manager.store.artifact_bytes('lt', 'lab-package:' + newer_id))
    legacy.pop('package_id')
    assert set(legacy['lab_task'].pop('extensions')) == {DELIVERY_ORIGIN}
    old_id = 'labpkg-' + hashlib.sha256(canonical(legacy).encode()).hexdigest()[:32]
    legacy['package_id'] = old_id
    manager.store.put_artifact('lt', 'lab-package:' + old_id, (canonical(legacy) + '\n').encode(),
                               'application/json', None)
    request_id = request_id_for('lt', old_id, 'legacy-key')
    assert manager.send('lt', old_id, 'legacy-key')['request_id'] == request_id
    assert 'run_id' not in manager.store.read('lt', request_id + ':request')['values']
    agent.accept(request_id)
    sample = tmp_path / 'samples'
    sample.write_text('[1]')
    agent.report(request_id, good_report(), {'samples': sample})
    assert manager.send('lt', old_id, 'legacy-key')['request_id'] == request_id
    received = manager.report('lt', request_id)
    assert received['valid'] and received['report']['package_id'] == old_id


def test_draft_compose_send_report_and_ask(setup, tmp_path):
    manager, agent, subjects = setup
    draft = manager.draft_task('lt', dict(A='stock', C3='cache'), subjects)
    assert draft['problems'] == [] and [t['id'] for t in draft['lab_task']['tests']] == ['gate_unset_parity', 'gate_set_activation', 'server_token_count', 'measure']

    composed = manager.compose('lt', lab_task(subjects))
    assert composed['subjects']['cache']['verified'] and composed['contract_sha256'] == contract_v2.file_sha256(V2)
    assert manager.compose('lt', lab_task(subjects))['package_id'] == composed['package_id']
    sent = manager.send('lt', composed['package_id'], 'first')
    request = sent['request_id']
    assert sent['state'] == 'requested' and manager.send('lt', composed['package_id'], 'first')['request_id'] == request
    assert [row['request_id'] for row in agent.inbox()] == [request]
    assert LabAgent(manager.mailbox, 'jetson', 'operator', 'jetson-orin').inbox() == []

    agent.accept(request, 'on the Spark under the memory cap')
    question = manager.ask('lt', request, 'Send the raw samples.', dict(files=['samples']))['question']
    assert manager.reply('lt', request, question)['state'] == 'pending'

    bad = good_report()
    bad['results'][0]['unit'] = 's'
    del bad['checks'][0]
    with pytest.raises(MailboxError) as error:
        agent.report(request, bad, {'samples': tmp_path / 'missing'})
    assert 'not the contract unit' in str(error.value) and 'no verdict for check gate_unset_parity' in str(error.value)

    samples = tmp_path / 'samples.json'
    samples.write_text('[50, 49, 23, 24]')
    agent.report(request, good_report(), {'samples': samples})
    assert manager.status('lt', request)['state'] == 'reported'
    assert serve(agent, None, once=True, log=lambda line: None) is None
    answered = manager.reply('lt', request, question)
    assert answered['state'] == 'answered' and answered['files'][0]['name'] == 'samples'

    recorded = manager.report('lt', request)
    assert recorded['valid'] and recorded['report']['outcome'] == 'completed'
    observation = manager.store.read('lt', recorded['evidence_id'])
    assert observation['kind'] == 'lab_report' and observation['values']['checks'][0]['verdict'] == 'pass'
    assert manager.report('lt', request)['evidence_id'] == recorded['evidence_id']
    stored = manager.store.artifact_bytes('lt', recorded['report']['files'][0]['artifact_id'])
    assert stored == samples.read_bytes()


def test_lab_task_problems_are_named(setup):
    manager, _, subjects = setup
    task = lab_task(subjects)
    task['arms']['Z'] = dict(subject='nobody')
    task['tests'][0]['arms'] = ['A']
    task['tests'][1]['measure'] = ['tokens']
    with pytest.raises(ValueError) as error:
        manager.compose('lt', task)
    text = str(error.value)
    assert "arms/Z: not an arm of the contract" in text and "unknown subject 'nobody'" in text
    assert 'does not apply to arm A' in text and "'tokens' is not a metric" in text


def test_subject_must_match_its_build_receipt(setup):
    manager, _, subjects = setup
    subjects['cache']['identity']['executable_sha256'] = 'f' * 64
    with pytest.raises(ValueError, match='differs from the build receipt'):
        manager.compose('lt', lab_task(subjects))


def test_requests_are_task_scoped_and_reports_reserved(setup, store):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    store.create_task(dict(task_id='other', objective='x', contract_id='star-deepseek-v2'))
    with pytest.raises(ScopeDenied):
        manager.status('other', request)
    with pytest.raises(ScopeDenied):
        dispatch(store.scoped('lt'), 'lt', 'evidence.publish',
                 {'inputs': dict(type='observation', record=dict(kind='lab_report', values={}))})
    response = dispatch(store.scoped('lt'), 'lt', 'lab_manager.status', {'inputs': dict(request_id=request)})
    assert response['state'] == 'requested'


def test_report_with_tampered_attachment_is_recorded_invalid(setup, tmp_path):
    manager, agent, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    agent.accept(request)
    samples = tmp_path / 'samples.json'
    samples.write_text('[1]')
    message = agent.report(request, good_report(), {'samples': samples})
    tampered = manager.mailbox.root / 'requests' / request / 'files' / message['files'][0]['sha256']
    tampered.chmod(0o644)  # blobs are installed read-only
    tampered.write_text('[2]')
    recorded = manager.report('lt', request)
    assert not recorded['valid'] and 'differs from its digest' in ' '.join(recorded['problems'])
    assert manager.store.read('lt', recorded['evidence_id'])['values']['valid'] is False


# ---- the mailbox protocol --------------------------------------------------------------
def opened(tmp_path):
    mailbox = Mailbox(tmp_path / 'm')
    request = 'labreq-' + '1' * 24
    mailbox.open_request(request, dict(package_id='p', origin=dict(task_id='t')))
    mailbox.post(request, 'factory', 'request', {})
    return mailbox, request


def test_mailbox_state_machine_and_cancel(tmp_path):
    mailbox, request = opened(tmp_path)
    with pytest.raises(MailboxError, match='cannot send report while the request is requested'):
        mailbox.post(request, 'lab', 'report', {})
    with pytest.raises(MailboxError, match='factory may not send accepted'):
        mailbox.post(request, 'factory', 'accepted', {})
    mailbox.post(request, 'lab', 'accepted', {})
    mailbox.post(request, 'factory', 'cancel', {})
    assert mailbox.thread(request)['state'] == 'cancel_requested'
    mailbox.post(request, 'lab', 'cancelled', {})
    assert mailbox.thread(request)['state'] == 'cancelled'
    with pytest.raises(MailboxError, match='already cancelled'):
        mailbox.post(request, 'factory', 'cancel', {})
    with pytest.raises(MailboxError):
        mailbox.open_request(request, dict(package_id='other'))


def test_mailbox_ignores_malformed_and_out_of_order_files(tmp_path):
    mailbox, request = opened(tmp_path)
    messages = mailbox.root / 'requests' / request / 'messages'
    (messages / 'lab-000009.json').write_text('{"not": "a message"}')
    (messages / 'notes.txt').write_text('x')
    forged = dict(json.loads((messages / 'factory-000001.json').read_text()), sender='lab', id='lab-000002', seq=2, type='report')
    (messages / 'lab-000002.json').write_text(json.dumps(forged))
    thread = mailbox.thread(request)
    assert thread['state'] == 'requested'
    assert {row['file'] for row in thread['invalid']} == {'lab-000009.json', 'notes.txt'}
    assert thread['ignored'][0]['id'] == 'lab-000002'


def test_each_side_writes_only_its_own_message_names(tmp_path):
    mailbox, request = opened(tmp_path)
    mailbox.post(request, 'lab', 'accepted', {})
    mailbox.post(request, 'factory', 'question', dict(text='?'))
    names = sorted(p.name for p in (mailbox.root / 'requests' / request / 'messages').iterdir())
    assert names == ['factory-000001.json', 'factory-000002.json', 'lab-000001.json']


# ---- stand-in lab agents ---------------------------------------------------------------
def test_command_lab_agent_delivers_a_checked_report(setup, tmp_path):
    manager, agent, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    source = tmp_path / 'report-source.json'
    source.write_text(json.dumps(good_report()))
    script = tmp_path / 'lab.py'
    script.write_text('import json, shutil, sys\n'
                      'from pathlib import Path\n'
                      'package = json.load(open(sys.argv[1]))\n'
                      'out = Path(sys.argv[2])\n'
                      'assert package["lab_task"]["lab_task_id"] == "ewc-01"\n'
                      '(out / "files" / "samples").write_text("[1, 2]")\n'
                      f'shutil.copyfile({str(source)!r}, out / "report.json")\n')
    adapter = CommandAdapter(f'"{sys.executable}" "{script}" {{package}} {{output}}', tmp_path / 'work')
    command = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    serve(command, adapter, once=True, log=lambda line: None)
    serve(command, adapter, once=True, log=lambda line: None)
    assert manager.status('lt', request)['state'] == 'reported'
    assert manager.report('lt', request)['valid']


def test_command_resumes_across_mailbox_outages_without_running_twice(setup, tmp_path, monkeypatch):
    from jiuwenswarm.factory.lab_http import RemoteMailbox, serve as listen

    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    run_count = tmp_path / 'runs'
    script = tmp_path / 'lab.py'
    script.write_text('from pathlib import Path\nimport sys\n'
                      f'with Path({str(run_count)!r}).open("a") as counter: counter.write("run\\n")\n'
                      'out = Path(sys.argv[1])\n'
                      '(out / "files" / "samples").write_text("[1, 2]")\n'
                      f'(out / "report.json").write_text({json.dumps(good_report())!r})\n')
    command = shlex.join([sys.executable, str(script), '{output}'])
    work = tmp_path / 'work'
    state = tmp_path / 'state'

    with listen(manager.mailbox.root, port=0, factory_token='factory', lab_token='lab', log=None) as server:
        receiver = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.01}, daemon=True)
        receiver.start()
        try:
            url = f'http://127.0.0.1:{server.server_port}'
            remote = RemoteMailbox(url, token='lab', cache=tmp_path / 'client-cache', retries=1)
            agent = LabAgent(remote, 'cmd-lab', 'command', state=state)
            adapter = CommandAdapter(command, work)
            serve(agent, adapter, once=True)
            assert manager.mailbox.thread(request)['state'] == 'accepted'

            with monkeypatch.context() as outage:
                def unavailable(*args, **kwargs):
                    raise RemoteError('mailbox restarting', status=503)

                outage.setattr(agent, 'fetch', unavailable)
                serve(agent, adapter, once=True)
                assert manager.mailbox.thread(request)['state'] == 'accepted'
                assert not run_count.exists()

            with monkeypatch.context() as outage:
                post = remote.post

                def lose_progress_ack(request_id, sender, kind, *args, **kwargs):
                    result = post(request_id, sender, kind, *args, **kwargs)
                    if kind == 'progress':
                        raise RemoteError('lost reply') from ConnectionResetError()
                    return result

                outage.setattr(remote, 'post', lose_progress_ack)
                serve(agent, adapter, once=True)
                assert manager.mailbox.thread(request)['state'] == 'running'
                assert not run_count.exists()

            with monkeypatch.context() as outage:
                outage.setattr(remote, 'attach', unavailable)
                serve(agent, adapter, once=True)
                assert manager.mailbox.thread(request)['state'] == 'running'
                assert run_count.read_text() == 'run\n'

            # The command result survives replacing the adapter and the agent.
            replacement = LabAgent(RemoteMailbox(url, token='lab', cache=tmp_path / 'client-cache', retries=1),
                                   'cmd-lab', 'command', state=state)
            serve(replacement, CommandAdapter(command, work), once=True)
        finally:
            server.shutdown()
            receiver.join()

    report = manager.report('lt', request)
    assert report['valid'], report['problems']
    assert run_count.read_text() == 'run\n'
    assert [m['type'] for m in manager.mailbox.thread(request)['messages']] == ['request', 'accepted', 'progress', 'report']


def test_command_lab_agent_reports_failure(setup, tmp_path):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    adapter = CommandAdapter(f'"{sys.executable}" -c "import sys; sys.exit(3)"', tmp_path / 'work')
    command = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    for _ in range(2):
        serve(command, adapter, once=True, log=lambda line: None)
    status = manager.status('lt', request)
    assert status['state'] == 'failed' and 'exited 3' in status['messages'][-1]['note']
    assert manager.report('lt', request)['report'] is None


@pytest.mark.parametrize('phase, filename, contents', [
    ('prepared', 'payloads.json', None),
    ('prepared', 'payloads.json', '{'),
    ('prepared', 'package.json', '{}'),
    ('finished', 'payloads.json', '[]'),
    ('finished', 'out/report.json', '{'),
])
def test_corrupt_command_files_fail_the_claim_and_unblock_the_next_delivery(setup, tmp_path, monkeypatch,
                                                                            phase, filename, contents):
    manager, _, subjects = setup
    package_id = manager.compose('lt', lab_task(subjects))['package_id']
    first = manager.send('lt', package_id, 'first')['request_id']
    second = manager.send('lt', package_id, 'second')['request_id']
    worker = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    worker.accept(first)
    worker.progress(first, 'lab command started')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    work = adapter.work_root / first
    package = manager.mailbox.package(first)
    adapter._checkpoint(work, package, phase)
    (work / 'package.json').write_text(canonical(package))
    (work / 'payloads.json').write_text('{}')
    output = work / 'out'
    (output / 'files').mkdir(parents=True)
    (output / 'report.json').write_text(json.dumps(good_report()))
    damaged = work / filename
    if contents is None:
        damaged.unlink()
    else:
        damaged.write_text(contents)

    def cannot_run(*args):
        pytest.fail('corrupt command files reached execution')

    monkeypatch.setattr(adapter, '_run', cannot_run)
    serve(worker, adapter, once=True, log=lambda line: None)
    rejected = manager.mailbox.thread(first)
    assert rejected['state'] == 'failed'
    assert damaged.name in str(rejected['messages'][-1]['body'])
    serve(worker, adapter, once=True, log=lambda line: None)
    assert manager.mailbox.thread(second)['state'] == 'accepted'


def test_cancel_committed_during_progress_ack_prevents_subprocess_launch(setup, tmp_path, monkeypatch):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    worker = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    serve(worker, adapter, once=True, log=lambda line: None)
    assert manager.mailbox.thread(request)['state'] == 'accepted'
    progress = worker.progress

    def commit_cancel_before_ack(*args, **kwargs):
        acknowledgement = progress(*args, **kwargs)
        manager.cancel('lt', request)
        return acknowledgement

    launches = []

    def attempted_launch(*args):
        launches.append(args)
        raise RuntimeError('test does not run a subprocess')

    monkeypatch.setattr(worker, 'progress', commit_cancel_before_ack)
    monkeypatch.setattr(adapter, '_run', attempted_launch)
    serve(worker, adapter, once=True, log=lambda line: None)
    assert not launches
    assert manager.mailbox.thread(request)['state'] == 'cancelled'


def test_queue_lab_agent_runs_a_format_1_contract(lab, worker, tmp_path, monkeypatch):  # noqa: F811
    manager, build_attempt, _ = lab
    store = manager.store
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    labs = LabManager(store, route='mailbox')
    task = dict(schema='factory.lab-task/1', lab_task_id='parity-01', purpose='Reference parity on the factory lab.',
                contract=dict(id='fixture-v1'),
                subjects=dict(image=dict(kind='container_image', identity=dict(tag='fixture:engine', id=IMAGE),
                                         build_attempt_id=build_attempt['attempt_id'])),
                arms=dict(ref=dict(subject='image')),
                tests=[dict(id='parity', check='reference_parity', arms=['ref'])])
    request = labs.send('t', labs.compose('t', task, contract_id='fixture-v1')['package_id'], 'q')['request_id']
    queue = LabAgent(labs.mailbox, 'factory-queue', 'queue')
    adapter = QueueAdapter(store.home, tmp_path / 'lab-state')
    serve(queue, adapter, once=True, log=lambda line: None)
    serve(queue, adapter, once=True, log=lambda line: None)
    assert labs.status('t', request)['state'] == 'running'
    worker()
    deadline = time.monotonic() + 20
    while labs.status('t', request)['state'] != 'reported' and time.monotonic() < deadline:
        serve(queue, adapter, once=True, log=lambda line: None)
        time.sleep(0.1)
    recorded = labs.report('t', request)
    assert recorded['valid'], recorded['problems']
    assert recorded['report']['checks'][0]['verdict'] == 'pass' and recorded['report']['lab']['kind'] == 'queue'


def test_stand_ins_act_only_on_requests_they_accepted(setup, tmp_path):
    manager, agent, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    agent.accept(request)
    other = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    serve(other, CommandAdapter(f'"{sys.executable}" -c "pass"', tmp_path / 'work'), once=True, log=lambda line: None)
    assert manager.status('lt', request)['state'] == 'accepted'


@pytest.mark.parametrize('has_checkpoint', [False, True])
def test_interrupted_command_run_fails_cleanly(setup, tmp_path, has_checkpoint):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    command = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    command.accept(request)
    command.progress(request, 'lab command started')
    output = tmp_path / 'work' / request / 'out'
    output.mkdir(parents=True)
    (output / 'report.json').write_text(json.dumps(good_report()))
    adapter = CommandAdapter(f'"{sys.executable}" -c "pass"', tmp_path / 'work')
    if has_checkpoint:
        adapter._checkpoint(output.parent, manager.mailbox.package(request), 'executing')
    serve(command, adapter, once=True, log=lambda line: None)
    status = manager.status('lt', request)
    assert status['state'] == 'failed' and 'interrupted' in status['messages'][-1]['note']


def test_second_command_poller_leaves_a_busy_target_alone(setup, tmp_path):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    command = LabAgent(manager.mailbox, 'cmd-lab', 'command')
    adapter = CommandAdapter('unused', tmp_path / 'work')
    command.accept(request)
    command.progress(request, 'lab command started')
    with adapter.target_slot(command.name) as acquired:
        assert acquired
        serve(command, CommandAdapter('unused', tmp_path / 'work'), once=True)
    assert manager.status('lt', request)['state'] == 'running'


def test_worker_can_still_read_a_legacy_mailbox(setup, tmp_path, monkeypatch):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    command = LabAgent(manager.mailbox, 'cmd-lab', 'command')

    def unsupported():
        raise NotImplementedError('legacy mailbox')

    monkeypatch.setattr(command.mailbox, 'delivery_queue', unsupported)
    serve(command, CommandAdapter('unused', tmp_path / 'work'), once=True)
    assert manager.status('lt', request)['state'] == 'accepted'


@pytest.mark.parametrize('poll, status', [('delivery_queue', 503), ('requests', None)])
def test_command_worker_resumes_when_remote_mailbox_returns(setup, tmp_path, monkeypatch, poll, status):
    manager, agent, subjects = setup
    package = manager.compose('lt', lab_task(subjects))['package_id']
    first = manager.send('lt', package, 'first')['request_id']
    second = manager.send('lt', package, 'second')['request_id']
    adapter = CommandAdapter('unused', tmp_path / 'work')
    original_poll = getattr(agent.mailbox, poll)
    restarted = False

    def poll_mailbox():
        if not restarted:
            if status is None:
                raise RemoteError('mailbox connection refused') from ConnectionRefusedError()
            raise RemoteError('mailbox is restarting', status=status)
        return original_poll()

    def legacy_queue():
        raise NotImplementedError

    if poll == 'requests':
        monkeypatch.setattr(agent.mailbox, 'delivery_queue', legacy_queue)
    monkeypatch.setattr(agent.mailbox, poll, poll_mailbox)
    monkeypatch.setattr(adapter, 'step', lambda agent, rid, package, thread:
                        agent.accept(rid) if thread['state'] == 'requested' else None)

    def retry(delay):
        nonlocal restarted
        assert delay == 0.1
        with adapter.target_slot(agent.name) as available:
            assert available, 'the worker holds its slot during mailbox backoff'
        if restarted:
            raise StopIteration
        assert all(agent.mailbox.thread(rid)['state'] == 'requested' for rid in (first, second))
        restarted = True

    monkeypatch.setattr(time, 'sleep', retry)
    messages = []
    with pytest.raises(StopIteration):
        serve(agent, adapter, interval_s=0.1, log=messages.append)
    assert [agent.mailbox.thread(rid)['state'] for rid in (first, second)] == ['accepted', 'requested']
    assert sum('mailbox poll failed' in message for message in messages) == 1


@pytest.mark.parametrize('once, status', [(True, 503), (False, 403), (False, None)])
def test_command_worker_surfaces_single_poll_and_permanent_errors(setup, tmp_path, monkeypatch, once, status):
    _, agent, _ = setup

    def fail():
        raise RemoteError('mailbox refused the poll', status=status)

    monkeypatch.setattr(agent.mailbox, 'delivery_queue', fail)
    with pytest.raises(RemoteError, match='refused the poll'):
        serve(agent, CommandAdapter('unused', tmp_path / 'work'), once=once)


def test_factory_judges_against_its_sealed_package(setup, tmp_path):
    manager, agent, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    path = manager.mailbox.root / 'requests' / request / 'package.json'
    package = json.loads(path.read_text())
    package['lab_task']['tests'] = package['lab_task']['tests'][:1]
    path.write_text(json.dumps(package))
    with pytest.raises(ScopeDenied, match='differs from the sealed package'):
        manager.status('lt', request)


def test_factory_cli_passes_lab_agent_options_through(setup, capsys):
    from jiuwenswarm.factory.cli import main
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    with pytest.raises(SystemExit) as done:
        main(['lab-agent', '--profile', 'spark-gb10', 'inbox'])
    assert done.value.code == 0 and json.loads(capsys.readouterr().out)[0]['request_id'] == request
    with pytest.raises(SystemExit):
        main(['lab-agent', '--lab', 'spark-lab', 'accept', request, '--note', 'taken'])
    assert manager.status('lt', request)['lab']['name'] == 'spark-lab'


def test_queue_lab_agent_rejects_what_it_cannot_run(setup, tmp_path):
    manager, _, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    queue = LabAgent(manager.mailbox, 'factory-queue', 'queue')
    serve(queue, QueueAdapter(tmp_path, tmp_path / 'state'), once=True, log=lambda line: None)
    status = manager.status('lt', request)
    assert status['state'] == 'rejected' and 'format-1 contracts only' in status['messages'][-1]['note']


@pytest.mark.parametrize('legacy_queue', [False, True])
def test_command_queue_recovers_the_active_request_before_claiming_another(setup, tmp_path, monkeypatch, legacy_queue):
    manager, agent, subjects = setup
    if legacy_queue:
        def unavailable():
            raise NotImplementedError

        monkeypatch.setattr(agent.mailbox, 'delivery_queue', unavailable)
    package = manager.compose('lt', lab_task(subjects))['package_id']
    first = manager.send('lt', package, 'first')['request_id']
    second = manager.send('lt', package, 'second')['request_id']
    agent.accept(first)
    agent.progress(first, 'started')
    cleaned = tmp_path / 'cleaned'
    recover = tmp_path / 'recover.py'
    recover.write_text(f'from pathlib import Path\nimport sys\nPath({str(cleaned)!r}).write_text(sys.argv[1])\n')
    adapter = CommandAdapter(sys.executable, tmp_path / 'work',
                             recover_command=f'"{sys.executable}" "{recover}" {{request_id}}')
    serve(agent, adapter, once=True, log=lambda line: None)
    assert cleaned.read_text() == first
    assert manager.mailbox.thread(first)['state'] == 'failed'
    assert manager.mailbox.thread(second)['state'] == 'requested'
    serve(agent, adapter, once=True, log=lambda line: None)
    assert manager.mailbox.thread(second)['state'] == 'accepted'


def test_report_problems_requires_every_test(setup):
    manager, agent, subjects = setup
    request = manager.send('lt', manager.compose('lt', lab_task(subjects))['package_id'], 'k')['request_id']
    package = manager.mailbox.package(request)
    report = agent.complete_report(request, good_report(), [dict(name='samples', sha256='0' * 64, size=1)])
    assert report_problems(report, package) == []
    partial = copy.deepcopy(report)
    partial['results'] = []
    problems = report_problems(partial, package)
    assert any('no result for client_ttft_ms' in p for p in problems)
    partial['not_run'] = [dict(test_id='ttft', reason='GPU busy')]
    assert any('use partial' in p for p in report_problems(partial, package))


def test_queue_route_runs_a_format_1_contract_without_a_lab_agent(lab, worker, tmp_path, monkeypatch):  # noqa: F811
    """The default route for a local mailbox: the factory lab queue (the lab CC system) does the work."""
    manager, build_attempt, _ = lab
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    labs = LabManager(manager.store)
    assert labs.route == 'queue'
    task = dict(schema='factory.lab-task/1', lab_task_id='parity-02', purpose='Reference parity, routed to the queue.',
                contract=dict(id='fixture-v1'),
                subjects=dict(image=dict(kind='container_image', identity=dict(tag='fixture:engine', id=IMAGE),
                                         build_attempt_id=build_attempt['attempt_id'])),
                arms=dict(ref=dict(subject='image')),
                tests=[dict(id='parity', check='reference_parity', arms=['ref'])])
    package_id = labs.compose('t', task, contract_id='fixture-v1')['package_id']
    held = LabManager(manager.store, labs.mailbox, route='mailbox').send('t', package_id, 'held')['request_id']
    labs.mailbox.set_delivery_readiness(held, False, 'prepare target')
    assert labs.status('t', held)['state'] == 'requested'
    sent = labs.send('t', package_id, 'auto')
    assert sent['state'] == 'accepted' and sent['route'] == 'factory lab queue'
    assert labs.status('t', sent['request_id'])['state'] == 'running'
    worker()
    deadline = time.monotonic() + 20
    while labs.status('t', sent['request_id'])['state'] != 'reported' and time.monotonic() < deadline:
        time.sleep(0.1)
    recorded = labs.report('t', sent['request_id'])
    assert recorded['valid'], recorded['problems']
    assert recorded['report']['lab']['name'] == 'factory-queue' and recorded['report']['checks'][0]['verdict'] == 'pass'
