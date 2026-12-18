"""One release per delivery: digest-addressed blobs, negotiated transfer, admission before launch."""
import hashlib
import io
import json
from pathlib import Path
import runpy
import subprocess
import sys
import tarfile
import threading

import pytest

from jiuwenswarm.factory import lab_build, lab_http, lab_packaging, release
from jiuwenswarm.factory.blobstore import BlobError, BlobStore, safe_relative
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, dispatch
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.store import ScopeDenied

from test_lab_build import RECIPES, repo  # noqa: F401  (fixture)
from test_lab_manager import lab_task

pytestmark = pytest.mark.skipif(sys.platform == 'win32', reason='the lab side uses POSIX hard links')
FACTORY, LAB = 'factory-token-0123', 'lab-token-4567'
EXECUTABLE = b'\x7fELF fake llama-server'


@pytest.fixture
def server(tmp_path):
    root = tmp_path / 'served'
    httpd = MailboxServer(('127.0.0.1', 0), Mailbox(root), dict(factory=FACTORY, lab=LAB))
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f'http://127.0.0.1:{httpd.server_port}', root
    httpd.shutdown()
    httpd.server_close()


def oci_layout(root, executable=EXECUTABLE, arch='arm64', base_layer=False):
    """An OCI image layout holding /opt/llamacpp/llama-server."""
    if (root / 'index.json').is_file():
        return root  # an image is built once; gzip stamps the time, so a rebuild would be other bytes
    blobs = root / 'blobs' / 'sha256'
    blobs.mkdir(parents=True, exist_ok=True)

    def put(data):
        sha = hashlib.sha256(data).hexdigest()
        (blobs / sha).write_bytes(data)
        return 'sha256:' + sha, len(data)

    def layer(name, data):
        contents = io.BytesIO()
        with tarfile.open(fileobj=contents, mode='w:gz') as tar:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
        digest, size = put(contents.getvalue())
        return dict(mediaType='application/vnd.oci.image.layer.v1.tar+gzip', digest=digest, size=size)

    layers = [layer('etc/runtime', b'fixture runtime')] if base_layer else []
    layers.append(layer('opt/llamacpp/llama-server', executable))
    config = json.dumps(dict(architecture=arch, os='linux', config=dict(Entrypoint=['/opt/llamacpp/llama-server']),
                             rootfs=dict(type='layers', diff_ids=['sha256:' + '0' * 64] * len(layers)))).encode()
    config_digest, config_size = put(config)
    manifest = json.dumps(dict(schemaVersion=2, mediaType='application/vnd.oci.image.manifest.v1+json',
                               config=dict(mediaType='application/vnd.oci.image.config.v1+json', digest=config_digest, size=config_size),
                               layers=layers)).encode()
    manifest_digest, manifest_size = put(manifest)
    (root / 'index.json').write_text(json.dumps(dict(schemaVersion=2, manifests=[dict(
        mediaType='application/vnd.oci.image.manifest.v1+json', digest=manifest_digest, size=manifest_size,
        platform=dict(os='linux', architecture=arch))])))
    (root / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    return root


def pack(tmp_path, second=b'shard two ' * 3000):
    directory = tmp_path / 'pack'
    directory.mkdir(exist_ok=True)
    first = directory / 'tiny-00001-of-00002.gguf'
    first.write_bytes(b'GGUF shard one ' * 4000)
    (directory / 'tiny-00002-of-00002.gguf').write_bytes(second)
    return [first, directory / 'tiny-00002-of-00002.gguf']


LAUNCH = {'A': dict(argv=['-m', '{pack}/tiny-00001-of-00002.gguf', '-c', '512'], env={},
                    mounts=[dict(role='pack', target='/models', readonly=True)],
                    limits=dict(memory_bytes=16 << 30, swap_bytes=0))}


@pytest.fixture
def factory(store, repo, tmp_path, monkeypatch):  # noqa: F811
    root, base = repo
    store.create_task(dict(task_id='lt', objective='deliver a release', contract_id='star-deepseek-v2'))
    (root / 'util.c').write_text('int util(void){return 5;}\n')
    monkeypatch.setattr(lab_build, 'RECIPES', RECIPES)
    return store, root, base


def seal(manager, root, base, tmp_path, files, executable=EXECUTABLE, arch='arm64'):
    # One stored source bundle per change: a git base bundle is not byte-reproducible (pack threads),
    # so a re-bundled identical tree may differ in bytes; the factory reuses the stored artifact.
    shipped = getattr(manager, '_test_shipped', None) or manager.source_bundle('lt', root, base, 'hello', include_base=True)
    manager._test_shipped = shipped
    layout = oci_layout(tmp_path / f'oci-{arch}-{hashlib.sha256(executable).hexdigest()[:8]}', executable, arch)
    sealed = manager.release('lt', source_artifact=shipped['artifact_id'], pack_files=files, engine=dict(
        oci_layout=str(layout), platform=f'linux/{arch}', profile='spark-gb10',
        executable=dict(path='/opt/llamacpp/llama-server', sha256=hashlib.sha256(EXECUTABLE).hexdigest())),
        launch=LAUNCH)
    subjects = dict(stock=dict(kind='stock', identity=dict(name='stock llama.cpp')), cache=shipped['subject'])
    return sealed, subjects


def report_script(tmp_path):
    script = tmp_path / 'lab.py'
    script.write_text('''import json, sys
from pathlib import Path
out, pack = Path(sys.argv[1]), Path(sys.argv[2])
names = sorted(p.name for p in pack.iterdir() if not p.name.startswith('.'))
(out / "files" / "samples").write_text(json.dumps(names))
report = dict(outcome="completed", summary="admitted and ran",
  results=[dict(test_id="ttft", arm=a, request="p512", metric="client_ttft_ms", unit="ms", samples=[1.0]) for a in ("A", "C3")],
  checks=[dict(test_id="parity", check="gate_unset_parity", arm="C3", verdict="pass")], limits=["test"])
(out / "report.json").write_text(json.dumps(report))
''')
    return script


def test_actor_releases_retained_oci_from_owned_predecessor(factory, tmp_path, monkeypatch):
    from jiuwenswarm.factory.final_binding import freeze_binding

    store, _, _ = factory
    mailbox = Mailbox(tmp_path / 'mailbox')
    manager = LabManager(store, mailbox, route='mailbox')
    attempt_id = 'build-attempt'
    fingerprint = 'fixture-fingerprint'
    layout = oci_layout(store.home / 'builds' / attempt_id / 'engine' / 'oci')
    index_path = layout / 'index.json'
    index = json.loads(index_path.read_text())
    descriptor = index['manifests'][0]
    # Docker's OCI export can omit the platform from the descriptor.
    descriptor.pop('platform')
    index_path.write_text(json.dumps(index))
    manifest_digest = descriptor['digest']
    config_digest = json.loads((layout / 'blobs' / 'sha256' / manifest_digest[7:]).read_text())['config']['digest']
    receipt = dict(request_fingerprint=fingerprint, image_id=manifest_digest, target='spark-gb10',
                   oci=dict(layout=str(layout), manifest_digest=manifest_digest, config_digest=config_digest,
                            platform='linux/arm64', executable_path='/opt/llamacpp/llama-server'),
                   executable_sha256=hashlib.sha256(EXECUTABLE).hexdigest())

    def successful_build(build_id, image_id):
        request = dict(node_id='build', target='spark-gb10', build_target='llama-server')
        store.create_attempt('lt', dict(attempt_id=build_id, idem_key=build_id, kind='build', fingerprint=fingerprint,
                                        request=request))
        store.transition_attempt('lt', build_id, 'running')
        receipt_id = build_id + ':receipt'
        data = json.dumps(dict(receipt, image_id=image_id)).encode()
        store.put_artifact('lt', receipt_id, data, 'application/json', build_id)
        store.transition_attempt('lt', build_id, 'succeeded', result_refs=[receipt_id])

    successful_build(attempt_id, receipt['image_id'])
    successful_build('unaccepted-sibling', receipt['image_id'])
    successful_build('unrelated-image', 'sha256:' + '0' * 64)
    from jiuwenswarm.factory import taskgraph
    entry = dict(name='image', kind='image')
    producer = dict(node_id='build', kind='build', state='done', depends_on=[], check=dict(outputs=[entry]))
    measured = NodeChecks(store).host_check(store.get_task('lt'), producer, entry,
                                            dict(build_attempt_id=attempt_id, image_id=receipt['image_id']))
    assert measured['passed'], measured['reason']
    producer['evidence_ids'] = [measured['obs_id']]
    graph = dict(taskgraph.plan_get(store, 'lt'), nodes=[
        producer,
        dict(node_id='deliver', kind='deliver', state='running', depends_on=['build']),
        dict(node_id='unrelated', kind='deliver', state='running', depends_on=[]),
    ])
    monkeypatch.setattr(taskgraph, 'plan_get', lambda *_: graph)
    monkeypatch.setenv('FACTORY_NODE_ID', 'unrelated')
    args = dict(engine=dict(build_attempt_id=attempt_id))
    with pytest.raises(ScopeDenied, match='completed predecessor'):
        dispatch(store.scoped('lt'), 'lt', 'release', args)

    monkeypatch.setenv('FACTORY_NODE_ID', 'deliver')
    with pytest.raises(ScopeDenied, match='accepted image output'):
        dispatch(store.scoped('lt'), 'lt', 'release', dict(engine=dict(build_attempt_id='unaccepted-sibling')))
    with pytest.raises(ValueError, match='image ID differs from the retained OCI config and manifest'):
        manager.release('lt', engine=dict(build_attempt_id='unrelated-image'))
    with pytest.raises(ValueError, match='complete engine identity'):
        dispatch(store.scoped('lt'), 'lt', 'release', dict(engine=dict(build_attempt_id=attempt_id, config_digest='other')))
    result = dispatch(store.scoped('lt'), 'lt', 'release', args)
    digest = result['release_digest']
    sealed_engine = manager._release('lt', digest)['engine']
    assert sealed_engine['build_attempt_id'] == attempt_id
    assert sealed_engine['manifest']['digest'] == manifest_digest
    assert sealed_engine['config']['digest'] == config_digest
    assert sealed_engine['executable']['sha256'] == receipt['executable_sha256']

    image = dict(kind='container_image', identity=dict(id=receipt['image_id']), build_attempt_id=attempt_id)
    wrong = dict(kind='container_image', identity=dict(id=receipt['image_id']))
    with pytest.raises(ValueError, match='must cite the successful build'):
        manager.compose('lt', lab_task(dict(stock=wrong, cache=image)), release=digest)
    package = manager.compose('lt', lab_task(dict(stock=image, cache=image)), node_id='deliver', release=digest)
    freeze_binding(store, 'lt', 'deliver')
    package_id = package['package_id']
    with monkeypatch.context() as patch:
        patch.setenv('FACTORY_NODE_ID', 'unrelated')
        with pytest.raises(ScopeDenied, match='Only the delivery node'):
            manager.send('lt', package_id, 'other-node')
    assert mailbox.requests() == []

    push_release = manager._push_release

    def push_then_supersede(*args):
        transferred = push_release(*args)
        producer['state'] = 'superseded'
        return transferred

    with monkeypatch.context() as patch:
        patch.setattr(manager, '_push_release', push_then_supersede)
        with pytest.raises(ValueError, match='dependency build is superseded'):
            manager.send('lt', package_id, 'stale-in-transfer')
    staged_request, = mailbox.requests()
    assert mailbox.latest(staged_request, 'request') is None
    producer['state'] = 'done'

    post = mailbox.post

    def post_then_interrupt(*args):
        post(*args)
        raise RuntimeError('interrupted after publish')

    with monkeypatch.context() as patch:
        patch.setattr(mailbox, 'post', post_then_interrupt)
        with pytest.raises(RuntimeError, match='interrupted after publish'):
            manager.send('lt', package_id, 'send-build')
    request_id = request_id_for('lt', package_id, 'send-build', run_id=package['run_id'])
    intent = json.loads(store.artifact_bytes('lt', request_id + ':send-intent'))
    authorized = json.loads(store.artifact_bytes('lt', 'lab-publication:' + request_id))
    assert intent['package_id'] == package_id and intent['delivery'] == authorized['delivery']
    assert authorized['dispatch']['node_id'] == 'deliver'
    other = Mailbox(tmp_path / 'empty-mailbox')
    with pytest.raises(MailboxError, match='original mailbox required'):
        LabManager(store, other, route='mailbox').send('lt', package_id, 'send-build')
    assert other.requests() == []
    producer['state'] = 'superseded'
    sent = manager.send('lt', package_id, 'send-build')
    assert sent['request_id'] == request_id
    assert sent['state'] == 'requested' and 'report_wait' not in sent
    assert mailbox.package(sent['request_id'])['release']['document']['engine'] == sealed_engine
    assert [message['type'] for message in sent['messages']] == ['request']
    with pytest.raises(ValueError, match='dependency build is superseded'):
        manager.send('lt', package_id, 'superseded-before-publish')

    producer['state'] = 'done'
    layout.rename(layout.with_name('moved-oci'))
    with pytest.raises(ValueError, match='The retained OCI layout is unavailable for build build-attempt'):
        dispatch(store.scoped('lt'), 'lt', 'release', args)


def test_release_names_content_only_and_its_problems():
    with pytest.raises(BlobError):
        safe_relative('../escape.gguf')
    with pytest.raises(BlobError):
        safe_relative('/abs/x.gguf')
    assert safe_relative('sub/x-00001-of-00002.gguf') == 'sub/x-00001-of-00002.gguf'
    launch = release.launch_section(LAUNCH)
    document = dict(schema=release.SCHEMA, launch=dict(launch, digest='0' * 64),
                    pack=dict(first='a.gguf', format='files', bytes=1,
                              members=[dict(name='a.gguf', sha256='a' * 64, size=1)] * 2),
                    workload=dict(assets=[dict(name='p.txt', sha256='b' * 64, size=1)]),
                    contract=dict(id='/home/me/contract.json', sha256='c' * 64))
    problems = release.problems_of(document)
    assert any('launch/digest' in p for p in problems)
    assert any('listed twice' in p for p in problems)
    assert any('absolute host path' in p for p in problems)


def test_status_distinguishes_staging_from_publication(store, tmp_path, monkeypatch):
    from jiuwenswarm.factory import lab_agent

    monkeypatch.delenv('FACTORY_LAB_MANAGER_URL', raising=False)
    monkeypatch.setattr(lab_agent, 'QueueAdapter', lambda *args: pytest.fail('Unpublished request reached the local queue'))
    mailbox = Mailbox(tmp_path / 'mailbox')
    manager = LabManager(store, mailbox, route='queue')
    package_id = 'labpkg-fixture'
    package = dict(package_id=package_id, origin=dict(task_id='t'))
    store.put_artifact('t', 'lab-package:' + package_id, json.dumps(package).encode(), 'application/json', None)
    request_id = request_id_for('t', package_id, 'reuse-this-key')
    mailbox.open_request(request_id, package)
    assert manager.status('t', request_id)['state'] == 'staged'

    mailbox.post(request_id, 'factory', 'request')
    manager = LabManager(store, mailbox, route='mailbox')
    assert manager.status('t', request_id)['state'] == 'requested'


@pytest.mark.parametrize('capability', ['send', 'compose'])
def test_send_deadline_carries_exact_recovery_instructions(monkeypatch, capsys, capability):
    def expire(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, kwargs['timeout'])

    inputs = dict(package_id='labpkg-fixture', idem_key='reuse-this-key', wait_for_report=True)
    monkeypatch.setenv('FACTORY_TASK_ID', 't')
    monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(dict(capability=capability, inputs=inputs))))
    monkeypatch.setattr(subprocess, 'run', expire)
    runner = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs/lab_manager/run.py'
    runpy.run_path(str(runner))
    error = json.loads(capsys.readouterr().out)['error']
    assert error['code'] == 'TIMEOUT'
    if capability == 'send':
        assert 'Publication is unconfirmed' in error['message']
        assert 'same package_id, idem_key and wait_for_report' in error['message']
        assert request_id_for('t', inputs['package_id'], inputs['idem_key']) in error['message']
    else:
        assert error['message'] == 'Factory API exceeded the bounded call deadline'


