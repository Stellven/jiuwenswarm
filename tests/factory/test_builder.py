import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.builder import Builder
from jiuwenswarm.factory.build_job import PreparationError, prepare
from jiuwenswarm.factory.jobs import KeyConflict
from jiuwenswarm.factory.store import NotFound, ScopeDenied
from conftest import until


@pytest.fixture
def request_build(tmp_path, monkeypatch):
    source = tmp_path / 'source'
    source.mkdir()
    def git(*args):
        return subprocess.run(['git', '-C', str(source), *args], capture_output=True,
                              text=True, check=True).stdout.strip()
    git('init')
    (source / 'input').write_text('source')
    git('add', 'input')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    tools = tmp_path / 'tools'
    tools.mkdir()
    for name in ('nvcc', 'gcc', 'cmake', 'ninja', 'ccache', 'dpkg-query'):
        tool = tools / name
        tool.write_text('#!/bin/sh\necho fake-' + name + '\n')
        tool.chmod(0o755)
    # The fake sg consumes the same prefix that production must pass to jobq.
    sg = tools / 'sg'
    sg.write_text('#!/bin/sh\nexec /bin/sh -c "$3"\n')
    sg.chmod(0o755)
    docker = tools / 'docker'
    docker.write_text('#!/bin/sh\necho "$*" >> "$FAKE_DOCKER_LOG"\nif [ "$1" = image ] && [ "$FAKE_CACHE_MISS" = 1 ]; then exit 1; fi\necho fake-docker\n')
    docker.chmod(0o755)
    monkeypatch.setenv('PATH', str(tools) + ':' + os.environ['PATH'])
    monkeypatch.setenv('FAKE_DOCKER_LOG', str(tmp_path / 'docker.log'))
    engine = tmp_path / 'fake_engine.py'
    engine.write_text('''import argparse,json,os,pathlib,sys,time
p=argparse.ArgumentParser()
for a in ('target','source','commit','tag','out','patch'): p.add_argument('--'+a)
a=p.parse_args()
out=pathlib.Path(a.out)
assert not out.exists()
out.mkdir()
print('fake build stdout')
print('fake build stderr',file=sys.stderr)
r=dict(schema_version=2,status='failed' if os.environ.get('FAKE_BUILD_FAIL') else 'success',failure_stage='compile' if os.environ.get('FAKE_BUILD_FAIL') else None,image={'Id':'sha256:fake'},source={'commit':a.commit,'tree':'tree'},patch_sha256=None,toolchain={'nvcc':'fake'},base_images={},build_wall_seconds=.01)
(out/'build-record.json').write_text(json.dumps(r))
sys.exit(1 if os.environ.get('FAKE_BUILD_FAIL') else 0)
''')
    monkeypatch.setenv('FACTORY_BUILD_ENGINE', str(engine))
    recipe = tmp_path / 'Dockerfile'
    recipe.write_text('ARG BASE_RUNTIME=nvcr.io/nvidia/l4t-cuda:12.6.11-runtime@sha256:' + 'a' * 64 + '\n')
    monkeypatch.setenv('FACTORY_BUILD_RECIPE', str(recipe))
    monkeypatch.setattr('jiuwenswarm.factory.builder.RECIPE', recipe)
    monkeypatch.setattr('jiuwenswarm.factory.build_job.RECIPE', recipe)
    return dict(target='jetson-orin', source=dict(path=str(source), commit=git('rev-parse', 'HEAD')),
                tag='factory/llamacpp:test')


def test_builder_ingests_and_reuses_success(store, request_build, worker):
    builder = Builder(store)
    first = builder.submit('t', request_build, 'first')
    worker()
    assert until(builder.jobs, first['attempt_id'])['state'] == 'succeeded'
    result = builder.result(first['attempt_id'])
    assert len(result['result_refs']) == 9
    obs = store.read('t', first['attempt_id'] + ':build-result')
    assert obs['kind'] == 'build_result'
    assert obs['values']['image_id'] == 'sha256:fake'
    receipt = json.loads(store.artifact_bytes('t', first['attempt_id'] + ':receipt'))
    assert receipt['request_fingerprint'] == first['fingerprint']
    assert receipt['image_id'] == obs['values']['image_id']
    assert receipt['prep']['sha256'] == store.read_artifact('t', first['attempt_id'] + ':prep')['sha256']
    assert builder.submit('t', request_build, 'reuse')['attempt_id'] == first['attempt_id']
    assert len(list(builder.jobs.jobq_dir.glob('job-*.json'))) == 1


