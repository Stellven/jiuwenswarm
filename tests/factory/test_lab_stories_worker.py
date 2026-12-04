"""Synthetic CPU-only exercises of the authorized completion worker. No Docker or GPU runs."""
import hashlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from deploy.lab_agent import stories_worker as worker
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_manager import LabManager
from test_lab_manager import build
from test_lab_observed_report import fixture, wire
from test_lab_release import EXECUTABLE, oci_layout


@pytest.fixture
def dispatched(store, tmp_path, monkeypatch):
    """Actually seal, publish and admit a fixture with different identity and launch settings."""
    package, _, _, _ = fixture()
    task = package['lab_task']
    contract = package['contract']['document']
    contract.update(contract_id='alternate-accuracy-smoke', limits=dict(memory_bytes=2 << 30, cpus=3, gpu_launches=1))
    task_id = 'alternate-release'
    model = tmp_path / 'alternate.gguf'
    model.write_bytes(b'fixture bytes for an alternate model')
    exe = hashlib.sha256(EXECUTABLE).hexdigest()
    contract['target']['requires'] = {'gpu': 'Synthetic Arm GPU'}
    contract['subject']['model'] = dict(name='A second model', files=[
        dict(name=model.name, size=model.stat().st_size, sha256=hashlib.sha256(model.read_bytes()).hexdigest())
    ])
    request, = contract['workload']['requests']
    request.update(id='hello', params=dict(prompt='Hello there', seed=99, temperature=0.4, n_predict=2))
    argv = ['--model', '/models/alternate.gguf', '--threads', '3', '--host', '127.0.0.1', '--port', '9090']
    contract['workload']['argv'] = [a if a != '/models/alternate.gguf' else '{model}' for a in argv]
    contract_file = tmp_path / 'contract.json'
    contract_file.write_bytes(wire(contract))
    store.create_task(dict(task_id=task_id, objective='Exercise a sealed synthetic completion', contract_id=str(contract_file)))
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    manager = LabManager(store, route='mailbox')
    agent = LabAgent(manager.mailbox, 'synthetic-worker', 'command', 'spark-gb10', state=tmp_path / 'agent')
    task['tests'][0]['requests'] = ['hello']
    task.update(schema='factory.lab-task/1', purpose='Check native token evidence for the synthetic model.',
                contract=dict(id=contract['contract_id']), subjects=dict(engine=dict(kind='native_build',
                identity=dict(executable_sha256=exe), build_attempt_id=build(store, task_id, exe))))
    spec = dict(argv=argv, mounts=[dict(role='pack', target='/models/alternate.gguf', readonly=True)], env={},
                limits=dict(memory_bytes=2 << 30, cpus=3, swap_bytes=0))
    sealed = manager.release(task_id, pack_files=[model], engine=dict(oci_layout=str(oci_layout(tmp_path / 'image')),
        platform='linux/arm64', executable=dict(path='/opt/llamacpp/llama-server', sha256=exe)), launch={'candidate': spec})
    pkg = manager.compose(task_id, task, release=sealed['release_digest'])['package_id']
    rid = manager.send(task_id, pkg, 'operator-approved-synthetic')['request_id']
    package = manager.mailbox.package(rid)
    binding = dict(request_id=rid, package_sha256=hashlib.sha256(worker.canonical(package).encode()).hexdigest(),
                   gpu_name='Synthetic Arm GPU', max_release_bytes=1000000, mem_available_floor_bytes=1,
                   device=0, total_s=10, expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    return SimpleNamespace(package=package, binding=binding, rid=rid, task_id=task_id, manager=manager,
                           agent=agent, state=tmp_path / 'state', request=request, spec=spec, model=model)


@pytest.mark.parametrize('case', ['different-package', 'different-model', 'duplicate-port', 'extra-launch',
                                  'swap', 'writable', 'wrong-gpu', 'unbound-argument', 'comparison'])
def test_worker_rejects_incompatible_or_unapproved_package(dispatched, case):
    d = dispatched
    pkg, binding = d.package, dict(d.binding)
    contract, task = pkg['contract']['document'], pkg['lab_task']
    spec = pkg['release']['document']['launch']['arms']['candidate']
    if case == 'different-model':
        contract['subject']['model']['files'][0]['sha256'] = '0' * 64
    elif case == 'different-package':
        binding['package_sha256'] = '0' * 64
    elif case == 'duplicate-port':
        spec['argv'] += ['--port', '7000']
    elif case == 'extra-launch':
        contract['limits']['gpu_launches'] = 0
    elif case == 'swap':
        spec['limits']['swap_bytes'] = 1 << 20
    elif case == 'writable':
        spec['mounts'][0]['readonly'] = False
    elif case == 'wrong-gpu':
        binding['gpu_name'] = 'Another GPU'
    elif case == 'unbound-argument':
        contract['workload']['argv'][3] = '8'
    elif case == 'comparison':
        task['tests'][0]['repeats'] = 2
    if case != 'different-package':
        binding['package_sha256'] = hashlib.sha256(worker.canonical(pkg).encode()).hexdigest()
    with pytest.raises(ValueError):
        worker.approved_plan(pkg, binding)


@pytest.mark.parametrize('case', ['complete', 'wrong-executable', 'finalization-refused', 'null-health'])
def test_worker_consumes_and_finishes_once(dispatched, monkeypatch, case):
    d = dispatched
    image = d.package['release']['document']['engine']
    source = d.model
    cid = '1' * 64
    invocations, completion_calls, events = [], [], []

    def command(args, **kw):
        assert args[:3] == ['nvidia-smi', '-i', '0']
        if '--query-gpu=name,driver_version' in args:
            return b'Synthetic Arm GPU, test-driver'
        if '--query-gpu=compute_cap' in args:
            return b'12.1'
        if '--query-compute-apps=pid' in args:
            return b''
        assert '--query-gpu=utilization.gpu' in args
        return b'0'

    def docker(*args, **kw):
        nonlocal source
        events.append(args[0])
        if args[0] == 'ps':
            if 'name=^/stories-' in args[-1] and 'rm' not in events:
                return cid.encode()
            return b''
        if args[:2] == ('image', 'inspect'):
            return wire([dict(Id=image['config']['digest'], Os='linux', Architecture='arm64',
                              Config=dict(Entrypoint=image['entrypoint']))])
        if args[0] == 'create':
            from pathlib import Path
            mount = args[args.index('--mount') + 1]
            assert mount.endswith(',dst=/models/alternate.gguf,readonly')
            source = Path(mount.split('src=')[1].split(',')[0])
            assert source.read_bytes() == d.model.read_bytes()
            name = args[args.index('--name') + 1]
            invocations.append(name.removeprefix('stories-'))
            assert list(args[-len(d.spec['argv']):]) == d.spec['argv']
            return cid.encode()
        if args[0] in ('start', 'logs', 'rm'):
            return b''
        if args[0] == 'inspect':
            limits = d.spec['limits']
            return wire([dict(Id=cid, Image=image['config']['digest'], Path=image['entrypoint'][0],
                Args=d.spec['argv'], Name='/stories-' + invocations[0], Config=dict(Labels={worker.LABEL: invocations[0]}),
                State=dict(Running=True, Pid=1), Mounts=[dict(Type='bind', Source=str(source),
                Destination='/models/alternate.gguf', RW=False)], HostConfig=dict(NetworkMode='none', Privileged=False,
                ReadonlyRootfs=True, PidsLimit=256, CapDrop=['ALL'], SecurityOpt=['no-new-privileges'],
                NanoCpus=limits['cpus'] * 1000000000, MemorySwap=limits['memory_bytes'],
                Memory=limits['memory_bytes'], DeviceRequests=[dict(DeviceIDs=['0'], Capabilities=[['gpu']])]))])
        if args[-2:] == ('sha256sum', '/proc/1/exe'):
            return (image['executable']['sha256'] if case != 'wrong-executable' else '0' * 64).encode()
        if args[-1] == 'http://127.0.0.1:9090/health':
            if case == 'null-health':
                return b'null\n200'
            return b'{"status":"ok"}\n200'
        if args[-1] == '/proc/1/maps':
            return b'012345-6789ab r--p 0 01:02 3 /models/alternate.gguf'
        if args[-2:] == ('sha256sum', '/models/alternate.gguf'):
            return hashlib.sha256(source.read_bytes()).hexdigest().encode()
        if args[-1] == 'http://127.0.0.1:9090/completion':
            params = d.request['params']
            body = json.loads(kw['data'])
            assert body == dict(params, return_tokens=True, n_probs=1)
            completion_calls.append(body)
            return wire(dict(content='ok', generation_settings={k: v for k, v in params.items() if k != 'prompt'},
                tokens=[4, 5], tokens_predicted=2, stop_type='limit', stop=True, completion_probabilities=[
                    dict(id=4, token='o', bytes=[111]), dict(id=5, token='k', bytes=[107])])) + b'\n200'
        pytest.fail(f'unexpected simulated Docker action {args[0]}')

    monkeypatch.setattr(worker, '_docker', docker)
    monkeypatch.setattr(worker, '_command', command)
    monkeypatch.setattr(worker, 'import_image', lambda view, remaining: events.append('image-import'))
    real_execute = worker.execute
    def synthetic_execute(agent, package, admission, spec, member, engine, binding, work, run, raw, remaining, guard):
        run['evidence_mode'] = 'synthetic'
        real_execute(agent, package, admission, spec, member, engine, binding, work, run, raw, remaining, guard)
        if case == 'finalization-refused':
            # The real finalizer must reject an invalid attachment name and leave a terminal message.
            (work / 'files' / 'invalid filename.log').write_bytes(b'private spool details')
    monkeypatch.setattr(worker, 'execute', synthetic_execute)

    worker.consume(d.agent, d.binding, d.state)
    thread = d.agent.mailbox.thread(d.rid)
    assert invocations and 'rm' in events
    if case == 'finalization-refused':
        assert thread['state'] == 'failed'
        failure = thread['messages'][-1]['body']['reason']
        assert 'Report finalization failed' in failure and str(d.state) not in failure
        assert (d.state / d.rid / 'files' / 'invalid filename.log').is_file()
    else:
        assert thread['state'] == 'reported', thread['messages'][-1]
        receipt = d.manager.report(d.task_id, d.rid)
        assert receipt['valid'] and receipt['report']['verdict'] == ('pass' if case == 'complete' else 'fail'), receipt
        if case == 'null-health':
            from jiuwenswarm.factory.lab_report_custody import export_received_report
            exported = d.state / 'manager-export'
            export_received_report(d.manager, d.task_id, d.rid, exported)
            raw = json.loads((exported / 'files' / worker.observed.RAW).read_bytes())
            assert 'health response must contain a status string' in raw['error']
            assert json.loads((exported / 'report.json').read_bytes())['outcome'] == 'failed'
            assert raw['error'] in (exported / 'report.md').read_text()
        if case == 'wrong-executable':
            assert not completion_calls and 'digest mismatch' in (d.state / d.rid / 'files' / worker.observed.RAW).read_text()
    assert worker.consume(d.agent, d.binding, d.state)['state'] == thread['state']
    assert len(invocations) == 1 and len(completion_calls) == int(case in ('complete', 'finalization-refused'))


@pytest.mark.parametrize('previous', ['accepted', 'budget'])
def test_expired_attempt_cannot_get_a_fresh_execution_budget(dispatched, monkeypatch, previous):
    d = dispatched
    old = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    if previous == 'accepted':
        from jiuwenswarm.factory import lab_mailbox
        with monkeypatch.context() as clock:
            clock.setattr(lab_mailbox, 'now', lambda: old)
            d.agent.accept(d.rid)
    else:
        work = d.state / d.rid
        work.mkdir(parents=True)
        worker.atomic_json(work / 'execution-budget.json', dict(package_sha256=d.binding['package_sha256'], deadline=old))
    monkeypatch.setattr(worker, '_docker', lambda *args, **kw: pytest.fail('expired budget touched Docker'))
    worker.consume(d.agent, d.binding, d.state)
    thread = d.agent.mailbox.thread(d.rid)
    assert thread['state'] == 'failed' and 'original execution deadline' in thread['messages'][-1]['body']['reason']


def test_refused_admission_private_diagnostics(dispatched, monkeypatch):
    d = dispatched
    monkeypatch.setattr(worker, '_docker', lambda *args, **kw: b'')
    monkeypatch.setattr(d.agent, 'admit', lambda *args, **kw: dict(decision='refused', problems=['file /tmp/private not found']))
    worker.consume(d.agent, d.binding, d.state)
    thread = d.agent.mailbox.thread(d.rid)
    assert thread['state'] == 'failed' and '/tmp/private' not in str(thread['messages'][-1]['body'])
    assert '/tmp/private' in (d.state / d.rid / 'admission.json').read_text()


def test_corrupt_saved_report_fails_without_another_launch(dispatched, monkeypatch):
    d = dispatched
    d.agent.accept(d.rid)
    d.agent.progress(d.rid, 'Testing recovery of a saved report')
    work = d.state / d.rid
    work.mkdir(parents=True)
    worker.atomic_json(work / 'report.json', {'incorrect': 'invalid envelope'})
    monkeypatch.setattr(worker, '_docker', lambda *args, **kw: pytest.fail('corrupt report replay touched Docker'))
    worker.consume(d.agent, d.binding, d.state)
    thread = d.agent.mailbox.thread(d.rid)
    assert thread['state'] == 'failed' and 'failed validation' in thread['messages'][-1]['body']['reason']
