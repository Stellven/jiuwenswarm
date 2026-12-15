"""Identity and admission for a separately configured, existing Tailnet Cockpit."""
from __future__ import annotations

import argparse
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time

from ..contract import atomic_json
from .contract import DIGEST, MODEL, SHA, GateError, matches, read_object, workload

ROOT = Path(__file__).resolve().parents[3]
FRONTEND = Path('jiuwenswarm/channels/web/frontend')
LOCKFILE = FRONTEND / 'package-lock.json'
MANIFEST_SCHEMA = 'factory.bluezone-deployment/2'
BUILD_SCHEMA = 'factory.bluezone-frontend-build/1'
PIN_FIELDS = ('executor_sha', 'source_tree', 'frontend_sha256', 'frontend_build')
INSTALL_COMMAND = ('npm', 'ci', '--offline', '--include=dev', '--no-audit', '--no-fund')
BUILD_COMMAND = ('npm', 'run', 'build')
TOOL_VERSION = re.compile(r'v?[0-9]+\.[0-9]+\.[0-9]+(?:[-+][0-9A-Za-z.+-]+)?')


def sha256_file(path):
    with path.open('rb') as source:
        return hashlib.file_digest(source, 'sha256').hexdigest()


def _git(root, *args, env=None):
    return subprocess.check_output(
        ['git', '-C', str(root), *args], stderr=subprocess.DEVNULL, timeout=60, text=True, env=env,
    ).strip()


def _source_identity(root, *, env=None):
    commit, tree = _git(root, 'rev-parse', 'HEAD', 'HEAD^{tree}', env=env).splitlines()
    if (not matches(SHA, commit) or not matches(SHA, tree)
            or _git(root, 'status', '--porcelain', '--untracked-files=normal', env=env)):
        raise ValueError('Release Cockpit requires a clean, immutable source checkout')
    return {'executor_sha': commit, 'source_tree': tree}


def _frontend_digest(dist):
    if not stat.S_ISDIR(dist.lstat().st_mode) or not stat.S_ISREG((dist / 'index.html').lstat().st_mode):
        raise ValueError('Release Cockpit requires a built SPA')
    digest = hashlib.sha256()
    for path in sorted(dist.rglob('*')):
        mode = path.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        if not stat.S_ISREG(mode):
            raise ValueError('Release Cockpit build must contain regular files')
        digest.update(path.relative_to(dist).as_posix().encode() + b'\0')
        digest.update(bytes.fromhex(sha256_file(path)))
    return digest.hexdigest()


def valid_frontend_build(identity, lock_sha256):
    expected_source = {key: identity.get(key) for key in ('executor_sha', 'source_tree')}
    receipt = identity.get('frontend_build')
    return (
        isinstance(receipt, dict)
        and all(matches(SHA, value) for value in expected_source.values())
        and matches(DIGEST, identity.get('frontend_sha256'))
        and matches(DIGEST, lock_sha256)
        and matches(TOOL_VERSION, receipt.get('node_version'))
        and matches(TOOL_VERSION, receipt.get('npm_version'))
        and receipt == {
            'schema': BUILD_SCHEMA,
            'approved_sha': expected_source['executor_sha'],
            'source_before': expected_source,
            'source_after': expected_source,
            'package_lock_sha256': lock_sha256,
            'frontend_sha256': identity['frontend_sha256'],
            'node_version': receipt['node_version'],
            'npm_version': receipt['npm_version'],
            'install_command': list(INSTALL_COMMAND),
            'build_command': list(BUILD_COMMAND),
        }
    )


def deployment_pin(identity):
    receipt = identity.get('frontend_build')
    if not isinstance(receipt, dict) or not valid_frontend_build(identity, receipt.get('package_lock_sha256')):
        raise ValueError('invalid deployment pin')
    return {key: identity[key] for key in PIN_FIELDS}


def deployment(dist=None):
    try:
        path = Path(os.environ['FACTORY_BLUEZONE_RELEASE_MANIFEST'])
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError('Release manifest must be a regular file')
        manifest = read_object(path)
        if manifest.get('schema') != MANIFEST_SCHEMA or manifest.get('dist') != 'dist':
            raise ValueError('Release manifest schema or frontend location is invalid')
        deployed_dist = path.parent.resolve(strict=True) / 'dist'
        if dist is not None and deployed_dist != dist.resolve(strict=True):
            raise ValueError('Cockpit serves a different frontend directory')
        actual = {**_source_identity(ROOT), 'frontend_sha256': _frontend_digest(deployed_dist)}
        identity = manifest['identity']
        if (not isinstance(identity, dict)
                or identity != {**actual, 'frontend_build': identity.get('frontend_build')}
                or not valid_frontend_build(identity, sha256_file(ROOT / LOCKFILE))):
            raise ValueError('Deployed source, frontend or build provenance differs from the manifest')
        return identity
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        raise GateError('pending', 'deployment_unverified') from None


def verify_model(path):
    try:
        if path.name != MODEL['filename'] or path.stat().st_size != MODEL['size']:
            raise GateError('failed', 'model_identity_mismatch')
        if sha256_file(path) != MODEL['sha256']:
            raise GateError('failed', 'model_digest_mismatch')
    except OSError:
        raise GateError('pending', 'model_pin_unavailable') from None