@pytest.mark.parametrize('candidate', ['stock', 'edited', 'wrong_record'])
def test_engine_delivery_keeps_delta_for_compiled_revision(store, request_build, worker, candidate):
    root = store.home / 'agent-workspace' / 'engine'
    root.parent.mkdir(parents=True, exist_ok=True)
    Path(request_build['source']['path']).rename(root)
    base = request_build['source']['commit']
    store.create_task(dict(task_id='engine', objective='Deliver engine', source=dict(
        subpath='engine', pre_integration_commit=base)))
    commit = base
    if candidate != 'stock':
        (root / 'input').write_text('new source')
        subprocess.run(['git', '-C', root, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                        'commit', '-qam', 'edit engine'], check=True)
        commit = subprocess.check_output(['git', '-C', root, 'rev-parse', 'HEAD'], text=True).strip()
    if candidate == 'wrong_record':
        engine = Path(os.environ['FACTORY_BUILD_ENGINE'])
        engine.write_text(engine.read_text().replace("'commit':a.commit", f"'commit':{base!r}"))
    builder = Builder(store)
    request_build['source'] = dict(path=str(root), commit=commit)
    aid = builder.submit('engine', request_build, 'candidate')['attempt_id']
    worker()
    result = until(builder.jobs, aid)
    receipt = json.loads(store.artifact_bytes('engine', aid + ':receipt'))
    if candidate == 'wrong_record':
        assert result['state'] == 'failed'
        assert store.read('engine', aid + ':build-result')['error']['code'] == 'BUILD_SOURCE_REVISION_MISMATCH'
        return
    assert result['state'] == 'succeeded'
    assert receipt['image_id'] == 'sha256:fake'
    if candidate == 'stock':
        assert 'source_delta' not in receipt and aid + ':source.diff' not in result['result_refs']
    else:
        delta = receipt['source_delta']
        assert (delta['base_commit'], delta['commit']) == (base, commit)
        assert delta['artifact_id'] in result['result_refs']
        expected = subprocess.check_output(['git', '-C', root, 'diff', '--binary', '--full-index', base, commit])
        assert store.artifact_bytes('engine', delta['artifact_id']) == expected
        assert delta['sha256'] == hashlib.sha256(expected).hexdigest()