def test_release_rejects_an_oci_descriptor_with_an_invalid_digest(tmp_path):
    layout = oci_layout(tmp_path / 'oci')
    index = layout / 'index.json'
    document = json.loads(index.read_text())
    document['manifests'][0]['digest'] = 'sha256:not-a-digest'
    index.write_text(json.dumps(document))
    with pytest.raises(ValueError, match='Invalid OCI SHA-256 digest'):
        release.engine_section(layout, 'linux/arm64')


def test_release_rejects_oci_index_or_layer_outside_the_layout(tmp_path):
    layout = oci_layout(tmp_path / 'oci')
    index = layout / 'index.json'
    manifest_digest = json.loads(index.read_text())['manifests'][0]['digest'][7:]
    blobs = layout / 'blobs' / 'sha256'
    manifest = json.loads((blobs / manifest_digest).read_text())
    layer = blobs / manifest['layers'][0]['digest'][7:]
    for path in (index, layer):
        outside = path.rename(tmp_path / path.name)
        path.symlink_to(outside)
        with pytest.raises(ValueError, match='outside its authorized root'):
            release.engine_section(layout, 'linux/arm64')
        path.unlink()
        outside.rename(path)


def test_pack_manifest_rejects_a_member_outside_the_pack_root(tmp_path):
    root = tmp_path / 'pack'
    (root / 'nested').mkdir(parents=True)
    outside = tmp_path / 'fixture.gguf'
    outside.write_bytes(b'fixture')
    (root / 'nested' / outside.name).symlink_to(outside)
    manifest = root / 'pack.json'
    manifest.write_text(json.dumps(dict(format=release.PACK_MANIFEST, files=[
        dict(name='nested/fixture.gguf', bytes=7, sha256=hashlib.sha256(b'fixture').hexdigest())])))
    with pytest.raises(ValueError, match='outside its authorized root'):
        release.pack_section(manifest=manifest)


