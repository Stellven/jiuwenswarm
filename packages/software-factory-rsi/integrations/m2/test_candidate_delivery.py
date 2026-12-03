"""Offline native Factory, authenticated HTTP mailbox and Lab admission integration checks."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
import tarfile
import threading
import unittest
from unittest.mock import patch

if os.name != 'posix':
    raise unittest.SkipTest('The upstream Factory writers and Lab transfer use POSIX primitives')

from test_trace import M2Fixture
from candidate_delivery import execute
import private_build
import test_private_build as build_fixtures
from reproduction_bridge import BridgeError
from trace import trace_run
from jiuwenswarm.factory import release
from jiuwenswarm.factory.contract import CONTRACTS
from jiuwenswarm.factory.lab_agent import LabAgent, VERSION
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox, serve
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import PersistenceFailed, Store

PIN = dict(base_revision='1' * 40, result_revision='2' * 40, patch_sha256='3' * 64, target_arch='arm64')
EXE = '/opt/llamacpp/llama-server'
EXE_BYTES = b'\x7fELF test fixture'


def oci(root):
    layout = root / 'engine'
    blobs = layout / 'blobs' / 'sha256'
    blobs.mkdir(parents=True)

    def descriptor(data, media):
        sha = hashlib.sha256(data).hexdigest()
        (blobs / sha).write_bytes(data)
        return dict(digest='sha256:' + sha, size=len(data), mediaType='application/vnd.oci.' + media)

    tar = io.BytesIO()
    with tarfile.open(fileobj=tar, mode='w') as layer:
        entry = tarfile.TarInfo(EXE[1:])
        entry.mode, entry.size = 0o755, len(EXE_BYTES)
        layer.addfile(entry, io.BytesIO(EXE_BYTES))
    binary = descriptor(tar.getvalue(), 'image.layer.v1.tar')
    config = descriptor(json.dumps(dict(os='linux', architecture='arm64', config=dict(Entrypoint=[EXE]),
                                        rootfs=dict(type='layers', diff_ids=[binary['digest']]))).encode(),
                        'image.config.v1+json')
    manifest = descriptor(json.dumps(dict(schemaVersion=2, config=config, layers=[binary])).encode(),
                          'image.manifest.v1+json')
    (layout / 'index.json').write_text(json.dumps(dict(schemaVersion=2, manifests=[
        dict(manifest, platform=dict(os='linux', architecture='arm64'))])))
    (layout / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    return dict(oci_layout=str(layout), manifest_digest=manifest['digest'], config_digest=config['digest'],
                executable=EXE, entrypoint=[EXE], sha256=hashlib.sha256(EXE_BYTES).hexdigest(), size=len(EXE_BYTES))


class CandidateDeliveryTest(M2Fixture):
    def setUp(self):
        super().setUp()
        self.root = self.root.resolve()
        self.home = self.root / 'upstream'
        self.store = Store(self.home)
        self.addCleanup(self.store.close)
        contract = json.loads((CONTRACTS / 'star-deepseek-v2.json').read_bytes())
        contract.pop('extensions')
        contract['contract_id'] = 'candidate-screening-fixture'
        (self.home / 'contract.json').write_text(json.dumps(contract))
        self.store.create_task(dict(task_id='factory-run', objective='Candidate screening fixture',
                                    contract_id='contract.json'))
        manager = LabManager(self.store, Mailbox(self.root / 'fixture-mailbox'), route='mailbox')
        self.samples = self.root / 'samples.json'
        self.samples.write_bytes(b'[2,3]')
        pack = self.root / 'example.gguf'
        pack.write_bytes(b'GGUF' + bytes(512))
        prompt = self.root / 'prompt.txt'
        prompt.write_text('frozen workload bytes')
        source = manager.release('factory-run', pack_files=[pack], shard_parts=False, workload=[prompt],
            launch={'C3': dict(argv=['-m', '{pack}/example.gguf'], env={},
                               mounts=[dict(role='pack', target='/models', readonly=True)],
                               limits=dict(memory_bytes=16 << 30, swap_bytes=0))})
        task = dict(schema='factory.lab-task/1', lab_task_id='decode', purpose='Measure decode with a first-token guard',
                    contract=dict(id=contract['contract_id']), arms=dict(C3=dict(subject='candidate')),
                    subjects=dict(candidate=dict(kind='native_build', identity=dict(executable_sha256='a' * 64))),
                    tests=[dict(id='timing', arms=['C3'], measure=['decode_tokens_per_second', 'client_ttft_ms'], requests=['p512']),
                           dict(id='parity', arms=['C3'], check='gate_unset_parity')])
        package = manager.compose('factory-run', task, release=source['release_digest'])
        artifact = self.store.read_artifact('factory-run', package['artifact_id'])
        server = serve(self.root / 'remote', port=0, factory_token='fixture-factory-token',
                       lab_token='fixture-lab-token', log=None)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        url = f'http://127.0.0.1:{server.server_port}'
        env = patch.dict(os.environ, {'FACTORY_LAB_MANAGER_URL': url, 'FACTORY_LAB_TOKEN': 'fixture-factory-token',
                                     'FACTORY_LAB_MAILBOX': '', 'FACTORY_LAB_TOKEN_FILE': ''})
        env.start()
        self.addCleanup(env.stop)
        self.remote = RemoteMailbox(url, 'fixture-lab-token', cache=self.root / 'cache')
        origin = str(self.home)
        run_id = hashlib.sha256((origin + '\0factory-run').encode()).hexdigest()[:24]
        target = dict(factory_home=str(self.home), origin_home=origin, run_id=run_id,
                      task_id='factory-run', source_run_id='7' * 24, package_id=package['package_id'],
                      package_sha256=artifact['sha256'], contract_sha256=package['contract_sha256'],
                      release_digest=source['release_digest'], arm='C3', metric='decode_tokens_per_second', test_id='timing',
                      request='p512', mandatory_checks=[dict(test_id='parity', check='gate_unset_parity')],
                      guards=[dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                                   unit='ms', aggregation='median', maximum=10)],
                      spark_time_h=0.25, endpoint_sha256=hashlib.sha256(url.encode()).hexdigest())
        self.private = self.root / 'private'
        root = self.root / 'build'
        build = dict(PIN, artifact_root=str(root), status='succeeded', source_revision='4' * 40,
                     runtime_manifest_digest='sha256:' + '5' * 64, engine=oci(root))
        self.build_receipt = root / 'build-receipt.json'
        self.build_receipt.write_text(json.dumps(build))
        self.input = dict(factory_home=str(self.private), target=target, identity=PIN, build=build,
                          expected_lab=dict(name='approved-spark', kind='operator', version=VERSION),
                          lab_profile='spark-gb10',
                          hardware_ref=dict(id='test-spark', sha256='6' * 64),
                          environment_ref=dict(id='test-env', sha256='7' * 64),
                          deadline=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat().replace('+00:00', 'Z'),
                          spark_time_h=0.25, idem_key='candidate-fixture')

    def deliver(self, operation, **overrides):
        return execute(dict(self.input, operation=operation, **overrides))

    def finish(self, request_id, *, kind='operator', tamper=False):
        lab = LabAgent(self.remote, 'approved-spark', kind, 'spark-gb10', cache=self.root / 'admitted-blobs')
        lab.accept(request_id)
        receipt = lab.admit(request_id)
        self.assertEqual(receipt['decision'], 'admitted')
        self.assertEqual(receipt['executable_sha256'], self.input['build']['engine']['sha256'])
        report = dict(outcome='completed', summary='Fixture report for admitted engine',
                      results=[dict(test_id='timing', arm='C3', request='p512', metric='decode_tokens_per_second',
                                    unit='tokens/s', samples=[15, 16]),
                               dict(test_id='timing', arm='C3', request='p512', metric='client_ttft_ms',
                                    unit='ms', samples=[2, 3])],
                      checks=[dict(test_id='parity', arm='C3', check='gate_unset_parity', verdict='pass')])
        if tamper:
            body = lab.complete_report(request_id, report, [])
            body['admission']['executable_sha256'] = '0' * 64
            self.remote.post(request_id, 'lab', 'report', body)
        else:
            lab.report(request_id, report, {'samples': self.samples})

    def test_separate_factory_sends_exact_engine_and_ingests_one_report(self):
        upstream = {path.name: path.read_bytes() for path in self.home.glob('factory.sqlite*')}
        preflight = {key: self.input[key] for key in ('factory_home', 'target', 'expected_lab', 'lab_profile',
                                                     'hardware_ref', 'environment_ref')}
        self.assertEqual(execute(dict(preflight, operation='preflight'))['state'], 'ready')
        wrong_target = dict(preflight['target'], endpoint_sha256='8' * 64)
        with self.assertRaisesRegex(BridgeError, 'endpoint differs'):
            execute(dict(preflight, target=wrong_target, operation='preflight'))
        self.assertEqual(self.deliver('verify')['state'], 'verified')
        self.assertEqual(self.deliver('lookup')['state'], 'not_found')
        self.assertFalse(self.private.exists())
        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(self.deliver, 'submit')
            second = workers.submit(self.deliver, 'submit')
            a, b = first.result(), second.result()
        self.assertEqual(a, b)
        rid = a['request_id']
        self.assertEqual(a['state'], 'requested')
        self.assertEqual(self.remote.requests(), [rid])
        package = self.remote.package(rid)
        self.assertEqual(release.digest_of(package['release']['document']), a['release_digest'])
        self.assertNotEqual(a['release_digest'], self.input['target']['release_digest'])
        self.finish(rid)
        with patch.object(RemoteMailbox, 'file_path', side_effect=RemoteError('test attachment unavailable')):
            with self.assertRaises(RemoteError):
                self.deliver('lookup')
        finished = self.deliver('lookup')
        self.assertEqual(finished, self.deliver('lookup'))
        self.assertTrue(finished['report']['valid'])
        self.assertEqual(finished['report']['admitted_executable_sha256'], a['executable_sha256'])
        self.assertEqual(finished['report']['verdict'], 'pass')
        native = trace_run(self.private, a['run_id'], verify_files=True)['requests'][0]
        self.assertEqual(native['request_id'], rid)
        self.assertEqual(native['report']['artifact']['sha256'], finished['report']['artifact']['sha256'])
        self.assertEqual(upstream, {path.name: path.read_bytes() for path in self.home.glob('factory.sqlite*')})

    def test_real_private_build_receipt_reaches_native_lab_report(self):
        repository = build_fixtures.PrivateBuildTests.repository
        factory, base = repository(self, 'factory-checkout', {private_build.RECIPE: b'baseline\n'})
        source, source_revision = repository(self, 'engine-checkout', {'CMakeLists.txt': b'engine source\n'})
        patch_file = build_fixtures.PrivateBuildTests.diff(self, factory, private_build.RECIPE, b'candidate\n')
        layout, runtime_digest = build_fixtures.runtime_layout(self.root)
        attempt = self.root / 'private-build'
        attempt.mkdir(mode=0o700)
        executable = build_fixtures.elf('candidate executable')
        output = build_fixtures.archive(self.root, 'compiler-output.tar',
            {'./llama-server': executable, './libggml.so.1': build_fixtures.elf('candidate library')})
        patch_sha = hashlib.sha256(patch_file.read_bytes()).hexdigest()
        params = dict(factory_checkout=str(factory), base_revision=base, source_checkout=str(source),
                      source_revision=source_revision, patch=str(patch_file), allowed_paths=[private_build.RECIPE],
                      patch_sha256=patch_sha, target_arch='arm64', runtime_oci_layout=str(layout),
                      runtime_manifest_digest=runtime_digest, attempt_root=str(attempt), build_image='sha256:' + 'c' * 64,
                      deadline=self.input['deadline'], timeout_s=60)

        def compiler(data, checkout, engine, attempt_root, pin):
            self.assertEqual((checkout / private_build.RECIPE).read_bytes(), b'candidate\n')
            self.assertEqual(build_fixtures.git(checkout, 'rev-parse', 'HEAD^').decode(), base)
            self.assertEqual(build_fixtures.git(engine, 'rev-parse', 'HEAD').decode(), source_revision)
            self.assertEqual(pin, source_revision)
            self.assertEqual(attempt_root, attempt)
            return output, {'cgroup': '/fixture', 'memory_limit_bytes': private_build.MEMORY_BYTES}

        with patch.object(private_build, 'run_container', side_effect=compiler) as fixture_compiler:
            receipt = private_build.run_private_build(params)
        fixture_compiler.assert_called_once()
        self.assertEqual(json.loads((attempt / 'build-receipt.json').read_bytes()), receipt)
        identity = dict(base_revision=base, result_revision=receipt['result_revision'],
                        patch_sha256=patch_sha, target_arch='arm64')
        self.input.update(build=receipt, identity=identity)

        submitted = self.deliver('submit')
        request_id = submitted['request_id']
        self.assertEqual(submitted['state'], 'requested')
        package = self.remote.package(request_id)
        engine = package['release']['document']['engine']
        self.assertEqual(engine['manifest']['digest'], receipt['engine']['manifest_digest'])
        self.assertEqual(engine['config']['digest'], receipt['engine']['config_digest'])
        self.assertEqual(engine['executable']['sha256'], hashlib.sha256(executable).hexdigest())
        self.finish(request_id)
        reported = self.deliver('lookup')
        self.assertTrue(reported['report']['valid'])
        self.assertEqual({row['metric'] for row in reported['report']['results']},
                         {'decode_tokens_per_second', 'client_ttft_ms'})
        self.assertEqual(reported['report']['admitted_image']['manifest_digest'], engine['manifest']['digest'])
        self.assertEqual(reported['report']['admitted_executable_sha256'], engine['executable']['sha256'])
        native = trace_run(self.private, submitted['run_id'], verify_files=True)['requests'][0]
        self.assertEqual(native['report']['artifact']['sha256'], reported['report']['artifact']['sha256'])

    def test_lost_post_or_receipt_reuses_native_request(self):
        post = RemoteMailbox.post

        def lose_reply(mailbox, request_id, sender, kind, body=None, files=()):
            post(mailbox, request_id, sender, kind, body, files)
            raise RemoteError('test lost the successful POST response')

        with patch.object(RemoteMailbox, 'post', lose_reply):
            first = self.deliver('submit')
        self.assertEqual(self.deliver('lookup')['request_id'], first['request_id'])
        deferred = self.deliver('submit', idem_key='interrupted')
        self.assertEqual(deferred['state'], 'deferred_busy')
        self.assertEqual(self.deliver('lookup', idem_key='interrupted')['state'], 'not_found')
        LabAgent(self.remote).reject(first['request_id'], 'Done with transport fixture')
        with patch.object(LabManager, '_observation', side_effect=PersistenceFailed('test interrupted the local receipt')):
            with self.assertRaises(PersistenceFailed):
                self.deliver('submit', idem_key='interrupted')
        recovered = self.deliver('lookup', idem_key='interrupted')
        self.assertEqual(recovered['state'], 'requested')
        self.assertEqual([m['type'] for m in self.remote.thread(recovered['request_id'])['messages']], ['request'])
        with self.assertRaisesRegex(BridgeError, 'bound to another candidate'):
            self.deliver('lookup', idem_key='interrupted', expected_lab=dict(name='another-lab', kind='operator'))

    def test_invalid_admission_and_wrong_lab_are_rejected(self):
        first = self.deliver('submit')
        self.finish(first['request_id'], tamper=True)
        self.assertFalse(self.deliver('lookup')['report']['native_valid'])
        other = self.deliver('submit', idem_key='wrong-lab')
        self.finish(other['request_id'], kind='external')
        result = self.deliver('lookup', idem_key='wrong-lab')['report']
        self.assertTrue(result['native_valid'])
        self.assertFalse(result['valid'])

    def test_changed_executable_digest_cannot_publish_and_scheduler_is_never_writable(self):
        build = deepcopy(self.input['build'])
        build['engine']['sha256'] = 'f' * 64
        self.build_receipt.write_text(json.dumps(build))
        with self.assertRaisesRegex(BridgeError, 'measured PC executable'):
            self.deliver('submit', build=build)
        self.assertEqual(self.remote.requests(), [])
        with self.assertRaisesRegex(BridgeError, 'separate private Factory home'):
            self.deliver('submit', factory_home=str(self.home))
        with self.assertRaisesRegex(BridgeError, 'deadline'):
            self.deliver('submit', idem_key='expired', deadline='2020-01-01T00:00:00Z')
        self.assertEqual(self.remote.requests(), [])


if __name__ == '__main__':
    unittest.main()