@pytest.mark.parametrize('change', ['tag', 'target', 'patch', 'env', 'commit'])
def test_changed_inputs_no_reuse(store, request_build, worker, tmp_path, change):
    builder = Builder(store)
    first = builder.submit('t', request_build, 'first')
    worker()
    assert until(builder.jobs, first['attempt_id'])['state'] == 'succeeded'
    request = json.loads(json.dumps(request_build))
    if change == 'tag':
        request['tag'] = 'factory/llamacpp:changed'
    elif change == 'patch':
        patch = tmp_path / 'patch'
        patch.write_text('patch')
        request['patch'] = str(patch)
    elif change == 'env':
        request['env'] = {'BUILD_JOBS': '2'}
    elif change == 'target':
        request['target'] = 'x86-5070ti'
        with pytest.raises(ValueError):
            builder.submit('t', request, 'changed')
        return
    else:
        source = Path(request['source']['path'])
        (source / 'input').write_text('changed')
        subprocess.run(['git', '-C', str(source), 'add', '.'], check=True)
        subprocess.run(['git', '-C', str(source), '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'changed'], check=True, capture_output=True)
        request['source']['commit'] = subprocess.check_output(['git', '-C', str(source), 'rev-parse', 'HEAD'], text=True).strip()
    second = builder.submit('t', request, 'changed')
    assert second['attempt_id'] != first['attempt_id']
    assert second['fingerprint'] != first['fingerprint']


def test_failed_attempt_not_reused(store, request_build, worker, monkeypatch):
    monkeypatch.setenv('FAKE_BUILD_FAIL', '1')
    builder = Builder(store)
    first = builder.submit('t', request_build, 'first')
    worker()
    assert until(builder.jobs, first['attempt_id'])['state'] == 'failed'
    assert builder.result(first['attempt_id'])['result_refs'] == []
    assert builder.submit('t', request_build, 'retry')['attempt_id'] != first['attempt_id']


def test_prep_missing_toolchain(store, request_build, tmp_path):
    builder = Builder(store)
    attempt = builder.submit('t', request_build, 'missing')
    request_path = Path(attempt['resources']['argv'][-1])
    # Direct worker process with a deliberately empty PATH: it must not launch
    # the fake build_engine, and it still must ingest structured failure evidence.
    empty = tmp_path / 'empty'
    empty.mkdir()
    env = dict(os.environ, PATH=str(empty), FACTORY_HOME=str(store.home))
    process = subprocess.run([sys.executable, '-m', 'jiuwenswarm.factory.build_job',
        '--task', 't', '--attempt', attempt['attempt_id'], '--request', str(request_path)],
        env=env, capture_output=True, text=True, timeout=15)
    assert process.returncode == 1, process.stderr
    prep = json.loads(store.artifact_bytes('t', attempt['attempt_id'] + ':prep'))
    assert prep['error'] == {'code': 'TOOLCHAIN_MISSING', 'tool': 'nvcc', 'path': str(empty)}
    assert not (store.home / 'builds' / attempt['attempt_id'] / 'engine').exists()
    assert store.read('t', attempt['attempt_id'] + ':build-result')['values']['failure_stage'] == 'prep'


def test_prep_pulls_only_digest(store, request_build, worker, monkeypatch, tmp_path):
    monkeypatch.setenv('FAKE_CACHE_MISS', '1')
    builder = Builder(store)
    first = builder.submit('t', request_build, 'miss')
    worker()
    assert until(builder.jobs, first['attempt_id'])['state'] == 'succeeded'
    prep = json.loads(store.artifact_bytes('t', first['attempt_id'] + ':prep'))
    assert prep['cache_hit'] is False
    commands = (tmp_path / 'docker.log').read_text().splitlines()
    pulls = [line for line in commands if line.startswith('pull ')]
    assert len(pulls) == 1 and '@sha256:' in pulls[0]


def test_builder_validation(store, request_build):
    builder = Builder(store)
    for updated in ({'tag': 'campaign/llamacpp:bad'}, {'target': 'other'}, {'deadline_s': -1}, {'env': {'SECRET': 'no'}}):
        with pytest.raises(ValueError):
            builder.submit('t', request_build | updated, 'bad')
    Path(request_build['source']['path'], 'untracked').write_text('dirty')
    with pytest.raises(ValueError):
        builder.submit('t', request_build, 'dirty')


def test_builder_api_dispatch(store, request_build):
    scoped = store.scoped('t')
    result = dispatch(scoped, 't', 'builder.submit', {'inputs': {'request': request_build, 'idem_key': 'api'}})
    assert set(result) == {'attempt_id', 'state', 'jobq_id'}
    assert result['state'] == 'queued'
    state = dispatch(scoped, 't', 'builder.status', {'inputs': {'attempt_id': result['attempt_id']}})
    assert state['jobq_id'] == result['jobq_id']
    store.create_task(dict(task_id='other', objective='scope'))
    with pytest.raises(ScopeDenied):
        dispatch(store.scoped('other', {'t'}), 'other', 'builder.cancel', {'inputs': {'attempt_id': result['attempt_id']}})
    cancelled = dispatch(scoped, 't', 'builder.cancel', {'inputs': {'attempt_id': result['attempt_id']}})
    assert cancelled['state'] == 'cancelled'
    assert dispatch(scoped, 't', 'builder.result', {'inputs': {'attempt_id': result['attempt_id']}})['result_refs'] == []


def _builder_call(store, task, operation, **inputs):
    return dispatch(store.scoped(task), task, 'builder.' + operation, {'inputs': inputs})


@pytest.fixture
def spark_image_build(store, request_build, monkeypatch):
    from jiuwenswarm.factory import build_job
    from jiuwenswarm.factory.execution_binding import digest, inventory

    revision = request_build['source']
    request = dict(request_build, target='spark-gb10', build_target='llama-server',
                   dependency=revision, verify_image=True)
    submitted = _builder_call(store, 't', 'submit', request=request, idem_key='producer')
    aid = submitted['attempt_id']
    attempt = _builder_call(store, 't', 'status', attempt_id=aid)

    def finish():
        image_id = 'sha256:' + hashlib.sha256(b'fixture image').hexdigest()
        executable = hashlib.sha256(b'fixture executable').hexdigest()
        frozen = subprocess.check_output(['git', '-C', revision['path'], 'archive',
                                          '--format=tar', revision['commit']])
        frozen_digest = digest(inventory(Path(revision['path'])))

        def engine(argv, **kwargs):
            assert Path(argv[1]).name == 'spark_engine.py'
            out = Path(argv[argv.index('--out') + 1])
            out.mkdir()
            proof = dict(status='passed', source_commit=revision['commit'],
                         image_id=image_id, executable_sha256=executable)
            record = dict(status='success', target=request['target'], build_target=request['build_target'],
                          source=attempt['request']['source'], image={'Id': image_id},
                          executable_sha256=executable, image_check=proof,
                          **{'frozen-source_sha256': frozen_digest})
            (out / 'build-record.json').write_text(json.dumps(record))
            (out / 'frozen-source.tar').write_bytes(frozen)
            for prefix in ('', 'dependency-'):
                (out / f'{prefix}head.log').write_text(revision['commit'] + '\n')
                (out / f'{prefix}clean.log').touch()
            return subprocess.CompletedProcess(argv, 0)

        store.transition_attempt('t', aid, 'running')
        with monkeypatch.context() as patch:
            patch.setattr(build_job.subprocess, 'run', engine)
            assert build_job.run(store, 't', aid, attempt['request']) == 0
        store.transition_attempt('t', aid, 'succeeded')

    return request, attempt, finish


@pytest.mark.parametrize('in_flight', [False, True])
def test_shared_spark_image_hit_keeps_readable_provenance(store, spark_image_build, in_flight):
    from jiuwenswarm.factory import scheduler, taskgraph
    from jiuwenswarm.factory.node_finalize import draft_final

    request, producer, finish = spark_image_build
    if not in_flight:
        finish()
    store.create_task(dict(task_id='consumer', objective='reuse fixture image'))
    store.advance_decision('consumer', 0, {'hypothesis': 'reuse the same pinned image'})
    graph = taskgraph.plan_patch(store, 'consumer', {
        'add': [dict(node_id='build', kind='build', title='Build image',
                     capability='factory.builder.submit')],
    }, 0, 1)
    node = next(node for node in graph['nodes'] if node['node_id'] == 'build')
    final = draft_final(scheduler.preliminary_for(store.get_task('consumer'), node, None))
    final['ccs'] = [dict(cc='factory.builder', outputs=['result'], checker=dict(tools=[]))]
    admitted_final = scheduler.finalize(store, 'consumer', 'build', final, 'Check the reused image provenance')
    assert admitted_final['admitted'], admitted_final
    hit = _builder_call(store, 'consumer', 'submit', request=dict(request, deadline_s=45),
                        idem_key='consumer', node_id='build')
    aid = hit['attempt_id']
    assert aid != producer['attempt_id']
    assert hit['jobq_id'] is None
    assert hit['state'] == ('queued' if in_flight else 'succeeded')
    if in_flight:
        finish()

    # Use a read grant to verify the handle is still unusable as a Builder handle.
    scoped = store.scoped('consumer', {'t'})
    for operation in ('status', 'result', 'cancel'):
        with pytest.raises(ScopeDenied):
            dispatch(scoped, 'consumer', 'builder.' + operation,
                     {'inputs': {'attempt_id': producer['attempt_id']}})
    result = _builder_call(store, 'consumer', 'result', attempt_id=aid)
    assert result['state'] == 'succeeded'

    def read(artifact_id):
        artifact = dispatch(store.scoped('consumer'), 'consumer', 'evidence.read',
                            {'inputs': {'id': artifact_id}})
        assert artifact['producer_attempt'] == aid
        return json.loads(artifact['text_preview'])

    receipt = read(aid + ':receipt')
    for field in ('request', 'build_record', 'image_check'):
        assert receipt[field]['artifact_id'] in result['result_refs']
    admitted = read(receipt['request']['artifact_id'])
    record = read(receipt['build_record']['artifact_id'])
    check = read(receipt['image_check']['artifact_id'])
    assert receipt['request_fingerprint'] == admitted['fingerprint']
    assert receipt['reused'] and receipt['source_request_fingerprint'] == producer['fingerprint']
    manifest = read(next(ref for ref in result['result_refs'] if ':build-provenance:' in ref))
    assert manifest['compilation']['source_request_fingerprint'] == producer['fingerprint']
    assert manifest['compilation']['build_record'] == receipt['build_record']
    assert manifest['compilation']['source_bundle']['artifact_id'] in result['result_refs']
    assert manifest['compilation']['inputs']['source']['clean']
    pins = admitted['request']
    assert pins['node_id'] == 'build' and pins['deadline_s'] == 45
    for key in ('engine_sha256', 'recipe_sha256'):
        assert pins[key] == producer['request'][key]
    assert pins['source'] == record['source'] == producer['request']['source']
    assert receipt['image_id'] == record['image']['Id'] == check['image_id']
    assert receipt['executable_sha256'] == record['executable_sha256'] == check['executable_sha256']
    with pytest.raises(NotFound):
        read(producer['attempt_id'] + ':request')


@pytest.fixture
def legacy_spark_alias(store, spark_image_build):
    request, producer, finish = spark_image_build
    finish()
    store.create_task(dict(task_id='legacy', objective='read pre-fix reused build'))
    producer_id = producer['attempt_id']
    seal = store.artifact_bytes('t', producer_id + ':receipt')
    alias = store.create_attempt('legacy', dict(
        kind='build', idem_key='legacy', fingerprint='legacy-fingerprint',
        request=dict(producer['request'], node_id='build'),
        resources=dict(reused=True, shared_source_attempt_id=producer_id, shared_source_task_id='t'),
    ))
    aid = alias['attempt_id']
    store.put_artifact('legacy', aid + ':receipt', seal, 'application/json', aid)
    store.transition_attempt('legacy', aid, 'running')
    store.transition_attempt('legacy', aid, 'succeeded', result_refs=[aid + ':receipt'])
    return request, producer_id, aid, seal


def test_legacy_spark_alias_is_bypassed_as_a_new_producer(store, legacy_spark_alias):
    request, producer_id, aid, _ = legacy_spark_alias
    store.create_task(dict(task_id='next', objective='reuse with local evidence'))
    hit = _builder_call(store, 'next', 'submit', request=request, idem_key='next')
    assert hit['state'] == 'succeeded' and hit['jobq_id'] is None
    assert hit['attempt_id'] not in (producer_id, aid)
    status = _builder_call(store, 'next', 'status', attempt_id=hit['attempt_id'])
    assert status['resources']['shared_source_attempt_id'] == producer_id
    receipt = json.loads(store.artifact_bytes('next', hit['attempt_id'] + ':receipt'))
    assert receipt['build_record']['artifact_id'] in status['result_refs']


def test_legacy_spark_alias_public_result_keeps_immutable_receipt(store, legacy_spark_alias):
    from jiuwenswarm.factory.node_check import NodeChecks

    _, _, aid, original = legacy_spark_alias
    old_ref = aid + ':receipt'
    old_attempt = _builder_call(store, 'legacy', 'status', attempt_id=aid)
    assert old_attempt['state'] == 'succeeded' and old_attempt['result_refs'] == [old_ref]

    result = _builder_call(store, 'legacy', 'result', attempt_id=aid)
    assert result['attempt_id'] == aid and result['state'] == 'succeeded'
    assert old_ref in result['result_refs']
    assert _builder_call(store, 'legacy', 'result', attempt_id=aid) == result
    assert _builder_call(store, 'legacy', 'status', attempt_id=aid) == old_attempt
    assert store.artifact_bytes('legacy', old_ref) == original

    def read(artifact_id):
        assert artifact_id in result['result_refs']
        record = dispatch(store.scoped('legacy'), 'legacy', 'evidence.read', {'inputs': {'id': artifact_id}})
        assert record['producer_attempt'] == aid
        return json.loads(record['text_preview'])

    manifest = read(next(ref for ref in result['result_refs'] if ':build-provenance:' in ref))
    compilation = manifest['compilation']
    receipt_ref = compilation['receipt']['artifact_id']
    assert receipt_ref != old_ref
    receipt = read(receipt_ref)
    record = read(receipt['build_record']['artifact_id'])
    request = read(receipt['request']['artifact_id'])
    check = read(receipt['image_check']['artifact_id'])
    assert compilation['source_request_fingerprint'] == json.loads(original)['request_fingerprint']
    assert receipt['request_fingerprint'] == request['fingerprint'] == old_attempt['fingerprint']
    assert receipt['image_id'] == record['image']['Id'] == check['image_id']
    assert receipt['executable_sha256'] == record['executable_sha256'] == check['executable_sha256']
    assert compilation['source_bundle']['artifact_id'] in result['result_refs']
    assert compilation['inputs']['source']['clean'] and compilation['inputs']['dependency']['clean']
    checked = NodeChecks(store).host_check(
        store.get_task('legacy'), dict(node_id='build'), dict(name='image', kind='image'),
        dict(build_attempt_id=aid, image_id=receipt['image_id']),
    )
    assert checked['passed'], checked
    assert receipt_ref in checked['found']['artifacts']


def test_legacy_spark_alias_reports_unavailable_producer(store, legacy_spark_alias, monkeypatch):
    from jiuwenswarm.factory.store import Store

    _, producer_id, aid, original = legacy_spark_alias
    read_artifact = Store.read_artifact

    def missing(self, task_id, artifact_id):
        if (task_id, artifact_id) == ('t', producer_id + ':build-record'):
            raise NotFound('Producer build record is unavailable')
        return read_artifact(self, task_id, artifact_id)

    monkeypatch.setattr(Store, 'read_artifact', missing)
    result = _builder_call(store, 'legacy', 'result', attempt_id=aid)
    assert result['attempt_id'] == aid and result['state'] == 'succeeded'
    assert store.artifact_bytes('legacy', aid + ':receipt') == original
    status_id = next(ref for ref in result['result_refs'] if ':reuse-provenance-unavailable' in ref)
    artifact = dispatch(store.scoped('legacy'), 'legacy', 'evidence.read', {'inputs': {'id': status_id}})
    report = json.loads(artifact['text_preview'])
    assert report['code'] == 'LEGACY_BUILD_PROVENANCE_UNAVAILABLE'
    assert report['legacy_receipt']['artifact_id'] == aid + ':receipt'
    assert report['legacy_receipt']['sha256'] == hashlib.sha256(original).hexdigest()


def test_builder_secondary_cache_misses_same_tree_changed_revision(store, spark_image_build):
    from jiuwenswarm.factory import build_cache
    from jiuwenswarm.factory.builder import _build_cache_key

    request, producer, finish = spark_image_build
    finish()
    key = _build_cache_key(producer['request'])
    build_cache.record(store, key, {'attempt_id': producer['attempt_id']})
    git = ['git', '-C', request['source']['path']]
    subprocess.run([*git, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
                    'commit', '--allow-empty', '-qm', 'changed revision'], check=True)
    commit = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True).strip()
    assert subprocess.check_output([*git, 'rev-parse', 'HEAD^{tree}'], text=True).strip() == producer['request']['source']['tree']
    store.create_task(dict(task_id='consumer', objective='build a new pinned revision'))
    revision = dict(request['source'], commit=commit)
    changed = dict(request, source=revision, dependency=revision)
    hit = _builder_call(store, 'consumer', 'submit', request=changed, idem_key='changed')
    assert hit['state'] == 'queued'
    assert hit['jobq_id'] is not None


def test_builder_secondary_cache_requires_a_spark_producer_receipt(store, spark_image_build):
    from jiuwenswarm.factory import build_cache
    from jiuwenswarm.factory.builder import _build_cache_key

    request, producer, _ = spark_image_build
    store.transition_attempt('t', producer['attempt_id'], 'cancelled')
    build_cache.record(store, _build_cache_key(producer['request']), {'image_id': 'sha256:orphaned'})
    store.create_task(dict(task_id='consumer', objective='build an image with traceable inputs'))
    result = _builder_call(store, 'consumer', 'submit', request=request, idem_key='fresh')
    assert result['state'] == 'queued'
    assert result['jobq_id'] is not None


def test_shared_builder_followers_observe_producer_cancellation(store, request_build, worker):
    engine = Path(os.environ['FACTORY_BUILD_ENGINE'])
    engine.write_text('import time\ntime.sleep(30)\n')
    first = _builder_call(store, 't', 'submit', request=request_build, idem_key='producer')
    aid = first['attempt_id']
    worker()
    until(Builder(store), aid, lambda attempt: attempt['state'] == 'running')
    followers = {}
    for task in ('second', 'third'):
        store.create_task(dict(task_id=task, objective='share an in-flight build'))
        linked = _builder_call(store, task, 'submit', request=request_build, idem_key='consumer')
        assert linked['state'] == 'running' and linked['jobq_id'] is None
        followers[task] = linked['attempt_id']

    with pytest.raises(ScopeDenied, match='owning task'):
        _builder_call(store, 'second', 'cancel', attempt_id=followers['second'])
    assert _builder_call(store, 't', 'status', attempt_id=aid)['state'] == 'running'
    assert _builder_call(store, 'third', 'status', attempt_id=followers['third'])['state'] == 'running'
    assert _builder_call(store, 't', 'cancel', attempt_id=aid)['state'] == 'cancelled'
    for task, follower in followers.items():
        result = _builder_call(store, task, 'result', attempt_id=follower)
        assert result['state'] == 'cancelled' and result['result_refs'] == []
        assert _builder_call(store, task, 'status', attempt_id=follower)['state'] == 'cancelled'


def test_reuse_key_is_durable(store, request_build, worker):
    builder = Builder(store)
    first = builder.submit('t', request_build, 'first')
    worker()
    until(builder.jobs, first['attempt_id'])
    assert builder.submit('t', request_build, 'reused')['attempt_id'] == first['attempt_id']
    with pytest.raises(KeyConflict):
        Builder(store).submit('t', request_build | {'tag': 'factory/llamacpp:changed'}, 'reused')


def test_completed_job_reused_without_prior_status(store, request_build, worker):
    builder = Builder(store)
    first = builder.submit('t', request_build, 'first')
    worker()
    result = subprocess.run([sys.executable, str(builder.jobs.jobq_bin), 'wait', first['jobq_id'], '--timeout', '10'],
                            capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
    assert Builder(store).submit('t', request_build, 'reused')['attempt_id'] == first['attempt_id']


def test_spark_build_identity_binds_dependency_and_target(store, request_build):
    """Normalization records both clean source trees and the selected worker recipe."""
    builder = Builder(store)
    request = dict(request_build, target='spark-gb10', tag='factory/strata:test',
                   dependency=dict(request_build['source']))
    spark = builder._request(request)
    jetson = builder._request(request_build)
    assert spark['target'] == 'spark-gb10'
    assert spark['dependency']['commit'] == spark['source']['commit']
    assert spark['dependency']['tree'] == spark['source']['tree']
    assert spark['engine_sha256'] != jetson['engine_sha256']
    assert spark['recipe_sha256'] != jetson['recipe_sha256']
    from jiuwenswarm.factory.jobs import fingerprint
    def identity(value):return fingerprint('build',value,['worker'],'build',value['deadline_s'])
    changed = builder._request(request | {'env': {'BUILD_JOBS':'4'}})
    assert identity(changed) != identity(spark)
    with pytest.raises(ValueError,match='Dependency'):
        builder._request(request | {'dependency':dict(request['dependency'],commit='0'*40)})
    with pytest.raises(ValueError,match='90 minutes'):
        builder._request(request | {'deadline_s':5401})


def test_spark_image_check_is_opt_in_through_the_existing_node_grant(store, request_build):
    from jiuwenswarm.factory.scheduler import check_ceiling

    # A build node whose ceiling is the ordinary build grant (no extra effect for the image check).
    build_image = dict(node_id='build_image', kind='build',
                       authority_ceiling=dict(effects=['process.exec', 'workspace.read', 'workspace.write'],
                                              workspace='read'))
    builder = Builder(store)
    pinned = dict(request_build, target='spark-gb10', build_target='llama-server', delivery='image',
                  dependency=dict(request_build['source']))
    check_ceiling(build_image, 'builder', 'submit')
    assert 'verify_image' not in builder._request(pinned)
    assert builder._request(dict(pinned, verify_image=True))['verify_image'] is True
    for changes in ({'delivery': 'native'}, {'build_target': 'strata-dsv41'}, {'target': 'jetson-orin'},
                    {'verify_image': 'true'}):
        with pytest.raises(ValueError, match='verify_image'):
            builder._request({**pinned, 'verify_image': True, **changes})


@pytest.mark.parametrize('proof_present', [True, False])
def test_spark_worker_publishes_the_image_check_artifact(store, request_build, monkeypatch, proof_present):
    from jiuwenswarm.factory import build_job

    builder = Builder(store)
    request = builder._request(dict(request_build, target='spark-gb10', build_target='llama-server',
                                    dependency=dict(request_build['source']), verify_image=True))
    attempt = store.create_attempt('t', dict(kind='build', idem_key='fixture', fingerprint='fixture',
                                             request=request, resources={}))
    aid = attempt['attempt_id']
    image_id, digest = 'sha256:' + 'a' * 64, 'b' * 64
    proof = dict(status='passed', source_commit=request['source']['commit'], image_id=image_id, executable_sha256=digest)

    def engine(argv, **kwargs):
        assert '--verify-image' in argv
        out = Path(argv[argv.index('--out') + 1])
        out.mkdir()
        record = dict(status='success', image=dict(Id=image_id), executable_sha256=digest)
        if proof_present:
            record['image_check'] = proof
        (out / 'build-record.json').write_text(json.dumps(record))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(build_job.subprocess, 'run', engine)
    assert build_job.run(store, 't', aid, request) == (0 if proof_present else 1)
    receipt = json.loads(store.artifact_bytes('t', aid + ':receipt'))
    if proof_present:
        assert receipt['image_check']['artifact_id'] == aid + ':image-check'
        assert receipt['executable_sha256'] == digest
        assert json.loads(store.artifact_bytes('t', aid + ':image-check')) == proof
    else:
        assert 'image_check' not in receipt
        assert store.read('t', aid + ':build-result')['error']['code'] == 'IMAGE_CHECK_RECORD_INVALID'


@pytest.mark.parametrize('second_inflight', [False, True])
def test_x86_native_builder_retains_task_owned_compiled_bundle(store, tmp_path, worker, monkeypatch, second_inflight):
    import platform
    import shutil
    import tarfile

    if platform.machine() != 'x86_64' or not all(shutil.which(t) for t in ('cmake', 'c++', 'readelf')):
        pytest.skip('requires an x86-64 native C++ toolchain')
    from jiuwenswarm.factory.lab_manager import LabManager

    marker = tmp_path / 'worker-only-marker'
    marker.write_text('fixture')
    monkeypatch.setenv('FACTORY_TEST_WORKER_ENV', 'fixture')
    source = tmp_path / 'native-source'
    source.mkdir()
    (source / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.16)\nproject(proof LANGUAGES CXX)\n'
        f'if(DEFINED ENV{{FACTORY_TEST_WORKER_ENV}} OR EXISTS "{marker}" OR EXISTS "{store.home / "factory.sqlite"}")\n'
        '  message(FATAL_ERROR "native compilation saw host state")\nendif()\n'
        'execute_process(COMMAND touch "${CMAKE_SOURCE_DIR}/write-probe" RESULT_VARIABLE source_write)\n'
        'if(source_write EQUAL 0)\n  message(FATAL_ERROR "native source is writable")\nendif()\n'
        'set(CMAKE_RUNTIME_OUTPUT_DIRECTORY "${CMAKE_BINARY_DIR}/bin")\n'
        'add_executable(llama-server main.cpp)\n')
    (source / 'main.cpp').write_text('int main() { return 0; }\n')

    def git(*args):
        return subprocess.check_output(['git', '-C', str(source), *args], text=True).strip()

    git('init', '-q')
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'fixture')
    rev = git('rev-parse', 'HEAD')
    builder = Builder(store)
    request = dict(target='x86-64-cpu', build_target='llama-server', delivery='native',
                   source=dict(path=str(source), commit=rev), tag='factory/llamacpp:cpu-fixture')
    store.create_task(dict(task_id='other', objective='Attach its own compiled build'))
    attempt = builder.submit('t', request, 'cpu-test')
    if second_inflight:
        other = builder.submit('other', request, 'cpu-test')
    worker()
    aid = attempt['attempt_id']
    assert until(builder.jobs, aid, timeout=30)['state'] == 'succeeded'
    receipt = json.loads(store.artifact_bytes('t', aid + ':receipt'))
    retained = store.read_artifact('t', receipt['compiled_engine']['artifact_id'])
    with tarfile.open(store.home / retained['location']) as archive:
        manifest = json.load(archive.extractfile('manifest.json'))
        binary = archive.extractfile('bin/llama-server')
        assert hashlib.file_digest(binary, 'sha256').hexdigest() == receipt['executable']['sha256']
    assert manifest['source']['commit'] == rev
    assert manifest['platform'] == 'linux/amd64'
    assert receipt['image_id'] is None
    if not second_inflight:
        other = builder.submit('other', request, 'cpu-test')
    second_id = other['attempt_id']
    assert aid != second_id
    assert until(builder.jobs, second_id, timeout=30)['state'] == 'succeeded'
    second = json.loads(store.artifact_bytes('other', second_id + ':receipt'))
    assert second['compiled_engine']['artifact_id'] == second_id + ':compiled-engine'
    subject = dict(kind='native_build', transfer='attach', build_attempt_id=second_id,
                   identity=dict(executable_sha256=second['executable']['sha256'],
                                 artifact_id=second['compiled_engine']['artifact_id']))
    assert LabManager(store, mailbox=tmp_path / 'mailbox')._verify_subject('other', 'engine', subject)['verified']
    assert builder.submit('other', request, 'cpu-reuse')['attempt_id'] == second_id