@pytest.mark.parametrize(('entries_key', 'size_key'), [('files', 'bytes'), ('members', 'size')])
def test_agent_admits_manifest_tokenizers_and_sidecars(tmp_path, entries_key, size_key):
    mailbox = Mailbox(tmp_path / 'mailbox')
    models = [('weights.gguf', b'weights', 'shard'), ('tokenizer.json', b'tokenizer', 'tokenizer'),
              ('model-config.json', b'model config', 'sidecar'), ('release-note.txt', b'note', 'sidecar')]
    entries = []
    for name, content, role in models:
        path = tmp_path / name
        path.write_bytes(content)
        sha, size = mailbox.blobs.put_file(path)
        entries.append(dict(name=name, sha256=sha, role=role, **{size_key: size}))

    manifest = tmp_path / 'pack-manifest.json'
    raw = json.dumps({'format': release.PACK_MANIFEST, entries_key: entries[:-1]}).encode()
    manifest.write_bytes(raw)
    manifest_sha, manifest_size = mailbox.blobs.put_file(manifest)
    verified = lab_packaging.verify_pack_manifest_blob(raw, expected_sha256=manifest_sha, expected_size=manifest_size)
    assert verified['format'] == 'files'
    assert verified['first'] == 'weights.gguf'
    assert [member['role'] for member in verified['members']] == ['shard', 'tokenizer', 'sidecar']
    release_sidecar = dict(name='release-note.txt', size=entries[-1][size_key], sha256=entries[-1]['sha256'], role='sidecar')
    document, digest = release.make(pack=dict(
        format=verified['format'], first=verified['first'], bytes=verified['total_bytes'] + release_sidecar['size'],
        members=[*verified['members'], release_sidecar],
        manifest=dict(name=manifest.name, sha256=manifest_sha, size=manifest_size),
    ))
    request_id = request_id_for('task', 'package', 'manifest-members')
    mailbox.open_request(request_id, dict(package_id='package', contract={'sha256': 'c' * 64},
                                          release={'document': document, 'digest': digest}))
    mailbox.post(request_id, 'factory', 'request')
    receipt = LabAgent(mailbox, profile='spark-gb10').admit(request_id)
    assert receipt['decision'] == 'admitted', receipt['problems']
    assert (Path(receipt['pack']['view']) / 'tokenizer.json').read_bytes() == b'tokenizer'

    legacy = dict(document, pack=dict(document['pack'], members=[
        *(dict(row, role='shard') for row in verified['members']), release_sidecar,
    ]))
    assert release.admit(legacy, release.digest_of(legacy), mailbox.blobs)['decision'] == 'admitted'

    # Even a release-only sidecar cannot replace a manifest-listed tokenizer with different bytes.
    changed = dict(document, pack=dict(document['pack'], members=[
        document['pack']['members'][0],
        dict(document['pack']['members'][1], sha256=release_sidecar['sha256'], size=release_sidecar['size']),
        *document['pack']['members'][2:],
    ]))
    changed['pack']['bytes'] = sum(row['size'] for row in changed['pack']['members'])
    refused = release.admit(changed, release.digest_of(changed), mailbox.blobs)
    assert refused['decision'] == 'refused'
    assert 'pack/manifest: the pack manifest lists other files than the release' in refused['problems']


