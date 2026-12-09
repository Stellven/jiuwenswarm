"""Factory sender acceptance for one retained engine per Lab request."""
import copy
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import canonical
from jiuwenswarm.factory.lab_manager import LabManager, dispatch
from jiuwenswarm.factory.lab_packaging import SourceDeliveryPipeline
from jiuwenswarm.factory.native_cpu_engine import bundle
from jiuwenswarm.factory.store import ArtifactConflict, ScopeDenied


def sha(data):
    return hashlib.sha256(data).hexdigest()


def successful_build(store, root, commit, *, legacy=False, **binding):
    folder = root / commit
    folder.mkdir()
    binary = folder / 'llama-server'
    binary.write_bytes(commit.encode())
    source = {'commit': commit, 'tree': 'c' * 40}
    record = dict(status='success', source=source, flags=[], toolchain={}, target='spark-gb10',
                  platform='linux/arm64', sm='121', base_image='runtime',
                  runtime_files={binary.name: sha(binary.read_bytes())},
                  executable={'path': str(binary), 'sha256': sha(binary.read_bytes())})
    archive = bundle(record, folder)
    if legacy:
        import tarfile
        manifest_file = folder / 'compiled-engine.json'
        manifest = json.loads(manifest_file.read_bytes())
        manifest['files'] = record['runtime_files']
        manifest_file.write_bytes(canonical(manifest).encode())
        with tarfile.open(archive, 'w') as tar:
            tar.add(binary, arcname='bin/' + binary.name)
            tar.add(manifest_file, arcname='manifest.json')

    attempt = store.create_attempt('compiled', dict(kind='build', idem_key=commit, fingerprint=commit,
                                                    request=dict(target='spark-gb10', source=source, **binding)))
    attempt_id = attempt['attempt_id']
    archive_id, receipt_id = attempt_id + ':compiled-engine', attempt_id + ':receipt'
    retained = store.put_artifact('compiled', archive_id, archive, 'application/vnd.factory.compiled-engine+tar', attempt_id)
    receipt = dict(delivery='native', target='spark-gb10', request_fingerprint=commit,
                   compiled_engine={'artifact_id': archive_id, 'sha256': retained['sha256']},
                   executable=record['executable'])
    store.put_artifact('compiled', receipt_id, canonical(receipt).encode(), 'application/json', attempt_id)
    store.transition_attempt('compiled', attempt_id, 'running')
    store.transition_attempt('compiled', attempt_id, 'succeeded', result_refs=[archive_id, receipt_id])
    return attempt_id


