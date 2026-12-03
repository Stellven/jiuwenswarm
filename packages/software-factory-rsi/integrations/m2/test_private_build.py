"""Focused private build checks with local Git and temporary kernel/OCI records."""

import hashlib
from io import BytesIO
import json
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import private_build as build


def git(repo, *arguments):
    return subprocess.check_output(['git', '-C', str(repo), *arguments]).strip()


def elf(name):
    content = bytearray(64)
    content[:7] = b'\x7fELF\x02\x01\x01'
    struct.pack_into('<HH', content, 16, 3, 183)
    return bytes(content) + name.encode()


def archive(root, name, files):
    target = root / name
    with tarfile.open(target, 'w') as output:
        for member_name, value in files.items():
            member = tarfile.TarInfo(member_name)
            if value is None:
                member.type, member.linkname = tarfile.SYMTYPE, '/etc/passwd'
                output.addfile(member)
            else:
                member.mode, member.size = 0o755, len(value)
                output.addfile(member, BytesIO(value))
    return target


def runtime_layout(root):
    layout = root / 'runtime'
    blobs = layout / 'blobs' / 'sha256'
    blobs.mkdir(parents=True)
    base_layer = archive(root, 'base.tar', {'opt/base/libcudart.so': b'toolkit'})
    layer = build.copy_blob(base_layer, blobs, 'application/vnd.oci.image.layer.v1.tar')
    config_file = root / 'base-config.json'
    build.write_json(config_file, dict(os='linux', architecture='arm64',
                                       config=dict(Env=['LD_LIBRARY_PATH=/cuda'], Entrypoint=['/base']),
                                       rootfs=dict(type='layers', diff_ids=[layer['digest']])))
    config = build.copy_blob(config_file, blobs, build.OCI_CONFIG)
    manifest_file = root / 'base-manifest.json'
    build.write_json(manifest_file, dict(schemaVersion=2, config=config, layers=[layer]))
    manifest = build.copy_blob(manifest_file, blobs, build.OCI_MANIFEST)
    build.write_json(layout / 'index.json', dict(schemaVersion=2, manifests=[manifest]))
    build.write_json(layout / 'oci-layout', dict(imageLayoutVersion='1.0.0'))
    return layout, manifest['digest']


class PrivateBuildTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def repository(self, name, files):
        repo = self.root / name
        repo.mkdir()
        git(repo, 'init', '-q')
        git(repo, 'config', 'user.name', 'Test')
        git(repo, 'config', 'user.email', 'test@localhost')
        git(repo, 'config', 'core.autocrlf', 'false')
        for name, contents in files.items():
            path = repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(contents)
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'base')
        return repo, git(repo, 'rev-parse', 'HEAD').decode()

    def diff(self, repo, name, contents):
        (repo / name).write_bytes(contents)
        patch_path = self.root / 'candidate.patch'
        patch_path.write_bytes(git(repo, 'diff', '--', name) + b'\n')
        return patch_path

    def test_build_binds_private_candidate_and_measured_oci_on_retry(self):
        factory, base = self.repository('factory', {build.RECIPE: b'baseline\n'})
        source, source_revision = self.repository('engine', {'CMakeLists.txt': b'engine source\n'})
        patch_file = self.diff(factory, build.RECIPE, b'candidate\n')
        (factory / build.RECIPE).write_bytes(b'unrelated committed change\n')
        git(factory, 'commit', '-qam', 'newer Factory HEAD')
        (factory / build.RECIPE).write_bytes(b'other uncommitted work\n')
        layout, runtime_digest = runtime_layout(self.root)
        attempts = self.root / 'attempts'
        attempts.mkdir(mode=0o700)
        candidate_app = archive(self.root, 'app.tar',
                                {'./llama-server': elf('server'), './libggml.so.1': elf('library')})
        params = dict(factory_checkout=str(factory), base_revision=base, source_checkout=str(source),
                      source_revision=source_revision, patch=str(patch_file), allowed_paths=[build.RECIPE],
                      patch_sha256=hashlib.sha256(patch_file.read_bytes()).hexdigest(), target_arch='arm64',
                      runtime_oci_layout=str(layout), runtime_manifest_digest=runtime_digest,
                      attempt_root=str(attempts), build_image='sha256:' + 'c' * 64,
                      deadline='2070-01-01T00:00:00Z', timeout_s=60)

        def compiler(data, checkout, engine, attempt, pin):
            self.assertEqual((checkout / build.RECIPE).read_bytes(), b'candidate\n')
            self.assertEqual((engine / 'CMakeLists.txt').read_bytes(), b'engine source\n')
            self.assertEqual(git(engine, 'rev-parse', 'HEAD').decode(), pin)
            self.assertEqual(git(checkout, 'rev-parse', 'HEAD^').decode(), base)
            self.assertEqual(git(checkout, 'status', '--porcelain'), b'')
            self.assertTrue((attempt / 'factory-home').is_dir())
            self.assertFalse((checkout / '.git' / 'objects' / 'info' / 'alternates').exists())
            return candidate_app, dict(cgroup='/rsi', memory_limit_bytes=build.MEMORY_BYTES)

        with patch.object(build, 'run_container', side_effect=compiler) as builder:
            first, retried = build.run_private_build(params), build.run_private_build(params)
            self.assertEqual(builder.call_count, 1)
            with self.assertRaisesRegex(build.BuildError, 'different reviewed inputs'):
                build.run_private_build(dict(params, timeout_s=61))
        self.assertEqual(first, retried)
        self.assertEqual(first['status'], 'succeeded')
        self.assertEqual((factory / build.RECIPE).read_bytes(), b'other uncommitted work\n')
        self.assertEqual(first['engine']['sha256'], hashlib.sha256(elf('server')).hexdigest())
        self.assertEqual(first['engine']['size'], len(elf('server')))
        manifest, config = build.validate_runtime(Path(first['engine']['oci_layout']), first['engine']['manifest_digest'])
        self.assertEqual(len(manifest['layers']), 2)
        self.assertEqual(config['config']['Entrypoint'], [build.EXECUTABLE])
        self.assertIn('LD_LIBRARY_PATH=/opt/llamacpp:/cuda:/usr/local/cuda/lib64', config['config']['Env'])
        top_layer = build.checked_blob(Path(first['engine']['oci_layout']), manifest['layers'][-1])
        with tarfile.open(top_layer) as result:
            self.assertEqual(result.extractfile(build.EXECUTABLE.lstrip('/')).read(), elf('server'))
        top_layer.write_bytes(b'corrupt')
        with patch.object(build, 'run_container') as builder:
            with self.assertRaisesRegex(build.BuildUncertain, 'Unable to verify'):
                build.run_private_build(params)
            builder.assert_not_called()

    def test_unfinished_claim_cannot_launch_a_second_compiler(self):
        identity = dict(base_revision='a' * 40, source_revision='b' * 40)
        self.assertTrue(build.claim_attempt(self.root, identity))
        self.assertFalse(build.claim_attempt(self.root, identity))
        with self.assertRaisesRegex(build.BuildUncertain, 'without a committed receipt'):
            build.replay_receipt(self.root, identity)

    def test_lookup_recovers_after_deadline_without_writing_or_building(self):
        factory, base = self.repository('factory', {build.RECIPE: b'baseline\n'})
        source, source_revision = self.repository('engine', {'CMakeLists.txt': b'engine source\n'})
        patch_file = self.diff(factory, build.RECIPE, b'candidate\n')
        layout, runtime_digest = runtime_layout(self.root)
        attempt = self.root / 'attempt'
        attempt.mkdir(mode=0o700)
        params = dict(factory_checkout=str(factory), base_revision=base, source_checkout=str(source),
                      source_revision=source_revision, patch=str(patch_file), allowed_paths=[build.RECIPE],
                      patch_sha256=hashlib.sha256(patch_file.read_bytes()).hexdigest(), target_arch='arm64',
                      runtime_oci_layout=str(layout), runtime_manifest_digest=runtime_digest,
                      attempt_root=str(attempt), build_image='sha256:' + 'c' * 64,
                      deadline='2001-01-01T00:00:00Z', timeout_s=60)

        def lookup(inputs):
            process = subprocess.run([sys.executable, '-I', '-B', build.__file__], capture_output=True, check=True,
                                     input=json.dumps(dict(inputs, operation='lookup')), text=True)
            return json.loads(process.stdout)

        self.assertEqual(lookup(params), {'status': 'not_found'})
        self.assertFalse(any(attempt.iterdir()))
        missing = self.root / 'missing-attempt'
        self.assertEqual(lookup(dict(params, attempt_root=str(missing))), {'status': 'not_found'})
        self.assertFalse(missing.exists())
        app = archive(self.root, 'app.tar', {'llama-server': elf('server')})
        with patch.object(build, 'run_container', return_value=(app, {'cgroup': '/rsi'})):
            with patch.object(build.time, 'time', return_value=build.build_deadline(params) - 60):
                receipt = build.run_private_build(params)
        before = {path: path.stat().st_mtime_ns for path in attempt.rglob('*')}
        self.assertEqual(lookup(params), receipt)
        self.assertEqual({path: path.stat().st_mtime_ns for path in attempt.rglob('*')}, before)

    def test_preflight_checks_pins_without_reading_runtime_layer_contents(self):
        factory, base = self.repository('factory', {build.RECIPE: b'baseline\n'})
        source, source_revision = self.repository('engine', {'CMakeLists.txt': b'engine source\n'})
        layout, runtime_digest = runtime_layout(self.root)
        manifest, _ = build.validate_runtime(layout, runtime_digest)
        layer = layout / 'blobs' / 'sha256' / manifest['layers'][0]['digest'][7:]
        layer.write_bytes(b'\0' * layer.stat().st_size)
        inputs = dict(factory_checkout=str(factory), base_revision=base, source_checkout=str(source),
                      source_revision=source_revision, target_arch='arm64', runtime_oci_layout=str(layout),
                      runtime_manifest_digest=runtime_digest)
        existing = set(self.root.rglob('*'))
        with patch.object(build, 'approved_daemon', return_value=('toolchain', {'cgroup': '/rsi'})):
            result = build.preflight(inputs)
            self.assertEqual(result['status'], 'ready')
            self.assertEqual(result['resources'], {'cgroup': '/rsi'})
            self.assertEqual(set(self.root.rglob('*')), existing)
            with self.assertRaisesRegex(build.BuildError, 'not a commit|exited'):
                build.preflight(dict(inputs, source_revision='0' * 40))
        with self.assertRaisesRegex(build.BuildError, 'blob content differs'):
            build.validate_runtime(layout, runtime_digest)

    def test_scope_and_patch_shape_are_checked_before_candidate_commits(self):
        repo, base = self.repository('original', {build.RECIPE: b'baseline\n', 'README.md': b'safe\n'})
        forbidden = self.diff(repo, 'README.md', b'unapproved\n')
        private, home, template = (self.root / name for name in ('private', 'home', 'template'))
        home.mkdir()
        template.mkdir()
        env = build.git_environment(home)
        build.private_checkout(repo, base, private, env, template)
        with self.assertRaisesRegex(build.BuildError, 'unapproved'):
            build.apply_reviewed_patch(private, base, forbidden, [build.RECIPE], env)
        self.assertEqual(git(private, 'rev-parse', 'HEAD').decode(), base)
        self.assertEqual(git(private, 'status', '--porcelain'), b'')
        (repo / build.RECIPE).unlink()
        forbidden.write_bytes(git(repo, 'diff', '--', build.RECIPE) + b'\n')
        with self.assertRaisesRegex(build.BuildError, 'in-place'):
            build.apply_reviewed_patch(private, base, forbidden, [build.RECIPE], env)

    def test_only_the_shared_kernel_ancestor_can_prove_the_resource_cap(self):
        proc, hierarchy = self.root / 'proc', self.root / 'cgroup'
        (proc / 'self').mkdir(parents=True)
        (proc / 'self' / 'mountinfo').write_text(f'123 1 0:1 / {hierarchy} rw - cgroup2 cgroup rw\n')
        for pid, group in ((100, 'rsi/worker'), (200, 'rsi/daemon'), (300, 'rsi/container')):
            (proc / str(pid)).mkdir()
            (proc / str(pid) / 'cgroup').write_text(f'0::/{group}\n')
            leaf = hierarchy / group
            leaf.mkdir(parents=True)
            (leaf / 'cgroup.procs').write_text(f'{pid}\n')
        rsi = hierarchy / 'rsi'
        (rsi / 'cpu.max').write_text('1400000 100000\n')
        (rsi / 'memory.max').write_text('32000000000\n')
        self.assertEqual(build.capped_ancestor((100, 200, 300), proc, hierarchy)['cgroup'], '/rsi')
        (rsi / 'memory.max').write_text('34359738368\n')
        with self.assertRaisesRegex(build.BuildError, '32000000000'):
            build.capped_ancestor((100, 200, 300), proc, hierarchy)
        (rsi / 'memory.max').write_text('32000000000\n')
        (proc / '300' / 'cgroup').write_text('0::/shared\n')
        (hierarchy / 'shared').mkdir()
        (hierarchy / 'shared' / 'cgroup.procs').write_text('300\n')
        with self.assertRaisesRegex(build.BuildError, 'must share'):
            build.capped_ancestor((100, 200, 300), proc, hierarchy)

    def test_compiler_payload_rejects_link_paths_and_wrong_architecture(self):
        scenarios = [('link', {'llama-server': None}, 'regular files'),
                     ('path', {'../llama-server': elf('server')}, 'Unexpected path'),
                     ('arch', {'llama-server': b'fake'}, 'arm64 ELF')]
        for name, files, error in scenarios:
            with self.subTest(name=name):
                candidate = archive(self.root, name + '.tar', files)
                with self.assertRaisesRegex(build.BuildError, error):
                    build.compiler_payload(candidate, self.root / (name + '-layer.tar'))


if __name__ == '__main__':
    unittest.main()