def test_actor_release_keeps_workspace_scope_and_checks_the_path_at_upload(store, tmp_path, monkeypatch):
    from jiuwenswarm.factory.pack_parts import open_source

    store.create_task(dict(task_id='lt', objective='deliver', contract_id='star-deepseek-v2'))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    monkeypatch.setenv('FACTORY_WORKSPACE', str(workspace))
    payload = workspace / 'weights.gguf'
    payload.write_bytes(b'fixture')
    outside = tmp_path / 'fixture.bin'
    outside.write_bytes(b'fixture')
    with pytest.raises(ValueError, match='pack_files must be a list of file path strings'):
        dispatch(store.scoped('lt'), 'lt', 'release',
                 dict(pack_files=[{'path': str(payload), 'mount': '/fixture.gguf'}]))
    sealed = dispatch(store.scoped('lt'), 'lt', 'release', dict(pack_files=[str(payload)], shard_parts=False))
    digest = sealed['release_digest']
    manager = LabManager(store)
    document = manager._release('lt', digest)
    sha = document['pack']['members'][0]['sha256']
    sources = json.loads(store.artifact_bytes('lt', 'release-sources:' + digest))
    assert sources[sha]['root'] == str(workspace.resolve())
    package = dict(release=dict(document=document, digest=digest))

    class MailboxFixture:
        def blobs_missing(self, request_id, rows):
            payload.unlink()
            payload.symlink_to(outside)
            return [row for row in rows if row['sha256'] == sha]

        def blob_upload(self, request_id, descriptor, source, **_):
            with open_source(source):
                pytest.fail('Upload opened a replaced symlink')

    manager.mailbox = MailboxFixture()
    with pytest.raises(ValueError, match='outside its authorized root'):
        manager._push_release('lt', 'request', package)
    monkeypatch.setattr(manager.mailbox, 'blobs_missing', lambda request_id, rows: [])
    assert manager._push_release('lt', 'request', package)['sent_bytes'] == 0


def test_reseal_preserves_an_identical_historical_source_map(store, tmp_path, monkeypatch):
    from jiuwenswarm.factory.store import ArtifactConflict

    store.create_task(dict(task_id='lt', objective='deliver', contract_id='star-deepseek-v2'))
    workspace = tmp_path / 'workspace'
    workspace.mkdir()
    payload = workspace / 'weights.gguf'
    payload.write_bytes(b'fixture')
    mailbox = Mailbox(tmp_path / 'lab')
    manager = LabManager(store, mailbox)
    record = manager._record

    def historical_record(task_id, name, data, media_type='application/json'):
        if name.startswith('release-sources:'):
            sources = json.loads(data)
            for source in sources.values():
                source.pop('root', None)
            data = (release.canonical(sources) + '\n').encode()
        return record(task_id, name, data, media_type)

    with monkeypatch.context() as fixture:
        fixture.setattr(manager, '_record', historical_record)
        sealed = manager.release('lt', pack_files=[payload], scope_root=workspace, shard_parts=False)
    document, digest = sealed['document'], sealed['release_digest']
    source_id = 'release-sources:' + digest
    prior = store.artifact_bytes('lt', source_id)
    sha = document['pack']['members'][0]['sha256']
    assert json.loads(prior)[sha] == {'path': str(payload)}
    result = manager.release('lt', pack_files=[payload], scope_root=workspace, shard_parts=False)
    assert result['release_digest'] == digest and store.artifact_bytes('lt', source_id) == prior
    scoped = json.loads(store.artifact_bytes('lt', 'release-sources-scoped:' + digest))
    assert scoped[sha] == {'path': str(payload), 'root': str(workspace)}

    package = dict(schema='factory.lab-package/1', release=dict(document=document, digest=digest))
    request_id = 'labreq-' + digest[:24]
    mailbox.open_request(request_id, package)
    assert manager._push_release('lt', request_id, package)['sent_bytes'] == sealed['bytes']

    alternate = workspace / 'alternate' / payload.name
    alternate.parent.mkdir()
    alternate.write_bytes(payload.read_bytes())
    with pytest.raises(ArtifactConflict):
        manager.release('lt', pack_files=[alternate], scope_root=workspace, shard_parts=False)