def test_compiled_spark_builder_requires_operator_cross_toolchain(store, request_build, tmp_path, monkeypatch):
    builder = Builder(store)
    request = dict(target='spark-gb10', build_target='llama-server', delivery='compiled',
                   source=request_build['source'], tag='factory/llamacpp:cross-fixture')
    monkeypatch.delenv('FACTORY_LLAMA_CROSS_ROOT', raising=False)
    with pytest.raises(ValueError, match='FACTORY_LLAMA_CROSS_ROOT'):
        builder._request(request)
    root = tmp_path / 'approved-toolchain'
    for name in (
        'tc/usr/bin/aarch64-linux-gnu-gcc', 'tc/usr/bin/aarch64-linux-gnu-g++',
        'cuda-13.0/bin/nvcc', 'cuda-13.0/bin/cuobjdump', 'redistrib_13.0.2.json',
    ):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)
    monkeypatch.setenv('FACTORY_LLAMA_CROSS_ROOT', str(root))
    pinned = builder._request(request)
    assert pinned['target'] == 'spark-gb10'
    assert pinned['delivery'] == 'native'
    assert pinned['cross_toolchain']['root'] == str(root)
    assert len(pinned['cross_toolchain']['files']) == 5
    with pytest.raises(ValueError, match='Spark build deadline exceeds'):
        builder._request(dict(request, deadline_s=5401))
    from jiuwenswarm.factory import build_job

    for name, pin in (('build_job.py', 'worker_sha256'), ('lab_lifecycle.py', 'lifecycle_sha256')):
        stale = dict(pinned, **{pin: '0' * 64})
        attempt = store.create_attempt('t', dict(kind='build', request=stale, idem_key=pin, fingerprint=pin))
        attempt_id = attempt['attempt_id']
        assert build_job.run(store, 't', attempt_id, stale) == 1
        assert store.read('t', attempt_id + ':build-result')['error'] == dict(code='INPUT_CHANGED', path=name)
    (root / 'cuda-13.0/bin/nvcc').write_text('changed compiler')
    assert builder._request(request)['recipe_sha256'] != pinned['recipe_sha256']


