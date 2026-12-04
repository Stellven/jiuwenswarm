"""Synthetic reporting fixtures. These bytes and receipts were never produced by Spark."""
import base64
import hashlib
import json

import pytest

from jiuwenswarm.factory import lab_observed_report as observed
from jiuwenswarm.factory.lab_manager import admission_problems, report_problems, verdict_of
from jiuwenswarm.factory.release import digest_of, launch_section, pack_identity
from test_lab_http import server  # noqa: F401 -- authenticated mailbox for report round trips

STORY = 'studio-pinned-build-spark-acceptance'
VERSION = 'mimo-engine-memory-delivery-smoke'
SHA = '270cba1bd5109f42d03350f60406024560464db173c0e387d91f0426d3bd256d'
MANIFEST = 'sha256:b25723805b717fc3b25a1d1c673516ab6f4d739d16619ac452c8d95d1eaf8dd1'
CONFIG = 'sha256:b6bee29fd994bdfba748d61e768eadd064435de1f088b115e21c471ffda28e93'
RID = 'labreq-000000000000000000000001'
LAB = {'name': 'synthetic-fixture', 'kind': 'command'}


def wire(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode()


def fixture(kind=STORY):
    story = kind == STORY
    argv = '-m /fixture.gguf -ngl 99 -c 128 -t 2 --host 127.0.0.1 --port 8080'.split() if story else ['--version']
    launch = dict(argv=argv, env={}, limits=dict(memory_bytes=1 << 30, swap_bytes=0, cpus=2),
                  mounts=[dict(role='pack', target='/fixture.gguf', readonly=True)] if story else [])
    req = dict(id='smoke', params=dict(prompt='Once upon a time', n_predict=12, seed=42, temperature=0) if story else {})
    check = 'tokens_present' if story else 'version_memory_bound'
    metrics = {'generated_tokens': {'unit': 'tokens'}} if story else {
        'cgroup_memory_peak_bytes': {'unit': 'bytes'}, 'cgroup_memory_max_bytes': {'unit': 'bytes'}}
    member = dict(name='stories260K.gguf', size=1185376, sha256=SHA)
    for metric in metrics.values():
        metric.update(better='none', how='Directly read the field of the same synthetic invocation.')
    contract = dict(version=1, title='Synthetic report regression', purpose='Verify the report boundary.',
                    scope=dict(covers=['reporting'], excludes=['hardware qualification']),
                    execution=dict(by='lab_agent'), schema='factory.contract/2', contract_id=kind, workload=dict(tool='llama-server', argv=argv, requests=[req]),
                    arms=[dict(id='candidate', role='candidate', summary='Synthetic arm')], correctness=dict(equivalence='not_required',
                    checks=[dict(id=check, does='Check the captured evidence.', applies_to=['candidate'])]),
                    subject=dict(engine=dict(name='llama.cpp', revision='9048bad8d6e3a0f9f1726e238e451181c7e02613')),
                    measurement=dict(primary=next(iter(metrics)), metrics=metrics, protocol=dict(repeats=1, order='sequential')),
                    target=dict(profile='spark-gb10'))
    if story:
        contract['subject']['model'] = dict(name='Stories260K', files=[member])
    release = dict(schema='factory.release/1', launch=launch_section({'candidate': launch}),
                   engine=dict(manifest=dict(digest=MANIFEST), config=dict(digest=CONFIG)))
    if story:
        release['pack'] = dict(members=[member], bytes=member['size'], first=member['name'])
    package = dict(package_id='labpkg-synthetic', origin={'task_id': 'synthetic-task'},
                   lab_task=dict(lab_task_id='synthetic-lab', tests=[dict(id='smoke', check=check, measure=list(metrics),
                                 arms=['candidate'], requests=['smoke'])], arms=dict(candidate=dict(subject='engine')),
                                 extensions={observed.MODE_EXTENSION: 'synthetic'},
                                 deliverables=dict(raw_samples=True, sections=['setup', 'results', 'deviations'])),
                   contract=dict(id=kind, sha256=hashlib.sha256(wire(contract)).hexdigest(), document=contract),
                   release=dict(digest=digest_of(release), document=release))
    admission = dict(schema='factory.admission/1', decision='admitted', request_id=RID, package_id=package['package_id'],
                     release_digest=package['release']['digest'], launch_digest=release['launch']['digest'],
                     contract_sha256=package['contract']['sha256'], image=dict(manifest_digest=MANIFEST, config_digest=CONFIG))
    if story:
        admission['pack'] = pack_identity(release['pack'])
    runtime = dict(request_id=RID, package_id=package['package_id'], contract_sha256=admission['contract_sha256'],
                   release_digest=admission['release_digest'], arm='candidate', request='smoke', invocation_id='synthetic-1',
                   tool='llama-server', report_rendering='observed-smoke/1', runner='synthetic-worker/1', profile='spark-gb10', started_at='2026-01-01T00:00:00Z',
                   ended_at='2026-01-01T00:00:01Z', manifest_digest=MANIFEST, config_digest=CONFIG,
                   launch=launch, ready=True, state='completed')
    runtime.update(evidence_mode='synthetic', engine_started=True, model_loaded=story, inference_ran=story)
    if story:
        runtime['model'] = dict(member, target='/fixture.gguf')
        pieces = [' ', 'é', 'A', ' ', 'l', 'i', 't', 't', 'l', 'e', '!', '.']
        response = dict(generation_settings=dict(seed=42, temperature=0.0, n_predict=12), content=''.join(pieces), tokens=list(range(12)), tokens_predicted=12, stop_type='limit', stop=True,
                        completion_probabilities=[dict(id=i, token=t, bytes=list(t.encode())) for i, t in enumerate(pieces)])
        raw = dict(invocation_id='synthetic-1', request=dict(req['params'], return_tokens=True, n_probs=1), response=response)
    else:
        raw = dict(invocation_id='synthetic-1', argv=argv, exit_code=0, stdout='', stderr='version: synthetic (build 1, commit fixture)\nbuilt with synthetic for fixture\n',
                   checkpoint_mounted=False, checkpoint_loaded=False, cgroup=dict(invocation_id='synthetic-1',
                   before_teardown=True, **{'memory.peak': 17 << 20, 'memory.max': 1 << 30}))
    return package, admission, runtime, raw


def build(kind=STORY, change=None):
    pkg, adm, run, raw = fixture(kind)
    if change:
        change(pkg, run, raw)
    files = {observed.RUNTIME: wire(run), observed.RAW: wire(raw)}
    doc = observed.build_observed_report(pkg, RID, LAB, adm, files)
    return pkg, doc, files


def test_complete_native_report_and_markdown():
    pkg, doc, files = build()
    assert not report_problems(doc, pkg) and not admission_problems(doc, pkg, RID)
    assert not observed.validate_observed_report(doc, pkg, lambda name, limit: files[name])
    assert verdict_of(doc) == 'pass'
    assert doc['results'][0]['samples'] == [12]
    assert set(doc['sections']) == {'setup', 'results', 'deviations'}
    assert all(ref['sha256'] == hashlib.sha256(files[ref['name']]).hexdigest() for ref in doc['files'])
    assert '12' in observed.render_report(doc) and RID in observed.render_report(doc)
    assert b'"id": 0' in files[observed.RAW] and 'é'.encode() in files[observed.RAW]


@pytest.mark.parametrize('change', [
    lambda p,r,x: x['response'].pop('tokens'),
    lambda p,r,x: x.update(response=None),
    lambda p,r,x: x.update(request=None),
    lambda p,r,x: x.update(http_status=503),
    lambda p,r,x: x.update(response_body_base64='e30='),
    lambda p,r,x: x['response'].update(generation_settings=None),
    lambda p,r,x: r.update(launch=None, model=None),
    lambda p,r,x: r.update(inference_ran=False),
    lambda p,r,x: x['response'].update(error={'message': 'engine failure'}),
    lambda p,r,x: x['response'].update(truncated=True),
    lambda p,r,x: x['request'].update(return_tokens=False),
    lambda p,r,x: x['response'].update(tokens=[]),
    lambda p,r,x: x['response'].update(tokens_predicted=11, stop_type='eos'),
    lambda p,r,x: x['response']['tokens'].__setitem__(0, False),
    lambda p,r,x: x['response']['completion_probabilities'][0].update(bytes=[]),
    lambda p,r,x: r.update(manifest_digest=CONFIG),
    lambda p,r,x: r['model'].update(sha256='0'*64),
    lambda p,r,x: r.update(request_id='stale'),
    lambda p,r,x: r.update(arm='stale'),
    lambda p,r,x: r.update(contract_sha256='0'*64),
    lambda p,r,x: x.update(invocation_id='old'),
    lambda p,r,x: x['request'].update(seed=1234),
    lambda p,r,x: x['response']['generation_settings'].update(seed=7),
    lambda p,r,x: p['lab_task'].update(extensions={'spark.agent-v1': {'attempt_id': 'new-permitted-attempt'}}),
    lambda p,r,x: r['launch'].update(limits={}),
    lambda p,r,x: p['contract']['document']['workload'].update(tool='unobserved-tool'),
    lambda p,r,x: p['contract']['document']['workload'].update(argv=['--version']),
    lambda p,r,x: p['contract']['document']['workload'].update(env={'ENGINE_MODE': 'new'}),
    lambda p,r,x: r.update(state='timeout'),
    lambda p,r,x: r.update(state='startup_failed'),
    lambda p,r,x: r.update(state='model_unavailable'),
])
def test_incomplete_or_contradictory_story_cannot_pass(change):
    pkg, doc, files = build(change=change)
    assert verdict_of(doc) != 'pass'
    assert doc['setup']['deviations']
    assert doc['setup']['deviations'][0] in observed.render_report(doc, pkg, files)
    if any(issue.startswith(('response/response_body_base64:', 'response/http_status:')) for issue in doc['setup']['deviations']):
        assert not doc['results']
    assert not report_problems(doc, pkg)
    doc['outcome'] = 'completed'
    doc['checks'] = [dict(test_id='smoke', arm='candidate', check='tokens_present', verdict='pass')]
    assert observed.validate_observed_report(doc, pkg, lambda name, limit: files[name])


def test_reconstructed_historical_rejection():
    pkg, doc, _ = build()
    del doc['sections']
    del doc['results'][0]['samples']
    doc['results'][0]['value'] = 12
    reasons = ' '.join(report_problems(doc, pkg))
    for item in ('raw samples', 'setup', 'results', 'deviations'):
        assert item in reasons


@pytest.mark.parametrize('change', [
    lambda p,r,x: x['cgroup'].update({'memory.max': 2 << 30}), lambda p,r,x: x['cgroup'].update({'memory.peak': 1 << 30}),
    lambda p,r,x: x.update(stderr='some unrelated nonempty output'), lambda p,r,x: x.pop('cgroup'), lambda p,r,x: x.update(exit_code=1), lambda p,r,x: x.update(checkpoint_loaded=True),
    lambda p,r,x: x['cgroup'].update(invocation_id='different'), lambda p,r,x: x['cgroup'].update(before_teardown=False),
])
def test_version_evidence_requires_same_live_cgroup_and_no_model(change):
    pkg, doc, _ = build(VERSION, change)
    assert verdict_of(doc) != 'pass' and not report_problems(doc, pkg)


def test_version_probe_passes_without_checkpoint():
    pkg, doc, _ = build(VERSION)
    assert verdict_of(doc) == 'pass' and not report_problems(doc, pkg)
    assert doc['results'][0]['samples'] == [17 << 20]


@pytest.mark.parametrize('missing', [None, 'engine_started', 'model_loaded', 'inference_ran',
                                     'http_status', 'response_body_base64'])
def test_manager_requires_native_response_and_lifecycle_for_real_execution(missing):
    def capture(pkg, run, raw):
        pkg['lab_task']['extensions'][observed.MODE_EXTENSION] = 'real'
        run['evidence_mode'] = 'real'  # Simulate what the deployed sender claims.
        raw.update(http_status=200, response_body_base64=base64.b64encode(wire(raw['response'])).decode())
        if missing in run:
            del run[missing]
        elif missing is not None:
            del raw[missing]

    pkg, report, files = build(change=capture)
    assert (verdict_of(report) == 'pass') == (missing is None)
    assert not observed.validate_observed_report(report, pkg, lambda name, limit: files[name])
    if missing:
        report['checks'][0]['verdict'] = 'pass'
        assert observed.validate_observed_report(report, pkg, lambda name, limit: files[name])


def test_extra_profiling_request_is_preserved_and_not_claimed():
    def request_nsys(pkg, run, raw):
        pkg['lab_task']['tests'].append(dict(id='nsys', arms=['candidate'], measure=['trace_count']))
        pkg['contract']['document']['measurement']['metrics']['trace_count'] = dict(unit='count')
    pkg, doc, _ = build(change=request_nsys)
    assert verdict_of(doc) != 'pass' and doc['not_run'][0]['test_id'] == 'nsys'
    assert not report_problems(doc, pkg)


def capture_fixture_response(package, invocation, response_body, status=200):
    """Real HTTP and production evidence client with only the engine response simulated."""
    import base64
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from threading import Thread
    from urllib.request import ProxyHandler, build_opener
    from deploy.lab_agent.workload_client import stories_response

    wire_requests = []

    class SyntheticEngine(BaseHTTPRequestHandler):
        def do_POST(self):
            wire_requests.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
            self.send_response(status)
            self.end_headers()
            self.wfile.write(response_body)

        def log_message(self, *args):
            pass

    with HTTPServer(('127.0.0.1', 0), SyntheticEngine) as server:
        server.timeout = 2
        worker = Thread(target=server.handle_request)
        worker.start()
        try:
            result = stories_response(dict(package=package, timeout=2, invocation_id=invocation),
                                      f'http://127.0.0.1:{server.server_port}', build_opener(ProxyHandler({})))
        finally:
            worker.join()
    params = package['contract']['document']['workload']['requests'][0]['params']
    assert wire_requests == [('/completion', dict(params, return_tokens=True, n_probs=1))]
    assert result['request'] == wire_requests[0][1] and result['http_status'] == status
    assert base64.b64decode(result['response_body_base64'], validate=True) == response_body
    return result


def test_engine_non_json_error_retains_bytes():
    import base64
    pkg, adm, run, _ = fixture()
    response = capture_fixture_response(pkg, run['invocation_id'], b'fixture server unavailable', status=503)
    assert base64.b64decode(response['response_body_base64']) == b'fixture server unavailable'
    files = {observed.RUNTIME: wire(run), observed.RAW: wire(response)}
    report = observed.build_observed_report(pkg, RID, LAB, adm, files)
    assert verdict_of(report) != 'pass'
    assert '503' in observed.render_report(report, pkg, files)


def dispatch_observed_smoke(store, tmp_path, monkeypatch, *, kind=STORY, contract_id=STORY,
                            hardware=False, mailbox_url=None, send_key='synthetic-smoke'):
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.lab_manager import LabManager
    from test_lab_manager import build as successful_test_build
    from test_lab_release import EXECUTABLE, oci_layout

    pkg, _, run, raw = fixture(kind)
    name = 'synthetic-stories' if kind == STORY else 'synthetic-version'
    pack = []
    contract = pkg['contract']['document']
    if kind == STORY:
        weights = tmp_path / 'stories260K.gguf'
        weights.write_bytes(b'Synthetic fixture for testing evidence transfer only.\n')
        model = dict(name=weights.name, size=weights.stat().st_size, sha256=hashlib.sha256(weights.read_bytes()).hexdigest())
        contract['subject']['model']['files'] = [model]
        run['model'] = dict(model, target='/fixture.gguf')
        pack.append(weights)
    contract['contract_id'] = contract_id
    contract_file = tmp_path / 'contract.json'
    contract_file.write_bytes(wire(contract))
    store.create_task(dict(task_id=name, objective='Test smoke report transport', contract_id=str(contract_file)))
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', mailbox_url or str(tmp_path / 'mailbox'))
    if mailbox_url:
        from test_lab_http import FACTORY, LAB as agent_credential, remote
        monkeypatch.setenv('FACTORY_LAB_TOKEN', FACTORY)
        monkeypatch.setenv('FACTORY_LAB_CACHE', str(tmp_path / 'factory-cache'))
        lab_mailbox = remote(mailbox_url, agent_credential, tmp_path, 'agent')
    manager = LabManager(store, route='mailbox')
    agent = LabAgent(lab_mailbox if mailbox_url else manager.mailbox, LAB['name'], LAB['kind'], 'spark-gb10',
                     state=tmp_path / 'lab-state')
    exe = hashlib.sha256(EXECUTABLE).hexdigest()
    task = pkg['lab_task']
    if hardware:
        del task['extensions']  # Normal production composition defaults to hardware evidence.
    purpose = ('Request one Stories completion and verify all 12 generated tokens against their native IDs and emitted bytes.'
               if kind == STORY else 'Run the checkpoint-free version and memory probe.')
    task.update(schema='factory.lab-task/1', purpose=purpose,
                contract=dict(id=contract_id), subjects=dict(engine=dict(kind='native_build', identity=dict(executable_sha256=exe),
                    build_attempt_id=successful_test_build(store, name, exe))))
    layout = oci_layout(tmp_path / 'image')
    sealed = manager.release(name, pack_files=pack, engine=dict(oci_layout=str(layout), platform='linux/arm64',
        executable=dict(path='/opt/llamacpp/llama-server', sha256=exe)), launch={'candidate': run['launch']})
    package_id = manager.compose(name, task, release=sealed['release_digest'])['package_id']
    rid = manager.send(name, package_id, send_key)['request_id']
    assert [entry['request_id'] for entry in agent.inbox()] == [rid]
    agent.accept(rid)
    admission = agent.admit(rid, verify=True)
    assert admission['decision'] == 'admitted', admission['problems']
    package = agent.mailbox.package(rid)
    run.update(request_id=rid, package_id=package_id, release_digest=admission['release_digest'],
               contract_sha256=admission['contract_sha256'], manifest_digest=admission['image']['manifest_digest'],
               config_digest=admission['image']['config_digest'], executable_sha256=exe)
    return manager, agent, package, admission, run, raw


@pytest.mark.parametrize('case', ['accepted', 'independent-rejection', 'count-only', 'startup-failed',
                                  'large-diagnostic', 'renamed-forged-pass', 'renamed-accepted'])
def test_smoke_report_command_to_manager_receipt(store, tmp_path, monkeypatch, case, server):
    """Real compose, transfer, admission, producer CLI, mailbox and Store; synthetic engine/response."""
    contract_id = 'different-model-completion' if case.startswith('renamed-') else STORY
    manager, agent, package, admission, run, raw = dispatch_observed_smoke(
        store, tmp_path, monkeypatch, contract_id=contract_id, mailbox_url=server[0], send_key=case)
    name, rid = package['origin']['task_id'], run['request_id']
    if case in ('count-only', 'renamed-forged-pass'):
        raw['response'].pop('completion_probabilities')
        raw['response']['tokens'] = []
    elif case in ('startup-failed', 'large-diagnostic'):
        run.update(state='startup_failed', ready=False, engine_started=False, model_loaded=False, inference_ran=False)
        del run['model']
        raw = dict(invocation_id=run['invocation_id'], error='Synthetic runner stopped before model load.')
        if case == 'large-diagnostic':
            # Deliberately cross the Store preview boundary with error evidence, holding n_predict at 12.
            raw['error'] = '\n'.join(f'Fixture diagnostic record {i:04d}' for i in range(3000)) + '\nEND-OF-ERROR'
    if case in ('accepted', 'count-only', 'independent-rejection', 'renamed-forged-pass', 'renamed-accepted'):
        raw = capture_fixture_response(package, run['invocation_id'], wire(raw['response']))
    agent.progress(rid, 'Synthetic runner observations captured')
    out = tmp_path / 'synthetic-example'
    files = out / 'files'
    files.mkdir(parents=True)
    (files / observed.RAW).write_bytes(wire(raw))
    (files / observed.RUNTIME).write_bytes(wire(run))
    if case == 'count-only':
        # Exercise retrieval beyond the store's 64 KiB display preview.
        (files / 'runner.log').write_bytes(b'synthetic evidence transfer test\n' * 4096 + b'final record\n')
    (out / 'package.json').write_bytes(wire(package))
    (out / 'admission.json').write_bytes(wire(admission))
    observed.main(['--package', str(out / 'package.json'), '--admission', str(out / 'admission.json'), '--output', str(out)])
    report = json.loads((out / 'report.json').read_bytes())
    paths = {p.name: p for p in files.iterdir()}
    assert agent.check_report(rid, report, paths) == []
    if case in ('independent-rejection', 'renamed-forged-pass'):
        if case == 'renamed-forged-pass':
            report['outcome'] = 'completed'
            report['checks'][0]['verdict'] = 'pass'
            problem = 'checks: differs from linked execution evidence'
        else:
            report['results'][0]['samples'] = [1200]
            problem = 'results: differs from linked execution evidence'
        assert problem in agent.check_report(rid, report, paths)
        # A separate external publisher can post directly. The receiving Manager must catch this too.
        refs = [agent.mailbox.attach(rid, paths[row['name']], row['name'], row['media_type']) for row in report['files']]
        message = agent.mailbox.post(rid, 'lab', 'report', report, refs)
        receipt = manager.report(name, rid)
        assert receipt['report_message_id'] == message['id'] and not receipt['valid']
        assert problem in receipt['problems']
        assert store.artifact_bytes(name, receipt['report_artifact_id'])
        from jiuwenswarm.factory.lab_report_custody import export_received_report
        target = tmp_path / 'manager-rejection'
        assert export_received_report(manager, name, rid, target) == receipt
        assert json.loads((target / 'received-envelope.json').read_bytes()) == message
        assert (target / 'files' / observed.RAW).read_bytes() == paths[observed.RAW].read_bytes()
        assert receipt['problems'][0] in (target / 'report.md').read_text()
        assert not (target / 'report.json').exists()
        return
    message = agent.report(rid, report, paths)
    receipt = manager.report(name, rid)
    expected_verdict = {'accepted': 'pass', 'renamed-accepted': 'pass', 'count-only': 'incomplete', 'startup-failed': 'fail', 'large-diagnostic': 'fail'}[case]
    assert receipt['report_message_id'] == message['id'] and receipt['valid']
    assert receipt['report']['verdict'] == expected_verdict
    for row in receipt['report']['files']:
        assert store.artifact_bytes(name, row['artifact_id']) == paths[row['name']].read_bytes()
    from jiuwenswarm.factory.lab_report_custody import export_received_report
    sender = (files / 'report.md').read_text()
    assert 'Receiving-side validation and downstream acceptance are pending' in sender
    for ref in message['body']['files']:
        paths[ref['name']].unlink()
    received_dir = tmp_path / 'manager-export'
    with monkeypatch.context() as context:
        # retrieval is possible even after both the worker and mailbox have disappeared
        context.setattr(manager, 'report', lambda *a: pytest.fail('recipient export used the live mailbox'))
        if case == 'accepted':
            from jiuwenswarm.factory import lab_report_custody
            # The receiving installation was upgraded after this report was accepted.
            renderer = lab_report_custody.render_report
            context.setattr(lab_report_custody, 'render_report', lambda *args, **kw: renderer(*args, **kw) + '\nReceiver revision 2\n')
        assert export_received_report(manager, name, rid, received_dir) == receipt
        if case == 'accepted':
            assert 'Receiver revision 2' in (received_dir / 'report.md').read_text()
            assert (received_dir / 'files/report.md').read_text() == sender
    assert json.loads((received_dir / 'report.json').read_bytes()) == message['body']
    assert hashlib.sha256((received_dir / 'report.json').read_bytes()).hexdigest() == receipt['report_sha256']
    for ref in message['body']['files']:
        blob = (received_dir / 'files' / ref['name']).read_bytes()
        assert (len(blob), hashlib.sha256(blob).hexdigest()) == (ref['size'], ref['sha256'])
    assert (received_dir / 'files' / 'report.md').read_text() == sender
    view = (received_dir / 'report.md').read_text()
    assert 'valid=true' in view and receipt['report_message_id'] in view and receipt['evidence_id'] in view
    for heading in ['Summary and scope', 'Setup and execution', 'Results and tool coverage', 'Raw evidence, deviations and errors', 'Verdict and report return']:
        assert heading in view and heading in sender
    assert 'Synthetic execution' in view and expected_verdict in view
    if case in ('accepted', 'renamed-accepted'):
        for fact in [raw['request']['prompt'], json.dumps(raw['response']['content'], ensure_ascii=False), str(list(range(12))),
                     run['model']['sha256'], run['config_digest'], '1073741824', '0.0', 'GSM8K', 'Nsight Compute']:
            assert fact in view
    elif case == 'count-only':
        assert report['results'][0]['samples'] == [12] and 'native generation IDs' in view
        assert report['checks'][0]['verdict'] == 'not_run'
        assert (received_dir / 'files' / 'runner.log').read_bytes().endswith(b'final record\n')
    else:
        assert not report['results'] and 'startup_failed' in view and 'inference ran `false`' in view
        if case == 'large-diagnostic':
            assert len(sender.encode()) > 65536
            assert 'END-OF-ERROR' in sender and 'END-OF-ERROR' in view
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.ccs.lab_manager.check import check
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', name)
    monkeypatch.setenv('FACTORY_LAB_ROUTE', 'mailbox')
    source = dict(request_id=rid)
    result = dispatch(store.scoped(name), name, 'lab_manager.report', {'inputs': source})
    checked = check(dict(operation='report', source=source, product=dict(result=result)))
    assert checked['done'], checked
    (received_dir / 'product-check.json').write_bytes(wire(checked))


def test_missing_token_evidence_is_reported_as_unproven():
    _, doc, _ = build(change=lambda p, r, x: x['response'].update(tokens=[]))
    assert doc['outcome'] == 'partial' and doc['checks'][0]['verdict'] == 'not_run'
    assert doc['results'][0]['samples'] == [12]
    assert 'Returned native IDs: 0' in doc['sections']['results']


@pytest.mark.parametrize('supplied_mode', [None, 'unknown', 'synthetic'])
def test_receiving_manager_enforces_sealed_hardware_mode(store, tmp_path, monkeypatch, supplied_mode):
    """Use synthetic inputs to exercise the real receiver with missing hardware observations."""
    manager, agent, pkg, adm, run, raw = dispatch_observed_smoke(store, tmp_path, monkeypatch, hardware=True)
    assert pkg['lab_task']['extensions'][observed.MODE_EXTENSION] == 'real'
    rid = run['request_id']
    for name in ('engine_started', 'model_loaded', 'inference_ran', 'evidence_mode'):
        del run[name]
    if supplied_mode is not None:
        run['evidence_mode'] = supplied_mode
    files = {observed.RUNTIME: wire(run), observed.RAW: wire(raw)}
    report = observed.build_observed_report(pkg, rid, LAB, adm, files)
    assert not report['results'] and verdict_of(report) == 'incomplete'
    details = report['checks'][0]['detail']
    for key in ('evidence_mode', 'engine_started', 'model_loaded', 'inference_ran', 'http_status', 'response_body_base64'):
        assert key in details
    refs = []
    for ref in report['files']:
        path = tmp_path / ref['name']
        path.write_bytes(files[ref['name']])
        refs.append(manager.mailbox.attach(rid, path, ref['name'], ref['media_type']))
    if supplied_mode is None:
        # An old sender could produce a schema-complete pass from this limited evidence.
        # The receiver uses its own sealed package, including the hardware requirement.
        legacy = dict(pkg, lab_task=dict(pkg['lab_task'], extensions={}))
        report = observed.build_observed_report(legacy, rid, LAB, adm, files)
        assert verdict_of(report) == 'pass' and not report_problems(report, pkg)
    manager.mailbox.post(rid, 'lab', 'report', report, refs)
    receipt = manager.report(pkg['origin']['task_id'], rid)
    assert receipt['valid'] == (supplied_mode is not None)
    if supplied_mode is None:
        assert any('evidence_mode' in p for p in receipt['problems'])
    else:
        assert receipt['report']['verdict'] == 'incomplete'


def test_version_exit_failure_independent_of_missing_memory_sample():
    def failed(p, r, x):
        del x['cgroup']
        x['exit_code'] = 1
    _, doc, _ = build(VERSION, failed)
    assert doc['outcome'] == 'failed' and doc['checks'][0]['verdict'] == 'fail' and not doc['results']


def test_extra_request_expectation_is_never_dropped():
    def extra(pkg, r, x):
        pkg['contract']['document']['workload']['requests'][0]['expect'] = {'unknown_timing': 7}
    _, doc, _ = build(change=extra)
    assert verdict_of(doc) != 'pass' and 'unknown_timing' in doc['sections']['deviations']


def test_invalid_unicode_in_evidence_is_an_actionable_error():
    pkg, doc, files = build()
    raw = json.loads(files[observed.RAW])
    raw['response']['content'] = chr(0xd800)
    files[observed.RAW] = json.dumps(raw).encode()
    diagnostics = observed.validate_observed_report(doc, pkg, lambda name, limit: files[name])
    assert observed.RAW in diagnostics[0] and 'invalid JSON' in diagnostics[0]


def test_visible_unicode_with_coalesced_rows_retains_ids_without_claiming_pieces():
    def coalesced(p, r, x):
        x['response']['completion_probabilities'].pop(1)
    _, doc, files = build(change=coalesced)
    response = json.loads(files[observed.RAW])['response']
    assert response['tokens'] == list(range(12)) and 'é' in response['content']
    assert doc['checks'][0]['verdict'] == 'not_run'


def test_rendering_does_not_make_an_independent_authors_wording_mandatory():
    pkg, doc, files = build(change=lambda p, r, x: r.pop('report_rendering'))
    doc['sections']['results'] = 'The original response and the observed count are attached.'
    doc['checks'][0]['detail'] = 'See the two verified attachments.'
    assert observed.validate_observed_report(doc, pkg, lambda name, limit: files[name]) == []

def test_runner_cannot_disable_verified_incomplete_explanation():
    def count_only(pkg, run, raw):
        run.pop('report_rendering')
        raw['response']['tokens'] = []
    pkg, doc, files = build(change=count_only)
    assert doc['checks'][0]['verdict'] == 'not_run'
    doc['summary'] = doc['sections']['results'] = 'All 12 native token IDs verified.'
    problems = observed.validate_observed_report(doc, pkg, lambda name, limit: files[name])
    assert any(p.startswith('summary:') for p in problems)
    assert any(p.startswith('sections:') for p in problems)


@pytest.mark.parametrize('contract_id,exact_count,expected', [
    ('different-model', None, 'pass'), ('different-model', 12, 'fail'), ('different-model', 8, 'pass'),
    (STORY, None, 'fail'),
])
def test_eos_uses_contracted_expectation_separately_from_generation_cap(contract_id, exact_count, expected):
    def stop_after_eight(package, run, raw):
        package['contract']['id'] = contract_id
        contract = package['contract']['document']
        contract['contract_id'] = contract_id
        if exact_count is not None:
            contract['workload']['requests'][0]['expect'] = {'generated_tokens': exact_count}
        run['contract_sha256'] = package['contract']['sha256'] = hashlib.sha256(wire(contract)).hexdigest()
        answer = raw['response']
        answer['tokens'] = answer['tokens'][:8]
        answer['completion_probabilities'] = answer['completion_probabilities'][:8]
        answer.update(content=''.join(x['token'] for x in answer['completion_probabilities']),
                      tokens_predicted=8, stop_type='eos')
    pkg, doc, files = build(change=stop_after_eight)
    assert doc['checks'][0]['verdict'] == expected and doc['results'][0]['samples'] == [8]
    assert not observed.validate_observed_report(doc, pkg, lambda n, size: files[n])
    markdown = observed.render_report(doc, pkg, files)
    assert 'Stop reason' in markdown and 'eos' in markdown
    assert ('At least one and at most 12' in markdown) == (expected == 'pass' and exact_count is None)


def test_missing_native_evidence_requires_explicit_unproven_status():
    pkg, report, _ = build()
    pkg['contract']['id'] = 'another-model'
    report['files'] = []
    report['contract']['id'] = 'another-model'
    def unread(name, size):
        pytest.fail('no verified file is available')
    assert 'missing interpretable execution evidence' in observed.validate_observed_report(report, pkg, unread)[0]
    report['outcome'], report['checks'][0]['verdict'] = 'partial', 'not_run'
    assert any('missing bound execution evidence' in p for p in observed.validate_observed_report(report, pkg, unread))
    report['results'] = []
    report['not_run'] = [{'test_id': 'smoke', 'reason': 'No native response evidence.'}]
    assert not observed.validate_observed_report(report, pkg, unread)


def test_readable_report_omits_local_paths_in_errors_and_retains_raw_evidence():
    message = "FileNotFoundError: '/tmp/private mailbox/weights.gguf'"
    pkg, doc, files = build(change=lambda p, r, x: x.update(error=message))
    assert message == json.loads(files[observed.RAW])['error']
    markdown = observed.render_report(doc, pkg, files)
    assert '/tmp/private mailbox' not in markdown and 'original diagnostic' in markdown