@pytest.fixture
def compiled(store, tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_LAB_MANAGER_URL', raising=False)
    monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', 'http://127.0.0.1:1')
    monkeypatch.setenv('FACTORY_LAB_TOKEN', 'local-test-token')
    pack = tmp_path / 'pack'
    pack.mkdir()
    (pack / 'model.gguf').write_bytes(b'model contents')
    (pack / 'settings.json').write_bytes(b'{}')
    manifest = pack / 'manifest.json'
    manifest.write_bytes(canonical(dict(format='factory.pack-manifest/1', files=[
        dict(name=p.name, bytes=p.stat().st_size, sha256=sha(p.read_bytes()))
        for p in sorted(pack.iterdir())])).encode())
    tests = [dict(id=name, profiled=profiled, workload=dict(ref='prompt_512', sha256='1' * 64),
                  benchmark=dict(ref='bench', sha256='2' * 64), repeats=3)
             for name, profiled in [('greedy', False), ('profile', True)]]
    task = dict(lab_task_id='evaluation-1', purpose='acceptance', lab_profile='spark-gb10',
                assembly_recipe=dict(ref='llama-spark-runtime', sha256='3' * 64),
                model=dict(pack_manifest_sha256=sha(manifest.read_bytes()), pack_manifest_size=manifest.stat().st_size,
                           source_ref='pack-registry:authorized-fixture'),
                arm=dict(id='C1', args=['--ctx-size', '4096'], env={}), tests=tests, extensions={'sample': True})
    source = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'
    contract = json.loads(source.read_bytes())
    task['tests'][0]['workload']['sha256'] = contract['inputs']['prompt_512']['sha256']
    task['tests'][1]['workload']['sha256'] = contract['inputs']['prompt_512']['sha256']
    contract.setdefault('extensions', {})['factory.compiled-lab-task'] = {
        key: task[key] for key in ('assembly_recipe', 'model', 'tests', 'arm', 'extensions')}
    pinned = tmp_path / 'contract.json'
    pinned.write_text(json.dumps(contract, indent=2) + '\n')
    store.create_task(dict(task_id='compiled', objective='evaluate a retained engine',
                           contract_id=str(pinned), constraints={'contract_sha256': sha(pinned.read_bytes()), 'lab_delivery': 'custody'}))
    release = LabManager(store).release('compiled', pack_manifest=str(manifest), shard_parts=False)
    return task, pinned, release['release_digest']


def compose(store, task, attempt_id, **kwargs):
    return dispatch(store, 'compiled', 'compose',
                    dict(lab_task=task, node_id='delivery', compiled_engine=dict(build_attempt_id=attempt_id), **kwargs))


def test_scheduler_admits_builder_only_for_pinned_compiled_custody(store, compiled):
    from jiuwenswarm.factory import node_finalize, scheduler

    task = store.get_task('compiled')
    contract, _ = LabManager(store)._contract(task, task['contract_id'])
    cc = 'factory.builder'
    prelim = dict(node_id='build', kind='build', stage='preliminary', objective='Build the retained engine',
                  hands_to='next_node',
                  outputs=[dict(name='engine', kind='evidence', criteria=['Retain the compiled engine.'])],
                  ccs=[dict(cc=cc, outputs=['engine'], checker={'tools': []})],
                  verifier={'review': True})
    final = node_finalize.draft_final(prelim)
    assert scheduler.proposal_problems(contract, None, prelim, final, {cc}, task) == []
    for uncompiled in (dict(contract, extensions={}), dict(contract, scope={'source_only': True})):
        problems = scheduler.proposal_problems(uncompiled, None, prelim, final, {cc}, task)
        assert len(problems) == 1
        assert 'Lab Manager owns compilation' in problems[0]


def test_compiled_sender_seals_one_engine_and_resumes_missing_only(store, compiled, tmp_path, monkeypatch):
    task, contract, release = compiled
    attempt_id = successful_build(store, tmp_path, 'a' * 40)
    summary = compose(store, task, attempt_id, release=release)
    assert compose(store, task, attempt_id, release=release) == summary
    package = json.loads(store.artifact_bytes('compiled', summary['artifact_id']))
    assert package['schema'] == 'factory.lab-package/2'
    assert set(package) == {'schema', 'package_id', 'origin', 'contract', 'compiled_engine', 'lab_task'}
    assert package['origin']['candidate_id'] == 'a' * 40
    assert package['contract']['document'].encode('utf-8') == contract.read_bytes()
    assert package['contract']['sha256'] == sha(contract.read_bytes())
    assert package['lab_task'] == dict(task, arm=dict(task['arm'], role='candidate'))
    assert summary['engine_id'] == package['compiled_engine']['archive']['sha256']
    requests, received, batches = [], {}, []
    receiver = SourceDeliveryPipeline(tmp_path / 'lab-deliveries.json')

    def call(self, method, path, value=None, ok=(200, 201)):
        assert method == 'POST'
        if path == '/v1/packages/v2':
            requests.append(value)
            assert value['package'] == package
            wire = json.loads(canonical(value))
            accepted = receiver.accept_v2_compiled_package(
                wire['package'], delivery_key=wire['delivery_key'], request_id=wire['request_id'])
            assert accepted['delivery']['contract']['document'] == json.loads(contract.read_bytes())
            return accepted
        assert path.endswith('/blobs') and len(requests) == 1
        batches.append([row['sha256'] for row in value['blobs']])
        return dict(missing=[row for row in value['blobs'] if row['sha256'] not in received])

    def upload(self, request_id, row, source, progress=None):
        with source.open('rb') as file:
            data = file.read()
        assert row['sha256'] == sha(data) and row['size'] == len(data)
        received[row['sha256']] = data
        return len(data)

    monkeypatch.setattr(RemoteMailbox, '_call', call)
    monkeypatch.setattr(RemoteMailbox, 'blob_upload', upload)
    inputs = dict(package_id=summary['package_id'], idem_key='candidate-A')
    sent = dispatch(store, 'compiled', 'send', inputs)
    retried = dispatch(store, 'compiled', 'send', inputs)
    assert sent['request_id'] == retried['request_id']
    assert sent['custody_receipt'] == retried['custody_receipt']
    assert len(requests) == 1
    assert len(received) == 5 and len(batches) == 6
    assert batches[1] == [task['model']['pack_manifest_sha256']]
    assert sent['transfer']['state'] == 'package_blobs_transferred'
    assert retried['transfer']['pack_members']['sent_bytes'] == 0
    assert dispatch(store, 'compiled', 'status', dict(request_id=sent['request_id']))['state'] == 'custody_acknowledged'

    baseline = dict(task, arm=dict(task['arm'], id='A', role='baseline'))
    other = compose(store, baseline, successful_build(store, tmp_path, 'b' * 40), release=release)
    assert other['engine_id'] != summary['engine_id']
    other_package = json.loads(store.artifact_bytes('compiled', other['artifact_id']))
    assert other_package['lab_task']['arm']['role'] == 'baseline'
    assert other_package['lab_task']['lab_task_id'] == package['lab_task']['lab_task_id']
    with pytest.raises(ArtifactConflict):
        dispatch(store, 'compiled', 'send', dict(inputs, package_id=other['package_id']))
    with pytest.raises(ScopeDenied, match='originating delivery node'):
        LabManager(store).send('compiled', other['package_id'], 'different-key', actor_node='sibling')


def test_compiled_sender_checks_pins_shape_and_legacy_archive(store, compiled, tmp_path):
    task, _, release = compiled
    attempt_id = successful_build(store, tmp_path, 'a' * 40)
    with pytest.raises(ValueError, match='exactly one'):
        dispatch(store, 'compiled', 'compose', dict(lab_task=task, node_id='delivery',
                 compiled_engine=dict(build_attempt_id=attempt_id, baseline_engine='other')))
    changed = copy.deepcopy(task)
    changed['tests'].reverse()
    with pytest.raises(ValueError, match='tests differs from the pinned contract'):
        compose(store, changed, attempt_id, release=release)
    changed = copy.deepcopy(task)
    changed['arm']['role'] = 'baseline'
    with pytest.raises(ValueError, match='role differs'):
        compose(store, changed, attempt_id, release=release)
    changed = copy.deepcopy(task)
    changed['model'].pop('pack_manifest_size')
    with pytest.raises(ValueError, match='pack_manifest_size'):
        compose(store, changed, attempt_id, release=release)
    old_attempt = successful_build(store, tmp_path, 'b' * 40, legacy=True)
    with pytest.raises(ValueError, match='compiled_archive_legacy_layout'):
        compose(store, task, old_attempt, release=release)


def test_compiled_receiver_custody_does_not_claim_transfer(store, compiled, tmp_path, monkeypatch):
    task, _, _ = compiled
    attempt_id = successful_build(store, tmp_path, 'a' * 40)
    composed = compose(store, task, attempt_id)

    def acknowledge(self, package, request_id, delivery_key):
        receipt = dict(schema='factory.lab-custody-receipt/1', package_schema=package['schema'],
                       package_id=package['package_id'], engine_id=composed['engine_id'],
                       payload_sha256=sha(canonical(package).encode()), arm_id='C1', role='candidate',
                       request_id=request_id, delivery_key=delivery_key, **package['origin'])
        return dict(request_id=request_id, custody_receipt=receipt)

    def missing(self, request_id, wanted):
        raise RemoteError('Unknown v2 target', status=404)

    monkeypatch.setattr(RemoteMailbox, 'submit_compiled_package', acknowledge)
    monkeypatch.setattr(RemoteMailbox, 'blobs_missing', missing)
    sent = dispatch(store, 'compiled', 'send', dict(package_id=composed['package_id'], idem_key='posted'))
    assert sent['state'] == 'custody_acknowledged'
    assert sent['transfer'] == {'state': 'receiver_blob_intake_unavailable'}


@pytest.mark.parametrize('kind', ['native_build', 'artifact'])
def test_compose_defaults_archive_subject_to_v2_and_refuses_legacy_send(store, compiled, tmp_path, kind):
    task, _, _ = compiled
    attempt = successful_build(store, tmp_path, 'a' * 40)
    subject = dict(kind=kind, identity=dict(artifact_id=attempt + ':compiled-engine'), transfer='attach')
    if kind == 'native_build':
        subject['build_attempt_id'] = attempt
    draft = LabManager(store).draft_task('compiled', {'C1': 'archive'}, {'archive': subject},
                                        lab_task_id=task['lab_task_id'], purpose=task['purpose'])['lab_task']
    draft['arms']['C1'].update(args=task['arm']['args'], env=task['arm']['env'])
    composed = dispatch(store, 'compiled', 'compose', dict(lab_task=draft, node_id='delivery'))
    package = json.loads(store.artifact_bytes('compiled', composed['artifact_id']))
    assert package['schema'] == 'factory.lab-package/2'
    assert package['lab_task']['tests'] == task['tests']
    assert package['lab_task']['arm'] == dict(task['arm'], role='candidate')
    assert package['compiled_engine']['archive']['sha256'] == store.read_artifact(
        'compiled', attempt + ':compiled-engine')['sha256']

    legacy = dict(schema='factory.lab-package/1', package_id='legacy-compiled',
                  subjects={'archive': subject}, lab_task=draft)
    store.put_artifact('compiled', 'lab-package:legacy-compiled', canonical(legacy).encode(), 'application/json', None)
    with pytest.raises(ValueError, match='compose this legacy package again'):
        dispatch(store, 'compiled', 'send', dict(package_id='legacy-compiled', idem_key='retry'))


@pytest.mark.parametrize(('direct', 'blocked'), [(True, False), (False, False), (True, True)])
def test_scheduler_delivers_compiled_predecessor_as_v2(store, compiled, tmp_path, monkeypatch, direct, blocked):
    from jiuwenswarm.factory import final_binding, scheduler, scheduler_direct, taskgraph
    from jiuwenswarm.factory.lab_manager import custody_receipt
    from jiuwenswarm.factory.store import encoded

    lab_task, _, _ = compiled
    node = dict(node_id='delivery', kind='deliver', state='ready', depends_on=['build'], arm='C1',
                final_contract='final', check={'outputs': [{'name': 'request', 'kind': 'lab_request'}]})
    build = dict(node_id='build', kind='build', state='done', depends_on=[], final_contract='build-final')
    graph = dict(nodes=[build, node], history=[], rev=4)
    monkeypatch.setattr(taskgraph, 'plan_get', lambda *_: graph)
    monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda *_: {'head_tree': 'c' * 40})
    binding = dict(node_id=node['node_id'], digest='bound', final_digest='final')
    monkeypatch.setattr(scheduler, 'bind_dispatch', lambda *_: binding)
    monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: binding)
    monkeypatch.setattr(final_binding, 'require_binding_current', lambda *_: None)
    attempt = successful_build(store, tmp_path, 'a' * 40, node_id='build',
                               dispatch_generation=sha(encoded(
                                   scheduler.attempt_generation(store, 'compiled', build, graph)).encode()))
    submissions = []

    def acknowledge(self, package, request_id, delivery_key):
        submissions.append(package)
        return dict(request_id=request_id, custody_receipt=dict(
            schema='factory.lab-custody-receipt/1', package_schema=package['schema'],
            package_id=package['package_id'], payload_sha256=sha(canonical(package).encode()),
            engine_id=package['compiled_engine']['archive']['sha256'], arm_id='C1', role='candidate',
            request_id=request_id, delivery_key=delivery_key, **package['origin']))

    monkeypatch.setattr(RemoteMailbox, 'submit_compiled_package', acknowledge)
    def blobs_missing(*_):
        if blocked:
            raise RemoteError('Unknown v2 target', status=404)
        return []

    monkeypatch.setattr(RemoteMailbox, 'blobs_missing', blobs_missing)
    monkeypatch.setattr(RemoteMailbox, 'open_request', lambda *_: pytest.fail('v1 mailbox used for compiled engine'))
    if direct:
        sent = scheduler_direct.execute_direct_node(store, 'compiled', node)
        if blocked:
            assert sent is None
        else:
            assert sent['mode'] == 'direct_compiled_deliver'
    else:
        monkeypatch.setenv('FACTORY_NODE_ID', node['node_id'])
        scoped = store.scoped('compiled')
        package = dispatch(scoped, 'compiled', 'compose', dict(lab_task=lab_task, node_id=node['node_id']))
        sent = dispatch(scoped, 'compiled', 'send', dict(package_id=package['package_id'], idem_key='actor'))
    assert len(submissions) == 1
    assert submissions[0]['schema'] == 'factory.lab-package/2'
    assert submissions[0]['lab_task']['arm'] == dict(lab_task['arm'], role='candidate')
    assert submissions[0]['compiled_engine']['archive']['sha256'] == store.read_artifact(
        'compiled', attempt + ':compiled-engine')['sha256']
    observed = custody_receipt(store, store.get_task('compiled'), node)
    if blocked:
        assert observed is None
    else:
        assert observed == sent['evidence_id']
        assert LabManager(store).status('compiled', sent['request_id'])['evidence_id'] == observed
        assert scheduler_direct.execute_direct_node(store, 'compiled', node) is None
        assert len(submissions) == 1