@pytest.mark.parametrize('bridged', [False, True])
def test_compiled_spark_admission_through_actor_capsule(store, request_build, tmp_path, monkeypatch, bridged):
    import asyncio
    import tomllib

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from jiuwenswarm.factory.controller import configure_agent

    source = Path(request_build['source']['path'])
    workspace = store.home / 'agent-workspace'
    workspace.mkdir()
    source.rename(workspace / 'source')
    request = dict(target='spark-gb10', build_target='llama-server', delivery='compiled',
                   source=dict(request_build['source'], path=str(workspace / 'source')),
                   tag='factory/llamacpp:actor-cross')
    root = tmp_path / 'host-toolchain'
    for name in ('tc/usr/bin/aarch64-linux-gnu-gcc', 'tc/usr/bin/aarch64-linux-gnu-g++',
                 'cuda-13.0/bin/nvcc', 'cuda-13.0/bin/cuobjdump', 'redistrib_13.0.2.json'):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(name)

    monkeypatch.setenv('FACTORY_LLAMA_CROSS_ROOT', str(root))
    builder = Builder(store)
    bridge_process = None
    if bridged:
        inbox = tmp_path / 'bridge'
        inbox.mkdir()
        bridge_process = subprocess.Popen(
            [sys.executable, '-m', 'jiuwenswarm.factory.bridge', '--workspace', str(workspace),
             '--queue', str(builder.jobs.jobq_dir), '--jobq', str(builder.jobs.jobq_bin), '--inbox', str(inbox)],
            env=dict(os.environ, FACTORY_BRIDGE_HOME=str(store.home)), stdin=subprocess.DEVNULL)
        monkeypatch.setenv('FACTORY_BRIDGE_DIR', str(inbox))
        monkeypatch.delenv('FACTORY_LLAMA_CROSS_ROOT')

    async def actor_submit():
        config_path = configure_agent(dict(store.get_task('t'), allowed_effects=['process.exec']),
                                      ['process.exec'], store.home)
        config = tomllib.loads(config_path.read_text())['mcp_servers']['cc']
        assert ('FACTORY_LLAMA_CROSS_ROOT' in config['env']) == (not bridged)
        params = StdioServerParameters(command=config['command'], args=config['args'], env=config['env'])
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            accepted = await session.call_tool('cc_call', {
                'cc': 'factory.builder', 'capability': 'submit',
                'inputs': {'request': request, 'idem_key': 'actor-cross'}})
            result = accepted.structuredContent or json.loads(accepted.content[0].text)
            assert result['state'] == 'succeeded', result
            assert result['outputs']['state'] == 'queued'
            return result['outputs']['attempt_id']

    try:
        aid = asyncio.run(actor_submit())
        pinned = store.read('t', aid)['request']
        assert pinned['cross_toolchain']['root'] == str(root)
        for name, pin in (('build_job.py', 'worker_sha256'), ('lab_lifecycle.py', 'lifecycle_sha256')):
            file = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory' / name
            assert pinned[pin] == hashlib.sha256(file.read_bytes()).hexdigest()
        assert pinned['deadline_s'] <= 5400
    finally:
        if bridge_process:
            bridge_process.terminate()
            bridge_process.wait(timeout=10)
