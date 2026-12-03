import hashlib
import io
import json
import subprocess

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import telemetry
from jiuwenswarm.factory.builder import Builder
from jiuwenswarm.factory.execution_binding import digest, inventory
from jiuwenswarm.factory.final_binding import BINDING_KIND
from jiuwenswarm.factory.node_check import NodeChecks, _role_prompt
from jiuwenswarm.factory.store import ArtifactConflict, NotFound, ScopeDenied
from jiuwenswarm.factory.taskgraph import plan_patch

@pytest.mark.parametrize('original_pin', ['matching', 'edited', 'mismatched', 'missing'])
def test_original_build_result_and_image_check_attach_authenticated_evidence(store, tmp_path, monkeypatch, original_pin):
    task_id, node_id = 't', 'build'
    source = store.home / 'agent-workspace' / 'source'
    source.mkdir(parents=True)
    (source / 'CMakeLists.txt').write_text('project(fixture)\n')
    (source / 'ggml').mkdir()
    (source / 'ggml/CMakeLists.txt').write_text('project(embedded_dependency_fixture)\n')
    store.advance_decision(task_id, 0, {'hypothesis': 'check a fixture build'})
    plan_patch(store, task_id, {'add': [dict(node_id=node_id, kind='build', title='Build test image')]}, 0, 1)

    def git(*args):
        return subprocess.check_output(['git', '-C', source, *args], text=True).strip()

    git('init', '-q')
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'Fixture')
    base = git('rev-parse', 'HEAD')
    if original_pin == 'edited':
        (source / 'CMakeLists.txt').write_text('project(candidate)\n')
        git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qam', 'Candidate')
    revision = dict(path=str(source), commit=git('rev-parse', 'HEAD'))
    raw = dict(target='spark-gb10', build_target='llama-server', tag='factory/llamacpp:fixture',
               source=revision, dependency=revision)
    pinned = dict(revision, tree=git('rev-parse', 'HEAD^{tree}'))
    normalized = dict(raw, node_id=node_id, source=pinned, dependency=pinned, deadline_s=1200,
                      env={'PATH': '/private-builder-path'})
    attempt = store.create_attempt(task_id, dict(kind='build', request=normalized, idem_key='fresh', fingerprint='fresh'))
    aid = attempt['attempt_id']
    image = 'sha256:' + 'a' * 64
    out = store.home / 'builds' / aid / 'engine'
    out.mkdir(parents=True)
    archive = out / 'frozen-source.tar'
    with archive.open('wb') as stream:
        subprocess.run(['git', '-C', source, 'archive', '--format=tar', revision['commit']], stdout=stream, check=True)
    record = dict(status='success', target=raw['target'], build_target=raw['build_target'], source=pinned,
                  image=dict(Id=image), executable_sha256='b' * 64, **{'frozen-source_sha256': digest(inventory(source))})
    retained_record = out / 'build-record.json'
    retained_record.write_text(json.dumps(record))
    refs = []

    def retain(name, data, media='application/json'):
        artifact = store.put_artifact(task_id, f'{aid}:{name}', data, media, aid)
        refs.append(artifact['artifact_id'])
        return {k: artifact[k] for k in ('artifact_id', 'sha256')}

    request_ref = retain('request', json.dumps(dict(fingerprint='fresh', request=normalized)).encode())
    record_ref = retain('build-record', retained_record)
    delta = {}
    if original_pin == 'edited':
        patch = subprocess.check_output(['git', '-C', source, 'diff', '--binary', '--full-index', base, revision['commit']])
        delta['source_delta'] = dict(retain('source.diff', patch, 'text/x-diff'),
                                     base_commit=base, commit=revision['commit'])
    receipt_ref = retain('receipt', json.dumps(dict(request_fingerprint='fresh', request=request_ref, build_record=record_ref,
                                                    image_id=image, target=raw['target'], **delta)).encode())
    for prefix in ('', 'dependency-'):
        retain(f'engine-{prefix}head.log', revision['commit'].encode() + b'\n', 'text/plain')
        retain(f'engine-{prefix}clean.log', b'', 'text/plain')
    store.transition_attempt(task_id, aid, 'running')
    store.transition_attempt(task_id, aid, 'succeeded', result_refs=refs)

    host = Host(store.home / 'ccstore')
    package = tmp_path / 'builder-capsule'
    package.mkdir()
    (package / 'cc.yaml').write_text("""cc: '2'
id: factory.builder
version: 1.3.2
bindings:
  default:
    kind: native
    command: ['{python}', '{bundle}/submit.py']
capabilities:
  submit:
    does: Emit the fixture Builder attempt ID.
    takes: {request: json, idem_key: text, node_id: text}
    gives: {attempt_id: text, state: text}
    needs: [python]
    changes: []
""")
    response = json.dumps(dict(outcome='ok', outputs=dict(attempt_id=aid, state='queued')))
    (package / 'submit.py').write_text(f'print({response!r})\n')
    release = host.prepare(package)
    later_version = '1.3.3'
    declaration = package / 'cc.yaml'
    declaration.write_text(declaration.read_text().replace('1.3.2', later_version))
    reviewing_release = host.prepare(package)
    original_releases = {} if original_pin == 'missing' else {'factory.builder': (
        dict(version='1.3.2', release=release) if original_pin in ('matching', 'edited')
        else dict(version=later_version, release=reviewing_release))}
    store.append_observation(task_id, dict(kind=BINDING_KIND, host_run={'by': 'host'}, values=dict(
        node_id=node_id, node_contract=None, digest='test-binding', generation='first', dependencies=[],
        releases=original_releases)))
    submitted = dict(request=raw, idem_key='fresh', node_id=node_id)
    native = host.call(release, 'submit', submitted)
    assert native['state'] == 'succeeded'
    store.append_observation(task_id, dict(kind=BINDING_KIND, host_run={'by': 'host'}, values=dict(
        node_id=node_id, node_contract=None, digest='later-binding', generation='second',
        dependencies=[dict(node_id='prepare')],
        releases={'factory.builder': dict(version=later_version, release=reviewing_release)})))
    telemetry.emit(store.home, 'cc.call', task_id, capability='builder.submit', outcome='ok',
                   attempt_id=aid, call_id=native['call'], inputs=submitted, release_sha256='backend-file-digest')
    store.advance_decision(task_id, 1, {'hypothesis': 'use a new input for the next build'})
    plan_patch(store, task_id, {'add': [dict(node_id='prepare', kind='build', title='Prepare new input'),
                                       dict(node_id='reuse', kind='build', title='Reuse image', depends_on=[node_id])],
                               'update': [dict(node_id=node_id, depends_on=['prepare'])]}, 1, 2)

    builder = Builder(store)
    monkeypatch.setattr(builder.jobs, 'status', lambda *_: pytest.fail('Sealed build queried its old queue'))
    assert builder.status(aid)['state'] == 'succeeded'
    if original_pin in ('missing', 'mismatched'):
        with pytest.raises(ValueError, match='Builder pin at the original dispatch'):
            builder.result(aid)
        image_check = NodeChecks(store).host_check(store.get_task(task_id), dict(node_id='reuse'),
            dict(name='image', kind='image'), dict(build_attempt_id=aid, image_id=image))
        assert not image_check['passed']
        assert 'Builder pin at the original dispatch' in image_check['reason']
        return
    result = builder.result(aid)
    archive_id, provenance_id = result['result_refs'][-2:]
    archive_record = store.read_artifact(task_id, archive_id)
    assert archive_record['sha256'] == hashlib.sha256(archive.read_bytes()).hexdigest()
    payload = store.artifact_bytes(task_id, provenance_id)
    document = json.loads(payload)
    assert document['compilation']['settings']['verify_image'] is False
    assert document['compilation']['settings']['deadline_s'] == 1200
    assert document['compilation']['inputs']['dependency']['clean'] is True
    assert document['compilation']['graph_predecessors'] == document['compilation']['upstream_changes'] == []
    assert document['compilation']['source_bundle']['embedded_ggml'] == dict(
        archive_prefix='ggml/', files=1, inventory_sha256=digest({
            'ggml/CMakeLists.txt': hashlib.sha256((source / 'ggml/CMakeLists.txt').read_bytes()).hexdigest()}))
    submission = document['builder_submissions']['compilation']
    assert submission['release'] == release != reviewing_release
    assert submission['call_id'] == native['call']
    assert submission['dispatch_binding']['digest'] == 'test-binding'
    assert submission['dispatch_binding']['builder_pin'] == dict(version='1.3.2', release=release)
    assert b'/private-builder-path' not in payload
    image_check = NodeChecks(store).host_check(store.get_task(task_id), dict(node_id=node_id),
        dict(name='image', kind='image'), dict(build_attempt_id=aid, image_id=image))
    assert image_check['passed'], image_check.get('reason')
    if delta:
        assert document['compilation']['source_delta'] == delta['source_delta']
        assert delta['source_delta']['artifact_id'] in store.read(task_id, image_check['obs_id'])['source_artifacts']
    assert {archive_id, provenance_id} <= set(store.read(task_id, image_check['obs_id'])['source_artifacts'])
    reused = NodeChecks(store).host_check(store.get_task(task_id), dict(node_id='reuse'),
        dict(name='image', kind='image'), dict(build_attempt_id=aid, image_id=image))
    assert reused['passed'], reused.get('reason')
    assert reused['found']['reused_build_of'] == node_id
    assert reused['found']['build_evidence']['provenance_manifest']['content']['builder_submissions']['compilation'] == submission
    with monkeypatch.context() as patch:
        task = dict(store.get_task(task_id), source={'subpath': 'source'})
        patch.setattr(store, 'get_task', lambda key: task)
        patch.setenv('FACTORY_NODE_ID', 'different-node')
        with pytest.raises(ValueError, match='owned by the active node'):
            builder.inspect_checkout(aid)
        patch.setenv('FACTORY_NODE_ID', node_id)
        measured = builder.inspect_checkout(aid)
        assert measured['measurement']['matches_build']
        assert json.loads(store.artifact_bytes(task_id, measured['artifact_id'])) == measured['measurement']
        (source / 'ggml/CMakeLists.txt').write_text('changed after build')
        changed = builder.inspect_checkout(aid)['measurement']
        assert not changed['matches_build'] and not changed['clean']
        assert changed['embedded_ggml_inventory_sha256'] != measured['measurement']['embedded_ggml_inventory_sha256']
    scoped = store.scoped(task_id)
    spoof = json.dumps(dict(changed, matches_build=True)).encode()
    with pytest.raises(ScopeDenied, match='reserved for the host'):
        scoped.put_artifact(task_id, f'{aid}:checkout:{hashlib.sha256(spoof).hexdigest()}',
                            spoof, 'application/json', aid)
    generic = scoped.put_artifact(task_id, 'actor-checkout', spoof, 'application/json', aid)
    cited = NodeChecks(store).host_check(store.get_task(task_id), dict(node_id=node_id),
        dict(name='image', kind='image'), dict(build_attempt_id=aid, image_id=image,
        artifact_ids=[generic['artifact_id'], measured['artifact_id']]))
    assert cited['passed'], cited.get('reason')
    assert cited['found']['checkout_measurements'] == [dict(
        artifact_id=measured['artifact_id'], measurement=measured['measurement'],
        sha256=store.read_artifact(task_id, measured['artifact_id'])['sha256'])]
    assert measured['artifact_id'] in store.read(task_id, cited['obs_id'])['source_artifacts']
    archive.write_bytes(b'changed after the frozen bundle was registered')
    assert builder.result(aid) == result
    archive.unlink()
    retained_record.unlink()
    out.rmdir()
    out.parent.rmdir()
    out.parent.parent.rmdir()
    assert builder.result(aid) == result
    assert store.read(task_id, aid)['result_refs'] == refs
    assert store.read_artifact(task_id, receipt_ref['artifact_id'])['sha256'] == receipt_ref['sha256']


def test_pinned_stream_mismatch_does_not_publish_an_artifact(store):
    expected = (hashlib.sha256(b'verified').hexdigest(), 8)
    with pytest.raises(ArtifactConflict, match='pinned digest'):
        store.put_artifact('t', 'bundle', io.BytesIO(b'modified'), 'application/x-tar', None, expected=expected)
    with pytest.raises(NotFound):
        store.read_artifact('t', 'bundle')


@pytest.mark.parametrize(('role', 'field'), [('checker', 'outputs'), ('node_verifier', 'artifacts')])
def test_image_review_distinguishes_submission_release_from_checker_and_backend_digests(role, field):
    prompt = _role_prompt(role, {field: {'image': {'kind': 'image'}}})
    assert 'sealed CCv2 capsule' in prompt
    assert 'dispatch_binding.builder_pin.release' in prompt
    assert 'reviewing_release' in prompt
    assert 'traces.calls.release_sha256' in prompt
    assert 'verify_image=false' in prompt
    assert 'checkout_measurements in the host image check' in prompt