def test_two_machine_delivery_moves_each_blob_once_and_admits_before_launch(factory, server, tmp_path):
    store, root, base = factory
    url, served = server
    manager = LabManager(store, RemoteMailbox(url, FACTORY, cache=tmp_path / 'fcache', retries=2))
    assert manager.route == 'mailbox'
    files = pack(tmp_path)
    sealed, subjects = seal(manager, root, base, tmp_path, files)
    task = lab_task(subjects)
    composed = manager.compose('lt', task, release=sealed['release_digest'])
    assert composed['release_digest'] == sealed['release_digest']
    first = manager.send('lt', composed['package_id'], 'first')
    total = sum(row['size'] for row in release.blobs(sealed['document']))
    assert first['transfer']['sent_bytes'] == total and first['transfer']['skipped'] == 0
    # The same release under a new request moves no payload bytes.
    again = manager.send('lt', composed['package_id'], 'second')
    assert again['transfer']['sent_bytes'] == 0 and again['transfer']['skipped'] == sealed['blobs']
    # One changed shard moves exactly that shard.
    changed = pack(tmp_path, b'shard two, changed ' * 2000)
    resealed, _ = seal(manager, root, base, tmp_path, changed)
    recomposed = manager.compose('lt', task, release=resealed['release_digest'])
    third = manager.send('lt', recomposed['package_id'], 'third')
    assert third['transfer']['sent_bytes'] == changed[1].stat().st_size and len(third['transfer']['sent']) == 1

    # The lab side: the agent next to the lab manager reads its directory, no factory store.
    agent = LabAgent(Mailbox(served), 'spark-lab', 'command', 'spark-gb10', state=tmp_path / 'agent-state')
    adapter = CommandAdapter(f'{sys.executable} {report_script(tmp_path)} {{output}} {{pack}}', tmp_path / 'work')
    request = first['request_id']
    serve(agent, adapter, once=True, log=lambda line: None)
    serve(agent, adapter, once=True, log=lambda line: None)
    recorded = manager.report('lt', request)
    assert recorded['valid'], recorded['problems']
    values = recorded['report']
    assert values['release_digest'] == sealed['release_digest'] and values['verdict'] == 'pass'
    assert values['admitted_image']['manifest_digest'] == sealed['document']['engine']['manifest']['digest']
    assert values['admitted_launch_digest'] == sealed['document']['launch']['digest']
    assert values['admitted_executable_sha256'] == hashlib.sha256(EXECUTABLE).hexdigest()
    assert values['admitted_pack_sha256'] == hashlib.sha256(
        release.canonical(sealed['document']['pack']['members']).encode()).hexdigest()
    names = json.loads(store.artifact_bytes('lt', values['files'][0]['artifact_id']))
    assert names == ['tiny-00001-of-00002.gguf', 'tiny-00002-of-00002.gguf']
    assert not any(str(store.home) in json.dumps(m.get('body')) for m in Mailbox(served).messages(request)[0])


def test_report_refuses_a_different_admitted_pack(factory, tmp_path):
    store, root, base = factory
    box = Mailbox(tmp_path / 'mailbox')
    manager = LabManager(store, box, route='mailbox')
    sealed, subjects = seal(manager, root, base, tmp_path, pack(tmp_path))
    composed = manager.compose('lt', lab_task(subjects), release=sealed['release_digest'])
    request = manager.send('lt', composed['package_id'], 'wrong-pack')['request_id']
    agent = LabAgent(box, 'spark-lab', 'command', 'spark-gb10')
    admission = agent.admit(request)
    assert admission['decision'] == 'admitted'
    from jiuwenswarm.factory.lab_manager import admission_problems

    report = {'admission': dict(admission, pack=dict(admission['pack'], sha256='0' * 64))}
    assert admission_problems(report, box.package(request), request) == [
        'admission/pack/sha256: differs from the sealed pack']


