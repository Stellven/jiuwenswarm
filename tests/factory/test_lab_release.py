"""One release per delivery: digest-addressed blobs, negotiated transfer, admission before launch."""
import hashlib
import io
import json
from pathlib import Path
import sys
import tarfile
import threading

import pytest

from jiuwenswarm.factory import lab_build, lab_http, release
from jiuwenswarm.factory.blobstore import BlobError, BlobStore, safe_relative
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError
from jiuwenswarm.factory.lab_manager import LabManager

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


def oci_layout(root, executable=EXECUTABLE, arch='arm64'):
    """A one-layer OCI image layout holding /opt/llamacpp/llama-server."""
    if (root / 'index.json').is_file():
        return root  # an image is built once; gzip stamps the time, so a rebuild would be other bytes
    blobs = root / 'blobs' / 'sha256'
    blobs.mkdir(parents=True, exist_ok=True)

    def put(data):
        sha = hashlib.sha256(data).hexdigest()
        (blobs / sha).write_bytes(data)
        return 'sha256:' + sha, len(data)

    layer = io.BytesIO()
    with tarfile.open(fileobj=layer, mode='w:gz') as tar:
        info = tarfile.TarInfo('opt/llamacpp/llama-server')
        info.size = len(executable)
        tar.addfile(info, io.BytesIO(executable))
    layer_digest, layer_size = put(layer.getvalue())
    config = json.dumps(dict(architecture=arch, os='linux', config=dict(Entrypoint=['/opt/llamacpp/llama-server']),
                             rootfs=dict(type='layers', diff_ids=['sha256:' + '0' * 64]))).encode()
    config_digest, config_size = put(config)
    manifest = json.dumps(dict(schemaVersion=2, mediaType='application/vnd.oci.image.manifest.v1+json',
                               config=dict(mediaType='application/vnd.oci.image.config.v1+json', digest=config_digest, size=config_size),
                               layers=[dict(mediaType='application/vnd.oci.image.layer.v1.tar+gzip', digest=layer_digest,
                                            size=layer_size)])).encode()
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