def release_model():
    configured = os.environ.get('FACTORY_BLUEZONE_RELEASE_MODEL')
    if not configured or not Path(configured).is_file():
        raise GateError('pending', 'model_pin_unavailable')
    path = Path(configured).resolve()
    verify_model(path)
    return path


def check_window(sha, *, cover_budget=True):
    try:
        window = read_object(Path(os.environ['FACTORY_BLUEZONE_RELEASE_WINDOW']))
        start, end = window['starts_at'], window['expires_at']
        timeout = int(os.environ.get('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '28800'))
        now = time.time()
        reserve = timeout + 60 if cover_budget else 0
        if (window.get('m2_sha') != sha or type(start) is not int or type(end) is not int
                or not 0 < timeout <= 28800 or not start <= now <= end - reserve):
            raise ValueError('No cleared window covering the execution budget')
    except (KeyError, TypeError, ValueError, OSError):
        raise GateError('pending', 'gpu_clearance_required') from None


def admission(sha, dist=None):
    identity = deployment(dist)
    if identity['executor_sha'] != sha:
        raise GateError('pending', 'deployment_sha_mismatch')
    check_window(sha)
    release_model()
    return {**identity, **workload(), 'm2_sha': sha}


def build_and_seal(approved_sha, output, npm_cache):
    if not matches(SHA, approved_sha):
        raise ValueError('Supply the full approved 40-character M2 commit SHA')
    source = _source_identity(ROOT)
    if source['executor_sha'] != approved_sha:
        raise ValueError('Source checkout HEAD differs from the approved SHA')
    if os.path.lexists(ROOT / FRONTEND / 'dist'):
        raise ValueError('Source checkout already contains frontend dist; use a fresh checkout')

    output = output.parent.resolve(strict=True) / output.name
    if output.is_relative_to(ROOT):
        raise ValueError('Choose a new release directory outside the source checkout')
    output.mkdir(mode=0o700)
    with tempfile.TemporaryDirectory(prefix='.build-', dir=output) as temporary:
        scratch = Path(temporary)
        home = scratch / 'home'
        home.mkdir()
        env = {
            'PATH': os.environ['PATH'],
            'HOME': str(home),
            'TMPDIR': str(scratch),
            'LC_ALL': 'C.UTF-8',
            'TZ': 'UTC',
            'GIT_CONFIG_NOSYSTEM': '1',
            'npm_config_cache': str(npm_cache.resolve()),
            'npm_config_offline': 'true',
            'npm_config_globalconfig': str(scratch / 'global.npmrc'),
            'npm_config_userconfig': str(home / '.npmrc'),
        }
        checkout = scratch / 'source'
        subprocess.run(['git', 'clone', '--shared', '--no-checkout', '--', str(ROOT), str(checkout)],
                       check=True, env=env)
        _git(checkout, 'checkout', '--detach', approved_sha, env=env)
        before = _source_identity(checkout, env=env)
        if before != source:
            raise ValueError('Build checkout differs from the approved source')

        frontend = checkout / FRONTEND
        dist = frontend / 'dist'
        if os.path.lexists(dist):
            raise ValueError('Approved frontend source already contains dist')
        lock_sha256 = sha256_file(checkout / LOCKFILE)
        node = subprocess.check_output(['node', '--version'], cwd=frontend, env=env, text=True).strip()
        npm = subprocess.check_output(['npm', '--version'], cwd=frontend, env=env, text=True).strip()
        subprocess.run(INSTALL_COMMAND, cwd=frontend, env=env, check=True)
        dist.mkdir()
        subprocess.run(BUILD_COMMAND, cwd=frontend, env=env, check=True)
        after = _source_identity(checkout, env=env)
        if after != before or sha256_file(checkout / LOCKFILE) != lock_sha256:
            raise ValueError('Build modified the approved source or lockfile')

        frontend_sha256 = _frontend_digest(dist)
        identity = {
            **after,
            'frontend_sha256': frontend_sha256,
            'frontend_build': {
                'schema': BUILD_SCHEMA,
                'approved_sha': approved_sha,
                'source_before': before,
                'source_after': after,
                'package_lock_sha256': lock_sha256,
                'frontend_sha256': frontend_sha256,
                'node_version': node,
                'npm_version': npm,
                'install_command': list(INSTALL_COMMAND),
                'build_command': list(BUILD_COMMAND),
            },
        }
        if not valid_frontend_build(identity, lock_sha256):
            raise ValueError('Frontend build provenance is incomplete')
        dist.rename(output / 'dist')

    if _source_identity(ROOT) != source or sha256_file(ROOT / LOCKFILE) != lock_sha256:
        raise ValueError('Source checkout changed during the release build')
    manifest = output / 'manifest.json'
    atomic_json(manifest, {'schema': MANIFEST_SCHEMA, 'dist': 'dist', 'identity': identity})
    return manifest


def main():
    parser = argparse.ArgumentParser(description='Build and seal Cockpit from a clean, approved M2 checkout')
    parser.add_argument('--sha', required=True, help='Full caller-approved M2 commit SHA')
    parser.add_argument('--output', required=True, type=Path, help='New release directory outside the checkout')
    parser.add_argument('--npm-cache', type=Path, default=Path.home() / '.npm', help='Populated offline npm cache')
    args = parser.parse_args()
    try:
        manifest = build_and_seal(args.sha, args.output, args.npm_cache)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f'Build and seal failed: {exc}\n')
    print(manifest)


if __name__ == '__main__':
    main()