def test_load_oci_reads_the_docker_exit_after_the_stream_closes(tmp_path, monkeypatch):
    layout = tmp_path / 'layout'
    layout.mkdir()
    (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    binary = tmp_path / 'docker'
    binary.write_text(f'#!{sys.executable}\n' + '''
import sys
import tarfile

assert sys.argv[1:] == ['load']
with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as archive:
    assert archive.extractfile(archive.next()).read() == b'{"imageLayoutVersion":"1.0.0"}'
sys.stdin.buffer.read()
print('read OCI layout')
''')
    binary.chmod(0o755)
    monkeypatch.setenv('PATH', str(tmp_path))
    assert release.load_oci(layout) == 'read OCI layout\n'


def test_a_remote_lab_agent_pulls_only_what_its_cache_lacks(factory, server, tmp_path):
    store, root, base = factory
    url, _ = server
    manager = LabManager(store, RemoteMailbox(url, FACTORY, cache=tmp_path / 'fcache', retries=2))
    sealed, subjects = seal(manager, root, base, tmp_path, pack(tmp_path))
    composed = manager.compose('lt', lab_task(subjects), release=sealed['release_digest'])
    one = manager.send('lt', composed['package_id'], 'a')['request_id']
    two = manager.send('lt', composed['package_id'], 'b')['request_id']
    agent = LabAgent(RemoteMailbox(url, LAB, cache=tmp_path / 'lcache', retries=2), 'remote-lab', 'operator', 'spark-gb10',
                     cache=tmp_path / 'lab-blobs')
    first = agent.admit(one)
    assert first['decision'] == 'admitted', first['problems']
    assert first['transfer']['received_bytes'] == sealed['bytes']
    second = agent.admit(two)
    assert second['transfer']['received_bytes'] == 0 and second['pack']['view'] == first['pack']['view']
    view = Path(first['pack']['view'])
    assert (view / 'tiny-00001-of-00002.gguf').read_bytes().startswith(b'GGUF')
    with pytest.raises(OSError):
        (view / 'new.gguf').write_bytes(b'x')
    assert agent.blob_store().drop_view(view.name) and not view.exists()
    assert agent.blob_store().has(first['pack'] and sealed['document']['pack']['members'][0]['sha256'])


def test_admission_refuses_missing_corrupt_and_wrong_platform(factory, tmp_path):
    store, root, base = factory
    manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')
    files = pack(tmp_path)
    sealed, _ = seal(manager, root, base, tmp_path, files)
    document, digest = sealed['document'], sealed['release_digest']
    cache = BlobStore(tmp_path / 'lab-cache')
    refused = release.admit(document, digest, cache, profile='spark-gb10')
    assert refused['decision'] == 'refused' and any('missing' in p for p in refused['problems'])
    assert 'view' not in refused.get('pack', {})
    sources = json.loads(store.artifact_bytes('lt', 'release-sources:' + digest))
    for sha, where in sources.items():
        path = store.home / store._get('artifacts', 'lt', where['artifact_id'])['location'] if 'artifact_id' in where else where['path']
        cache.put_file(path, sha)
    assert release.admit(document, digest, cache, profile='spark-gb10')['decision'] == 'admitted'
    # A byte changed in the cache is caught by a verifying admission.
    shard = cache.path(document['pack']['members'][1]['sha256'])
    shard.chmod(0o644)
    data = bytearray(shard.read_bytes())
    data[7] ^= 1
    shard.write_bytes(bytes(data))
    corrupt = release.admit(document, digest, BlobStore(tmp_path / 'lab-cache'), profile='spark-gb10', verify=True)
    assert corrupt['decision'] == 'refused' and any('does not match' in p for p in corrupt['problems'])
    # An amd64 image cannot run on the Spark; another profile is refused too.
    assert any('cannot run' in p for p in release.admit(document, digest, cache, profile='jetson-orin')['problems']
               + release.admit(dict(document, engine=dict(document['engine'], platform=dict(os='linux', architecture='amd64'))),
                               release.digest_of(dict(document, engine=dict(document['engine'], platform=dict(os='linux', architecture='amd64')))),
                               cache, profile='spark-gb10')['problems'])
    assert any('release digest' in p for p in release.admit(document, '0' * 64, cache, profile='spark-gb10')['problems'])


def test_indexed_release_requires_exact_local_platform_manifest(tmp_path, monkeypatch):
    manifest, config, index = ('sha256:' + ch * 64 for ch in 'abc')
    engine, _ = release.engine_section(platform='linux/arm64', manifest_digest=manifest,
                                       config_digest=config, index_digest=index)
    document, digest = release.make(engine=engine)
    probes = []
    chosen = manifest

    def inspect(reference, platform=None):
        probes.append((reference, platform))
        if reference == index:
            return dict(Id=chosen, Descriptor={'digest': chosen}, Architecture='arm64', Os='linux')
        return None

    monkeypatch.setattr(release, '_docker_image', inspect)
    receipt = release.admit(document, digest, tmp_path / 'cache', profile='spark-gb10')
    assert receipt['decision'] == 'admitted'
    assert receipt['image']['local_id'] == manifest
    assert probes == [(index, 'linux/arm64')]
    chosen = config
    refused = release.admit(document, digest, tmp_path / 'cache', profile='spark-gb10')
    assert refused['decision'] == 'refused'
    assert any('different platform manifest' in problem for problem in refused['problems'])


def test_bluezone_native_cuda_release_requires_the_native_worker(tmp_path):
    binary = tmp_path / 'llama-server'
    binary.write_bytes(b'pinned native binary')
    sha = hashlib.sha256(binary.read_bytes()).hexdigest()
    config = 'sha256:' + 'a' * 64
    engine, _ = release.engine_section(
        platform='linux/amd64', config_digest=config,
        executable={'path': '/opt/llamacpp/llama-server', 'sha256': sha},
        requires=dict(profile='bluezone-sm89', sm='89', execution_mode='native_x86_64', native_cuda_series='13.2'),
    )
    document, digest = release.make(engine=engine)
    cache = tmp_path / 'cache'
    refused = release.admit(document, digest, cache, profile='bluezone-sm89',
                            docker=lambda _: dict(Id=config, Architecture='amd64'))
    assert refused['decision'] == 'refused'
    assert any('execution_mode' in problem for problem in refused['problems'])
    accepted = release.admit(document, digest, cache, profile='bluezone-sm89', native_binary=str(binary))
    assert accepted['decision'] == 'admitted'
    assert accepted['executable_sha256'] == sha


def test_lab_inbox_and_admit_wait_for_transfer_complete_request(tmp_path):
    mailbox = Mailbox(tmp_path / 'mail')
    agent = LabAgent(mailbox, profile='spark-gb10')
    request = 'labreq-' + 'a' * 24
    document, digest = release.make()
    mailbox.open_request(request, dict(package_id='labpkg-' + 'a' * 32, origin=dict(task_id='fixture'),
                                       lab_task=dict(lab_task_id='fixture', constraints=dict(lab_profile='spark-gb10')),
                                       contract=dict(id='fixture', sha256='0' * 64, document={}),
                                       release=dict(digest=digest, document=document), subjects={}))
    assert agent.inbox() == []
    with pytest.raises(MailboxError, match='factory request message'):
        agent.admit(request)
    with pytest.raises(MailboxError, match='factory request message'):
        agent.accept(request)
    mailbox.post(request, 'factory', 'request', {})
    assert [row['request_id'] for row in agent.inbox()] == [request]
    assert agent.admit(request)['decision'] == 'admitted'


def test_corrupt_upload_is_refused_and_interrupted_upload_resumes(factory, server, tmp_path, monkeypatch):
    store, root, base = factory
    url, served = server
    monkeypatch.setattr(lab_http, 'CHUNK', 64 << 10)
    big = tmp_path / 'big.gguf'
    big.write_bytes(bytes(range(256)) * 4096)  # 1 MiB
    manager = LabManager(store, RemoteMailbox(url, FACTORY, cache=tmp_path / 'fcache', retries=1))
    sealed = manager.release('lt', pack_files=[big])
    package = dict(schema='factory.lab-package/1', release=dict(digest=sealed['release_digest'], document=sealed['document']))
    request = 'labreq-' + 'b' * 24
    remote = RemoteMailbox(url, FACTORY, cache=tmp_path / 'fc2', retries=1)
    remote.open_request(request, package)
    row = release.blobs(sealed['document'])[0]
    # A broken link left 256 KiB; the next push sends only the rest.
    with big.open('rb') as stream:
        Mailbox(served).blob_receive(request, row['sha256'], row['size'], 0, stream, 256 << 10)
    assert remote.blobs_missing(request, [row])[0]['partial'] == 256 << 10
    from jiuwenswarm.factory.blobstore import push
    moved = push(remote, request, [(row, big)])
    assert moved['sent_bytes'] == row['size'] - (256 << 10)
    # A file whose bytes differ from the sealed digest is never installed.
    other = 'labreq-' + 'c' * 24
    bad = tmp_path / 'bad.gguf'
    bad.write_bytes(b'y' * 1000)
    fake = dict(sha256=hashlib.sha256(b'x' * 1000).hexdigest(), size=1000, name='bad.gguf')
    remote.open_request(other, dict(schema='x', release=dict(digest='0' * 64, document=dict(
        schema=release.SCHEMA, workload=dict(assets=[dict(name='bad.gguf', sha256=fake['sha256'], size=1000)])))))
    with pytest.raises(RemoteError):
        remote.blob_upload(other, fake, bad)
    assert remote.blobs_missing(other, [fake])[0]['sha256'] == fake['sha256']
    # A digest the request's release does not name is refused.
    with pytest.raises(RemoteError, match='409|not named'):
        remote.blobs_missing(other, [row])


def test_a_configured_lab_manager_never_falls_back_to_the_local_queue(store, tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MANAGER_URL', 'http://127.0.0.1:9')
    monkeypatch.setenv('FACTORY_LAB_TOKEN', LAB)
    monkeypatch.delenv('FACTORY_LAB_MAILBOX', raising=False)
    assert LabManager(store).route == 'mailbox'
    with pytest.raises(ValueError, match='development mode'):
        LabManager(store, route='queue')
    with pytest.raises(ValueError, match='development mode'):
        LabManager(store, Mailbox(tmp_path / 'm'), route='queue')
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'm'))
    with pytest.raises(ValueError, match='different lab endpoints'):
        LabManager(store)


def test_muse_q2_pack_provenance_across_release_and_report(store, repo, tmp_path, monkeypatch):
    from jiuwenswarm.factory import contract, muse_q2_pack, node_check, taskgraph
    from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture as gguf

    task_id = 'q2-fixture'
    task = store.create_task(dict(task_id=task_id, objective='Exercise seal and report identity with fixture bytes',
                                  contract_id='muse-q2-ttft-v2-rev2'))
    official = contract.load_for_task(task, task['contract_id'])
    build = next(node for node in official['extensions']['factory.node-contracts']['nodes']
                 if node['node_id'] == 'build_candidate')
    build['inputs'].append(dict(name='compiled_pack', **{'from': 'compiler.compiled_pack'}))
    root = tmp_path / 'fixture'
    root.mkdir()
    q2 = root / 'q2'
    q2.mkdir()
    source = gguf.make_source(root)
    files = gguf.make_q2(q2)
    compiler = Path(gguf.__file__).resolve().parents[1] / 'run.py'
    checked = subprocess.run([sys.executable, str(compiler)], input=json.dumps(dict(
        capability='verify_pack', inputs=dict(pack=str(files[0]), source_pack=str(source[0]),
                                              expect_bytes_range=[1, 4 << 20], target='q2_k', hash=True))),
        text=True, capture_output=True, check=True, timeout=15)
    native = json.loads(checked.stdout)['outputs']
    assert native['done'] and native['manifest']['census']['routed_expert'] == {'q2_k': 9}
    manifest = native['manifest']
    manifest_path = root / 'manifest.json'
    manifest_path.write_text(json.dumps(manifest, sort_keys=True, indent=2) + '\n')
    manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    artifact = 'verified-manifest'
    store.put_artifact(task_id, artifact, manifest_path, 'application/json', None)
    nodes = [dict(node_id='compiler', node_contract='compiler', kind='build', state='done'),
             dict(node_id='build-engine', node_contract='build_candidate', kind='build', state='done'),
             dict(node_id='measure_runtime', node_contract='review_q2_runtime', kind='measure', state='proposed'),
             dict(node_id='send_image', node_contract='deliver', kind='deliver', state='proposed',
                  depends_on=['measure_runtime'])]
    monkeypatch.setattr(muse_q2_pack, 'plan_get', lambda *_: dict(nodes=nodes))
    monkeypatch.setattr(taskgraph, 'dispatch_precondition', lambda *_: None)
    builder, measurement = nodes[1:3]
    accepted = dict(passed=True, entry=dict(verifier=muse_q2_pack.COMPILER, seal='manifest',
                                           inputs=dict(target='q2_k', hash=True)),
                    verifier=dict(sealed_artifact=artifact), source_artifacts=[artifact])
    monkeypatch.setattr(node_check, 'accepted_tool_receipts', lambda *_: [accepted])
    load = contract.load_for_task
    monkeypatch.setattr(contract, 'load_for_task', lambda t, i: official if t['task_id'] == task_id else load(t, i))
    box = Mailbox(tmp_path / 'mailbox')
    manager = LabManager(store, box, route='mailbox')
    arms = [arm['id'] for arm in official['arms']]
    checkout, base = repo
    candidate = manager.source_bundle(task_id, checkout, base, 'hello', include_base=True)
    subject = candidate['subject']
    artifact_id = candidate['artifact_id']
    accepted_source = {**subject['identity'], 'sha256': store.read_artifact(task_id, artifact_id)['sha256']}
    def accepted_outputs(_store, _task_id, node, output):
        assert node == builder and output == 'sources'
        return [dict(found=dict(bundles=[accepted_source]))]

    def accepted_groups(_store, _task_id, node, *, kind):
        assert node == measurement and kind == 'evidence'
        yield 'explicit_measurement_port', [dict(refs=dict(evidence_ids=[record['obs_id']]))]

    monkeypatch.setattr(node_check, 'accepted_entries', accepted_outputs)
    monkeypatch.setattr(node_check, 'accepted_groups', accepted_groups)
    subjects = dict(stock=dict(kind='stock', identity=dict(name='fixture')), candidate=subject)
    arm_subjects = {arm: 'stock' if arm == 'reference' else 'candidate' for arm in arms}
    image = dict(oci_layout=str(oci_layout(root / 'oci')), platform='linux/arm64', profile='spark-gb10',
                 executable=dict(path='/opt/llamacpp/llama-server', sha256=hashlib.sha256(EXECUTABLE).hexdigest()))
    release_options = dict(source_artifact=artifact_id, engine=image)
    manifest_options = dict(pack_manifest=manifest_path, pack_root=files[0].parent, shard_parts=False)
    model_args = dict(LAUNCH['A'], argv=['-m', '{pack}/' + files[0].name, '-c', '512'])
    launch = dict.fromkeys(arms, model_args)
    sealed = manager.release(task_id, launch=launch, **release_options, **manifest_options)
    wrong_manifest = root / 'other-manifest.json'
    wrong_manifest.write_text(json.dumps(manifest))
    other = root / 'other'
    other.mkdir()
    changed = gguf.make_q2(other, scale_shift=0.125)
    changed_manifest = root / 'other-pack.json'
    changed_manifest.write_text(json.dumps(dict(manifest, files=[
        dict(name=p.name, bytes=p.stat().st_size, sha256=hashlib.sha256(p.read_bytes()).hexdigest())
        for p in changed])))
    others = [
        manager.release(task_id, launch=launch, **dict(manifest_options, pack_manifest=wrong_manifest)),
        manager.release(task_id, launch=launch, **dict(manifest_options, pack_manifest=changed_manifest,
                                                       pack_root=changed[0].parent)),
        manager.release(task_id, launch=launch, pack_files=files),
    ]
    lab_task = manager.draft_task(task_id, arm_subjects, subjects)['lab_task']
    node = measurement['node_id']
    for mismatch in others:
        with pytest.raises(ValueError, match='accepted compiler manifest'):
            manager.compose(task_id, lab_task, node_id=node, release=mismatch['release_digest'])

    launch_with_other_model = dict(launch)
    launch_with_other_model[arms[-1]] = dict(model_args, argv=[*model_args['argv'], '--hf-repo=other'])
    wrong_launch = manager.release(task_id, launch=launch_with_other_model, **release_options, **manifest_options)
    with pytest.raises(ValueError, match=f'arm {arms[-1]} must load'):
        manager.compose(task_id, lab_task, node_id=node, release=wrong_launch['release_digest'])

    shadow = dict(model_args, mounts=[*model_args['mounts'],
                  dict(role='scratch', target='/models/' + files[0].name)])
    shadow_release = manager.release(task_id, launch=dict.fromkeys(arms, shadow), **release_options, **manifest_options)
    with pytest.raises(ValueError, match='must load the exact sealed pack'):
        manager.compose(task_id, lab_task, node_id=node, release=shadow_release['release_digest'])

    no_image = manager.release(task_id, launch=launch, **manifest_options)
    with pytest.raises(ValueError, match='needs a sealed OCI engine'):
        manager.compose(task_id, lab_task, node_id=node, release=no_image['release_digest'])
    all_stock = manager.draft_task(task_id, dict.fromkeys(arms, 'stock'), subjects)['lab_task']
    with pytest.raises(ValueError, match='must cite the candidate source'):
        manager.compose(task_id, all_stock, node_id=node, release=sealed['release_digest'])

    composed = manager.compose(task_id, lab_task, node_id=node, release=sealed['release_digest'])
    assert composed['release_digest'] == sealed['release_digest']
    request = manager.send(task_id, composed['package_id'], 'fixture')['request_id']
    agent = LabAgent(box, 'spark-lab', 'operator', 'spark-gb10')
    agent.accept(request, 'Inspect fixture blobs only')
    admission = agent.admit(request)
    assert admission['decision'] == 'admitted', admission['problems']
    assert admission['pack']['manifest_sha256'] == manifest_sha
    expected_members = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    view = Path(admission['pack']['view'])
    assert all(hashlib.sha256((view / name).read_bytes()).hexdigest() == sha
               for name, sha in expected_members.items())

    metrics = official['measurement']['metrics']
    from jiuwenswarm.factory.contract_v2 import request_ids
    report = dict(outcome='completed', summary='Synthetic measurements for the report schema only.',
                  checks=[dict(test_id=t['id'], check=t['check'], verdict='pass')
                          for t in lab_task['tests'] if 'check' in t],
                  results=[dict(test_id='measure', arm=arm, request=prompt, metric=metric,
                                unit=spec['unit'], samples=[1.0])
                           for arm in arms for prompt in request_ids(official) for metric, spec in metrics.items()],
                  sections={**dict.fromkeys(lab_task['deliverables']['sections'], 'fixture'),
                            muse_q2_pack.REPORT_SECTION: json.dumps(dict.fromkeys(arms, manifest_sha))})
    assert agent.check_report(request, report) == []
    assert any('missing Q2 result' in problem for problem in
               agent.check_report(request, dict(report, results=report['results'][:-1])))
    wrong = dict(report['sections'], q2_pack_manifests=json.dumps(dict.fromkeys(arms, '0' * 64)))
    assert any('each Q2 arm' in problem for problem in agent.check_report(request, dict(report, sections=wrong)))
    wrong_admission = dict(admission, pack=dict(admission['pack'], manifest_sha256='0' * 64))
    wrong_admission.pop('transfer')
    assert any('admission/pack/manifest_sha256' in problem for problem in
               agent.check_report(request, dict(report, admission=wrong_admission)))

    evidence = root / 'samples.json'
    evidence.write_text(json.dumps(report['results']))
    agent.report(request, report, files={'samples.json': evidence})
    recorded = manager.report(task_id, request)
    assert recorded['valid'] and recorded['report']['verdict'] == 'pass'
    assert recorded['report']['admitted_pack_manifest_sha256'] == manifest_sha
    record = store.read(task_id, recorded['evidence_id'])
    linked = recorded['report']['files'][0]
    muse_q2_pack.require_measurement(store, task, measurement, [record], evidence=linked)
    with pytest.raises(ValueError, match='exact cited attachment'):
        muse_q2_pack.require_measurement(store, task, measurement, [record], evidence=dict(linked, sha256='0' * 64))
    with pytest.raises(ValueError, match='accepted measurement predecessor'):
        manager.compose(task_id, lab_task, node_id='send_image', release=sealed['release_digest'])
    measurement['state'] = 'done'
    other_executable = EXECUTABLE + b'different'
    other_image = dict(image, oci_layout=str(oci_layout(root / 'other-oci', executable=other_executable)),
                       executable=dict(image['executable'], sha256=hashlib.sha256(other_executable).hexdigest()))
    replacement = manager.release(task_id, launch=launch, source_artifact=artifact_id, engine=other_image,
                                  **manifest_options)
    with pytest.raises(ValueError, match='exact engine admitted'):
        manager.compose(task_id, lab_task, node_id='send_image', release=replacement['release_digest'])
    delivery = manager.compose(task_id, lab_task, node_id='send_image', release=sealed['release_digest'])
    received = manager.send(task_id, delivery['package_id'], 'fixture-delivery')['request_id']
    agent.accept(received, 'Inspect the same fixture for delivery')
    assert agent.admit(received)['decision'] == 'admitted'
    agent.report(received, report)
    delivered = manager.report(task_id, received)
    assert delivered['valid'] and delivered['report']['admitted_pack_manifest_sha256'] == manifest_sha
    incomplete = manager.send(task_id, delivery['package_id'], 'incomplete-fixture')['request_id']
    agent.accept(incomplete, 'Inspect fixture blobs and report incomplete coverage')
    assert agent.admit(incomplete)['decision'] == 'admitted'
    body = agent.complete_report(incomplete, dict(report, results=report['results'][:-1]), [])
    box.post(incomplete, 'lab', 'report', body)
    rejected = manager.report(task_id, incomplete)
    assert not rejected['valid'] and rejected['report']['verdict'] == 'invalid'
    assert any('missing Q2 result' in problem for problem in rejected['problems'])
    corrupt = manager.send(task_id, delivery['package_id'], 'corrupt-cache-fixture')['request_id']
    member = agent.blob_store().path(manifest['files'][0]['sha256'])
    content = member.read_bytes()
    member.chmod(0o644)
    member.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    refused = agent.admit(corrupt)
    assert refused['decision'] == 'refused' and 'view' not in refused['pack']
    accepted['passed'] = False
    with pytest.raises(ValueError, match='accepted compiler check'):
        manager.compose(task_id, lab_task, node_id=node, release=sealed['release_digest'])
