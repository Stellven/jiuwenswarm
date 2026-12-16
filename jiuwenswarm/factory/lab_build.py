"""Send source, not images: the lab assembles the engine on its own hardware.

The factory may run on a different architecture from the lab (an x86 workstation and an
arm64 DGX Spark, say). Instead of an image, it can ship a **source bundle**
(``factory.lab-source/1``): the base commit of any repository, branch or fork, the diff
from that commit to the tree under test, the name of a build recipe, and the source
dependencies the build needs, each described the same way. The lab rebuilds the exact
tree, checks its git tree hash, compiles natively and packages a runtime image.

Builds are fast after the first one. Each (repository, base commit, recipe, flags)
gets a **warm slot**: a persistent checkout and build directory. A new request resets
the checkout to the base commit (git rewrites only the files that differ, so the
other files keep their timestamps), applies the diff and runs an incremental build,
which recompiles only what the diff touches. Ninja and ccache are used when present.

    # factory side: bundle a checkout against the commit the lab can fetch
    python -m jiuwenswarm.factory.lab_build bundle CHECKOUT --base <commit> --recipe llama-server-cuda-sm121 -o src.tar
    # lab side: assemble a bundle into an image
    python -m jiuwenswarm.factory.lab_build assemble src.tar --cache ~/.jiuwenswarm-factory/lab-build

Runtime images use **one layout** for every Spark builder (this module and ``spark_engine``,
``deploy/spark/Runtime.Dockerfile``): the pinned runtime base, then one layer per change rate,
``layers/toolkit`` (CUDA/OS libraries the base lacks), ``layers/ggml`` (ggml libraries),
``layers/engine`` (the engine's own libraries) and ``layers/bin`` (executables), then the image
config. Staged files carry a timestamp derived from their content, so an unchanged library makes a
byte-identical layer and a changed one is always seen as changed:
a one-line change to the server moves only the ``bin`` layer. ``--oci DIR`` also exports the
image as an OCI layout (platform manifest, config and layer digests) for ``release``.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

SOURCE = 'factory.lab-source/1'
BUILD = 'factory.lab-build/1'
MEDIA_TYPE = 'application/vnd.factory.lab-source+tar'
FLAG = re.compile(r'^-D[A-Z][A-Z0-9_]*(:[A-Z]+)?=[A-Za-z0-9_.,;:+=/-]*$')
NAME = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$')
COMMIT = re.compile(r'^[0-9a-f]{40}$')
SPARK_RUNTIME = 'ghcr.io/ggml-org/llama.cpp@sha256:695214dcb4d4062014335702caee98836bbf92c5974b78331c70e152176cbf08'

# Recipes a lab knows. A bundle names one; it cannot bring its own build commands.
RECIPES = {
    'llama-server-cuda-sm121': dict(
        does='llama.cpp server for DGX Spark GB10 (CUDA 13, sm_121), packaged on the stock runtime image.',
        machine=('aarch64', 'arm64'), targets=['llama-server'], executable='bin/llama-server',
        flags=['-DCMAKE_BUILD_TYPE=Release', '-DGGML_CUDA=ON', '-DCMAKE_CUDA_ARCHITECTURES=121-real',
               '-DGGML_NATIVE=OFF', '-DGGML_CPU_ARM_ARCH=armv8.2-a+dotprod+fp16+i8mm', '-DGGML_OPENMP=OFF',
               '-DLLAMA_BUILD_TESTS=OFF', '-DLLAMA_BUILD_EXAMPLES=OFF', '-DLLAMA_BUILD_SERVER=ON',
               '-DLLAMA_OPENSSL=OFF', '-DLLAMA_CURL=OFF', '-DLLAMA_BUILD_UI=OFF', '-DLLAMA_USE_PREBUILT_UI=OFF'],
        env={'PATH': '/usr/local/cuda/bin:{PATH}'}, library_roots=['/usr/local/cuda'],
        runtime=dict(base=SPARK_RUNTIME, install='/opt/llamacpp')),
    'llama-server-cpu': dict(
        does='llama.cpp server without CUDA, for any Linux machine.',
        machine=None, targets=['llama-server'], executable='bin/llama-server',
        flags=['-DCMAKE_BUILD_TYPE=Release', '-DGGML_NATIVE=OFF', '-DLLAMA_BUILD_TESTS=OFF',
               '-DLLAMA_BUILD_EXAMPLES=OFF', '-DLLAMA_BUILD_SERVER=ON', '-DLLAMA_OPENSSL=OFF', '-DLLAMA_CURL=OFF', '-DLLAMA_BUILD_UI=OFF', '-DLLAMA_USE_PREBUILT_UI=OFF'],
        env={}, library_roots=[], runtime=None),
    'llama-cpu-smoke': dict(
        does='llama.cpp CPU smoke build (llama-simple only) for any Linux worker, x86-64 or arm64; no GPU.',
        machine=None, targets=['llama-simple'], executable='bin/llama-simple',
        flags=['-DCMAKE_BUILD_TYPE=Release', '-DGGML_NATIVE=OFF', '-DGGML_OPENMP=OFF', '-DLLAMA_BUILD_TESTS=OFF',
               '-DLLAMA_BUILD_EXAMPLES=ON', '-DLLAMA_BUILD_TOOLS=OFF', '-DLLAMA_BUILD_SERVER=OFF', '-DLLAMA_OPENSSL=OFF',
               '-DLLAMA_CURL=OFF', '-DLLAMA_BUILD_UI=OFF', '-DLLAMA_USE_PREBUILT_UI=OFF'],
        env={}, library_roots=[], runtime=None),
    'source-only': dict(
        does='Source-only bundle: lab verifies and builds the source tree with its own target recipe.',
        machine=None, targets=[], executable=None,
        flags=[], env={}, library_roots=[], runtime=None),
}
LAYERS = ('toolkit', 'ggml', 'engine', 'bin')
STAGED_MTIME = 315532800  # 1980-01-01
PACKAGING = 'runtime-layers/2'  # bump when staging or image packaging changes: old build receipts are not reused


def staged_mtime(sha256):
    """A timestamp derived from the content: equal bytes get equal timestamps (byte-identical layers on any
    builder), and changed bytes get another one, so BuildKit's context sync, which compares size and
    timestamp, never mistakes a changed file of the same size for an unchanged one."""
    return STAGED_MTIME + int(sha256[:8], 16) % (1 << 30)


def layer_of(name, executable_names=()):
    """Which runtime layer a staged file belongs to (``LAYERS``)."""
    if name in executable_names or not name.startswith('lib'):
        return 'bin'
    if name.startswith('libggml'):
        return 'ggml'
    if re.match(r'^lib(cuda|cudart|cublas|cublasLt|nv|nccl|cufft|curand|cusparse|cusolver|gomp|stdc\+\+|gcc_s)', name):
        return 'toolkit'
    return 'engine'


def stage_runtime(context, files, executable_names=(), provided=()):
    """Stage ``files`` (paths) into ``context/layers/<layer>/`` with a content-derived timestamp (``staged_mtime``).

    Unchanged files are left in place (same bytes, same timestamp); files no longer wanted are
    removed. ``provided`` names libraries the runtime base already holds (by file name); they are
    left out. Returns ``{layer: [names]}``.
    """
    context = Path(context)
    wanted = {}
    for path in files:
        path = Path(path)
        if path.name in provided:
            continue
        wanted.setdefault(layer_of(path.name, executable_names), {})[path.name] = path
    placed = {}
    for layer in LAYERS:
        directory = context / 'layers' / layer
        directory.mkdir(parents=True, exist_ok=True)
        names = wanted.get(layer, {})
        for stale in directory.iterdir():
            if stale.name not in names:
                stale.unlink()
        for name, origin in names.items():
            target = directory / name
            origin = origin.resolve()
            digest = sha256_file(origin)
            if not (target.is_file() and target.stat().st_size == origin.stat().st_size and sha256_file(target) == digest):
                shutil.copy2(origin, target)
            stamp = staged_mtime(digest)
            os.utime(target, (stamp, stamp))
        placed[layer] = sorted(names)
    return placed


def runtime_dockerfile(base, install, executable):
    """The one runtime layout (``deploy/spark/Runtime.Dockerfile`` has the same layers in the same order)."""
    copies = ''.join(f'COPY layers/{layer}/ {install}/\n' for layer in LAYERS)
    return (f'FROM {base}\nUSER root\n{copies}'
            f'ENV LD_LIBRARY_PATH={install}:/usr/local/nvidia/lib:/usr/local/nvidia/lib64\n'
            f'WORKDIR {install}\nENTRYPOINT ["{install}/{executable}"]\n')


def build_oci_layout(context, directory, platform_name, *, reproducible=False, timeout=1800):
    """Export a Dockerfile build to an OCI layout, using a local image on the classic store."""
    from .lab_payload import _docker

    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    output = f'type=oci,dest={directory},tar=false'
    args = ['docker', 'buildx', 'build', '--platform', platform_name, '--provenance=false', '--sbom=false']
    if reproducible:
        args.extend(['--build-arg', 'SOURCE_DATE_EPOCH=0'])
        output += ',rewrite-timestamp=true'
    done = _docker([*args, '--output', output, str(context)], timeout)
    if not done.returncode:
        return
    error = done.stderr or done.stdout
    if 'OCI exporter is not supported for the docker driver' not in error:
        raise BuildError(f'OCI export failed: {error.strip()[-600:]}')
    _export_classic_docker_layout(args, context, directory, timeout)


def _export_classic_docker_layout(args, context, directory, timeout):
    """Docker 29's classic store writes an OCI layout inside its image archive."""
    from .lab_payload import _docker

    tag = f'factory/lab-oci:{uuid.uuid4().hex}'
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        archive_path = Path(scratch) / 'image.tar'
        try:
            for command in (
                [*args, '--tag', tag, '--load', str(context)],
                ['docker', 'image', 'save', '--output', str(archive_path), tag],
            ):
                done = _docker(command, timeout)
                if done.returncode:
                    raise BuildError(f'OCI export through Docker archive failed: {(done.stderr or done.stdout).strip()[-600:]}')
            with tarfile.open(archive_path, 'r:') as archive:
                for member in archive:
                    name = member.name
                    if name not in {'index.json', 'oci-layout'} and not re.fullmatch(r'blobs/sha256/[a-f0-9]{64}', name):
                        continue
                    if not member.isfile():
                        raise BuildError(f'Docker image archive has an invalid OCI member {name!r}')
                    dest = directory / name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(member) as stream, dest.open('wb') as output:
                        shutil.copyfileobj(stream, output, 1 << 20)
            if any(not (directory / name).is_file() for name in ('index.json', 'oci-layout')):
                raise BuildError('Docker image archive does not contain an OCI layout')
        finally:
            try:
                _docker(['docker', 'image', 'rm', tag], timeout=30)
            except (OSError, subprocess.SubprocessError):
                # An engine outage during cleanup must preserve the original build failure.
                pass


def export_oci(tag, directory, platform_name='linux/arm64', timeout=1800):
    """Export a local image as an OCI image layout directory; return its engine identity.

    The layout is reused across exports, so blobs already in it (the base, unchanged layers) are
    kept. Returns manifest, config and layer digests with compressed sizes, and the platform.
    """
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as scratch:
        context = Path(scratch)
        (context / 'Dockerfile').write_text(f'FROM {tag}\n')
        build_oci_layout(context, directory, platform_name, timeout=timeout)
    from .release import engine_section
    section, _ = engine_section(directory, platform_name)
    return section



class BuildError(ValueError):
    pass


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda: stream.read(1 << 20), b''):
            digest.update(block)
    return digest.hexdigest()


def _git(repository, *args, env=None, binary=False, check=True):
    done = subprocess.run(['git', '-C', str(repository), *args], capture_output=True, env=env, stdin=subprocess.DEVNULL)
    if check and done.returncode:
        raise BuildError(f'git {" ".join(args[:3])}: {done.stderr.decode(errors="replace").strip()[-300:]}')
    return done.stdout if binary else done.stdout.decode().strip()


def load_recipes(extra=None):
    """Built-in recipes plus a lab's own (a JSON file of the same shape, ``$FACTORY_LAB_RECIPES``)."""
    recipes = dict(RECIPES)
    path = extra or os.environ.get('FACTORY_LAB_RECIPES')
    if path:
        recipes.update(json.loads(Path(path).expanduser().read_text()))
    return recipes


# ---- factory side ----------------------------------------------------------------------
def _public_repository(url):
    # A local path names a directory on this machine; it means nothing to the lab.
    return url if url and re.match(r'^(https?://|ssh://|git@|git://)', url) else None


def _source_spec(checkout, base, staging, prefix, repository=None, include_base=False, worktree=True):
    checkout = Path(checkout)
    base = _git(checkout, 'rev-parse', '--verify', f'{base}^{{commit}}')
    if worktree:
        with tempfile.TemporaryDirectory(prefix='factory-scratch-') as scratch:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(scratch) / 'index'))
            _git(checkout, 'read-tree', 'HEAD', env=env)
            _git(checkout, 'add', '-A', env=env)
            head_tree = _git(checkout, 'write-tree', env=env)
    else:
        head_tree = _git(checkout, 'rev-parse', 'HEAD^{tree}')
    patch = _git(checkout, 'diff', '--binary', '--full-index', '--no-renames', f'{base}^{{tree}}', head_tree, binary=True)
    (staging / f'{prefix}patch.diff').write_bytes(patch)
    repository = _public_repository(repository or _git(checkout, 'remote', 'get-url', 'origin', check=False))
    spec = dict(repository=repository, base_commit=base, head_tree=head_tree,
                patch=dict(name=f'{prefix}patch.diff', sha256=hashlib.sha256(patch).hexdigest(), size=len(patch)))
    if include_base or repository is None:
        ref = f'refs/factory-lab/base-{base[:12]}'
        _git(checkout, 'update-ref', ref, base)
        try:
            # One pack thread: the same base gives the same bundle bytes, so it is sent once.
            _git(checkout, '-c', 'pack.threads=1', 'bundle', 'create', str(staging / f'{prefix}base.bundle'), ref)
        finally:
            _git(checkout, 'update-ref', '-d', ref)
        path = staging / f'{prefix}base.bundle'
        spec['base_bundle'] = dict(name=path.name, sha256=sha256_file(path), size=path.stat().st_size, ref=ref)
    return spec


def make_bundle(checkout, base, output, recipe='source-only', repository=None, include_base=False, worktree=True,
                deps=(), extra_flags=()):
    """Write a source bundle for ``checkout`` against ``base``; return its description.

    ``deps`` lists source dependencies: dicts with ``name``, ``checkout``, ``base``,
    ``cmake_var`` and optionally ``repository`` and ``include_base``. The lab assembles
    each one and passes its directory to CMake as ``-D<cmake_var>=<dir>``.
    """
    if recipe is None:
        recipe = 'source-only'
    if recipe not in load_recipes():
        raise BuildError(f'Unknown recipe {recipe!r}; known: {", ".join(load_recipes())}')
    for flag in extra_flags:
        if not FLAG.fullmatch(flag):
            raise BuildError(f'Extra flag {flag!r} must look like -DNAME=value')
    with tempfile.TemporaryDirectory(prefix='factory-scratch-') as scratch:
        staging = Path(scratch)
        source = _source_spec(checkout, base, staging, '', repository, include_base, worktree)
        dependencies = []
        for dep in deps:
            if not NAME.fullmatch(dep.get('name', '')) or not re.fullmatch(r'[A-Z][A-Z0-9_]*', dep.get('cmake_var', '')):
                raise BuildError('A dependency needs a name and a CMake variable')
            spec = _source_spec(dep['checkout'], dep['base'], staging, f'deps-{dep["name"]}-',
                                dep.get('repository'), dep.get('include_base', False), dep.get('worktree', True))
            dependencies.append(dict(spec, name=dep['name'], cmake_var=dep['cmake_var']))
        document = dict(schema=SOURCE, recipe=recipe, extra_flags=list(extra_flags), source=source, deps=dependencies)
        (staging / 'source.json').write_text(json.dumps(document, indent=1, sort_keys=True))
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        with tarfile.open(output, 'w') as archive:
            for path in sorted(staging.iterdir()):
                info = archive.gettarinfo(str(path), path.name)
                info.uid = info.gid = 0
                info.uname = info.gname = ''
                info.mtime = 0
                with path.open('rb') as stream:
                    archive.addfile(info, stream)
    return dict(path=str(output), sha256=sha256_file(output), size=output.stat().st_size, recipe=recipe,
                repository=source['repository'], base_commit=source['base_commit'], head_tree=source['head_tree'],
                deps=[dict(name=d['name'], head_tree=d['head_tree']) for d in dependencies])


def read_bundle(path):
    """The ``source.json`` of a bundle, without unpacking the rest."""
    with tarfile.open(path) as archive:
        member = archive.extractfile('source.json')
        if member is None:
            raise BuildError('Not a source bundle: no source.json')
        document = json.load(member)
    if document.get('schema') != SOURCE:
        raise BuildError('Not a factory.lab-source/1 bundle')
    return document


# ---- lab side --------------------------------------------------------------------------
@contextmanager
def _locked(path):
    import fcntl
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('a') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def _unpack(bundle, destination):
    with tarfile.open(bundle) as archive:
        archive.extractall(destination, filter='data')
    document = read_bundle(bundle)
    for spec in [document['source'], *document['deps']]:
        for key in ('patch', 'base_bundle'):
            item = spec.get(key)
            if item and (not NAME.fullmatch(item['name']) or sha256_file(destination / item['name']) != item['sha256']):
                raise BuildError(f'{item["name"]}: differs from its digest in source.json')
        if not COMMIT.fullmatch(spec['base_commit']) or not COMMIT.fullmatch(spec['head_tree']):
            raise BuildError('Base commit and head tree must be full git object ids')
    return document


def _mirror(cache, spec, files, seconds):
    """A bare repository holding the base commit: fetched from a shipped bundle or the network."""
    key = hashlib.sha256((spec.get('repository') or spec['base_commit']).encode()).hexdigest()[:16]
    mirror = cache / 'git' / f'{key}.git'
    if not (mirror / 'HEAD').is_file():
        mirror.parent.mkdir(parents=True, exist_ok=True)
        _git(mirror.parent, 'init', '-q', '--bare', mirror.name)
    started = time.monotonic()
    present = subprocess.run(['git', '-C', str(mirror), 'cat-file', '-e', f'{spec["base_commit"]}^{{commit}}'],
                             capture_output=True).returncode == 0
    if present:
        pass
    elif spec.get('base_bundle'):
        base = spec['base_commit']
        bundle = spec['base_bundle']
        # Git bundles omit the shallow boundaries of the checkout that created them.
        # Import the objects in isolation, then fetch exactly the base tree into the cache.
        with tempfile.TemporaryDirectory(dir=files) as scratch:
            staging = Path(scratch)
            _git(staging, 'init', '-q', '--bare')
            refs = _git(staging, 'bundle', 'unbundle', str(files / bundle['name'])).splitlines()
            if f'{base} {bundle["ref"]}' not in refs:
                raise BuildError('The shipped bundle does not contain the declared base ref')
            (staging / 'shallow').write_text(base + '\n')
            _git(staging, 'update-ref', 'refs/heads/base', base)
            _git(mirror, 'fetch', '-q', '--depth=1', staging.as_uri(), f'+refs/heads/base:refs/bases/{base}')
    elif spec.get('repository'):
        _git(mirror, 'fetch', '-q', '--depth=1', spec['repository'], spec['base_commit'])
        _git(mirror, 'update-ref', f'refs/bases/{spec["base_commit"]}', spec['base_commit'])
    else:
        raise BuildError('The base commit is neither shipped nor fetchable')
    seconds['fetch'] = seconds.get('fetch', 0) + round(time.monotonic() - started, 3)
    return mirror


def _checkout(mirror, spec, files, directory, seconds):
    """Reset ``directory`` to the base commit and apply the diff; check the resulting tree."""
    started = time.monotonic()
    if not (directory / '.git').exists():
        # Read objects straight from the mirror; a local clone of a shallow mirror would not.
        directory.mkdir(parents=True, exist_ok=True)
        _git(directory, 'init', '-q')
        (directory / '.git' / 'objects' / 'info' / 'alternates').write_text(str((mirror / 'objects').resolve()) + '\n')
    if (mirror / 'shallow').is_file():
        shutil.copyfile(mirror / 'shallow', directory / '.git' / 'shallow')
    _git(directory, 'checkout', '-q', '-f', '--detach', spec['base_commit'])
    _git(directory, 'clean', '-fdxq')
    patch = files / spec['patch']['name']
    if patch.stat().st_size:
        _git(directory, 'apply', '--index', '--whitespace=nowarn', str(patch))
    tree = _git(directory, 'write-tree')
    if tree != spec['head_tree']:
        raise BuildError(f'Assembled tree {tree[:12]} is not the tree under test {spec["head_tree"][:12]}')
    seconds['checkout'] = seconds.get('checkout', 0) + round(time.monotonic() - started, 3)


def _tool_versions(env):
    versions = {}
    for tool in ('cmake', 'ninja', 'ccache', 'nvcc', 'gcc'):
        found = shutil.which(tool, path=env.get('PATH'))
        if found:
            out = subprocess.run([found, '--version'], capture_output=True, text=True, env=env).stdout.strip().splitlines()
            versions[tool] = out[-1] if tool == 'nvcc' and out else (out[0] if out else '')
    return versions


def assemble(bundle, cache, recipes=None, jobs=None, tag=None, image=True, log=None, oci=None, *, build_env=None):
    """Build a source bundle on this machine; return a ``factory.lab-build/1`` record."""
    cache = Path(cache).expanduser()
    recipes = load_recipes() if recipes is None else recipes
    record = dict(schema=BUILD, status='failed', machine=platform.machine(), seconds={})
    seconds = record['seconds']
    started = time.monotonic()
    with tempfile.TemporaryDirectory(dir=_mkdir(cache / 'tmp')) as scratch:
        files = Path(scratch)
        document = _unpack(bundle, files)
        recipe = recipes.get(document['recipe'])
        if recipe is None:
            raise BuildError(f'This lab has no recipe {document["recipe"]!r}')
        if not recipe.get('targets') or not recipe.get('executable'):
            raise BuildError(f'Recipe {document["recipe"]!r} is source-only and does not define local build targets')
        if recipe.get('machine') and platform.machine() not in recipe['machine']:
            raise BuildError(f'Recipe {document["recipe"]} builds on {"/".join(recipe["machine"])}, not {platform.machine()}')
        for flag in document.get('extra_flags', []):
            if not FLAG.fullmatch(flag):
                raise BuildError(f'Refused extra flag {flag!r}')
        source = document['source']
        flags = [*recipe['flags'], *document.get('extra_flags', [])]
        env = dict(os.environ if build_env is None else build_env)
        path = env.get('PATH', os.defpath)
        for key, value in recipe.get('env', {}).items():
            env[key] = value.replace('{PATH}', path)
        generator = 'Ninja' if shutil.which('ninja', path=env.get('PATH')) else 'Unix Makefiles'
        launcher = []
        if shutil.which('ccache', path=env.get('PATH')):
            launcher = [f'-DCMAKE_{lang}_COMPILER_LAUNCHER=ccache' for lang in ('C', 'CXX', 'CUDA')]
        dep_specs = [dict(name=d['name'], repository=d.get('repository'), base=d['base_commit'], var=d['cmake_var'])
                     for d in document['deps']]
        slot_key = hashlib.sha256(json.dumps([source.get('repository') or source['base_commit'], source['base_commit'],
                                              document['recipe'], flags, generator, dep_specs], sort_keys=True).encode()).hexdigest()[:20]
        slot = cache / 'slots' / slot_key
        if launcher:
            # One compiler cache for every slot; paths relative to the slot so slots share hits.
            env.setdefault('CCACHE_DIR', str(cache / 'ccache'))
            env['CCACHE_BASEDIR'] = str(slot)
        record.update(recipe=document['recipe'], repository=source.get('repository'), base_commit=source['base_commit'],
                      head_tree=source['head_tree'], flags=flags, generator=generator, ccache=bool(launcher), slot=slot_key,
                      deps=[dict(name=d['name'], head_tree=d['head_tree']) for d in document['deps']])
        # Content-addressed result: the same tree, recipe, flags, toolchain and target never compile twice.
        from . import build_cache
        from .release import recipe_digest
        toolchain = _tool_versions(env)
        build_key = build_cache.key_for(source['head_tree'], recipe_digest(recipe), flags, toolchain,
                                        (recipe.get('runtime') or {}).get('platform') or f'linux/{platform.machine()}',
                                        record['deps'], packaging=PACKAGING)
        record['build_key'] = build_key
        receipts = cache / 'receipts'

        def still_there(entry):
            image_id = entry['receipt'].get('image_id')
            if bool(image and recipe.get('runtime')) != bool(entry['receipt'].get('image_built')):
                return False
            if image_id:
                from .lab_payload import _docker
                return _docker(['docker', 'image', 'inspect', '--format', '{{.Id}}', image_id], 60).returncode == 0
            return True

        hit = build_cache.lookup(receipts, build_key, by=os.environ.get('FACTORY_BUILD_REQUESTER'), check=still_there)
        if hit:
            hit.setdefault('seconds', {})
            hit['seconds'] = dict(hit['seconds'], reused_total=round(time.monotonic() - started, 3))
            if log:
                log(json.dumps(dict(head_tree=hit['head_tree'][:12], reused=True, build_key=build_key[:16])))
            return hit
        with _locked(slot / 'lock'):
            mirror = _mirror(cache, source, files, seconds)
            _checkout(mirror, source, files, slot / 'src', seconds)
            for dep in document['deps']:
                dep_mirror = _mirror(cache, dep, files, seconds)
                _checkout(dep_mirror, dep, files, slot / 'deps' / dep['name'], seconds)
                flags = [*flags, f'-D{dep["cmake_var"]}={slot / "deps" / dep["name"]}']
            build = slot / 'build'
            record['warm'] = (build / 'CMakeCache.txt').is_file()
            jobs = int(jobs or os.environ.get('FACTORY_LAB_BUILD_JOBS') or min(os.cpu_count() or 4, 24))
            record['jobs'] = jobs
            nice = ['nice', '-n', '10'] if shutil.which('nice') else []

            def run(phase, argv):
                began = time.monotonic()
                done = subprocess.run([*nice, *map(str, argv)], capture_output=True, text=True, env=env)
                seconds[phase] = round(seconds.get(phase, 0) + time.monotonic() - began, 3)
                (slot / f'{phase}.log').write_text(done.stdout[-200000:] + done.stderr[-200000:])
                if done.returncode:
                    raise BuildError(f'{phase} failed ({done.returncode}): {done.stderr.strip()[-600:]}')
                return done.stdout

            if not record['warm']:
                run('configure', ['cmake', '-G', generator, '-S', slot / 'src', '-B', build, *launcher, *flags])
            out = run('compile', ['cmake', '--build', build, '--parallel', jobs, '--target', *recipe['targets']])
            record['compiled_units'] = len(re.findall(r'^\[\s*\d+/\d+\]|Building (C|CXX|CUDA) object', out, re.M))
            record['toolchain'] = _tool_versions(env)
            # Package what the executable needs from the build and the named toolkits.
            began = time.monotonic()
            # The image context stays in the slot, split into the runtime layers (``stage_runtime``):
            # large libraries that do not change between builds keep byte-identical layers.
            context = slot / 'image'
            executables = [build / name for name in recipe.get('executables', [recipe['executable']])]
            executable = executables[0]
            needed = [*executables]
            ldd = subprocess.run(['ldd', str(executable)], capture_output=True, text=True,
                                 env=dict(env, LD_LIBRARY_PATH=str(build / 'bin'))).stdout
            for line in ldd.splitlines():
                if '=>' not in line:
                    continue
                path = Path(line.split('=>', 1)[1].strip().split()[0])
                if not path.is_file():
                    continue
                if path.resolve().is_relative_to(build.resolve()):
                    needed.append(path)
                elif any(str(path).startswith(root) for root in recipe.get('library_roots', [])):
                    needed.append(path)
            for library in sorted((build / 'bin').glob('*.so*')):
                # Each library once, under the name the loader asks for (its soname from ldd).
                if library.resolve() not in {p.resolve() for p in needed}:
                    needed.append(library)
            layers = stage_runtime(context, needed, {e.name for e in executables})
            staged = {name: layer for layer, names in layers.items() for name in names}
            record['executable_sha256'] = sha256_file(context / 'layers' / staged[executable.name] / executable.name)
            record['files'] = sorted(staged)
            record['layers'] = layers
            seconds['package'] = round(time.monotonic() - began, 3)
            runtime = recipe.get('runtime')
            if image and runtime:
                began = time.monotonic()
                install = runtime['install']
                (context / 'Dockerfile').write_text(runtime_dockerfile(runtime['base'], install, executable.name))
                tag = tag or f'factory/lab-build:{source["head_tree"][:16]}'
                from .lab_payload import _docker
                from .cleanup import label_argv
                done = _docker(['docker', 'build', '--network=none', '--pull=false', '-t', tag,
                                '--label', f'factory.head_tree={source["head_tree"]}',
                                '--label', f'factory.base_commit={source["base_commit"]}',
                                '--label', f'factory.recipe={document["recipe"]}', *label_argv(created=False),
                                str(context)], 1800)
                if done.returncode:
                    raise BuildError(f'docker build failed: {(done.stderr or done.stdout).strip()[-600:]}')
                inspected = _docker(['docker', 'image', 'inspect', '--format', '{{.Id}}', tag], 60)
                record.update(image_id=inspected.stdout.strip(), tag=tag)
                seconds['image'] = round(time.monotonic() - began, 3)
                if oci:
                    began = time.monotonic()
                    record['oci'] = export_oci(tag, oci, runtime.get('platform', 'linux/arm64'))
                    seconds['oci'] = round(time.monotonic() - began, 3)
            else:
                # One directory per build key, so a reused receipt still points at its own files.
                kept = cache / 'apps' / build_key[:32]
                shutil.rmtree(kept, ignore_errors=True)
                kept.mkdir(parents=True)
                for layer, names in layers.items():
                    for name in names:
                        shutil.copy2(context / 'layers' / layer / name, kept / name)
                record['app'] = str(kept)
    record['status'] = 'succeeded'
    record['seconds']['total'] = round(time.monotonic() - started, 3)
    record['image_built'] = bool(image and recipe.get('runtime'))
    artifacts = {}
    if record.get('app'):
        artifacts = {p.name: p for p in sorted(Path(record['app']).iterdir()) if p.is_file()}
    build_cache.record(cache / 'receipts', build_key, record, artifacts)
    if log:
        log(json.dumps(dict(head_tree=record['head_tree'][:12], warm=record['warm'], seconds=record['seconds'])))
    return record


def _mkdir(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


# ---- command line ----------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(prog='lab-build', description='Bundle source for a lab, or assemble a bundle in the lab.')
    sub = parser.add_subparsers(dest='command', required=True)
    bundle = sub.add_parser('bundle', help='factory side: write a source bundle')
    bundle.add_argument('checkout')
    bundle.add_argument('--base', required=True, help='commit the lab can fetch (upstream or fork); the diff starts here')
    bundle.add_argument('--recipe', default='source-only')
    bundle.add_argument('--repository', help='URL of the repository or fork holding --base (default: origin)')
    bundle.add_argument('--include-base', action='store_true', help='ship the base history too (no network needed in the lab)')
    bundle.add_argument('--committed', action='store_true', help='bundle HEAD only, not uncommitted changes')
    bundle.add_argument('--dep', action='append', default=[], help='NAME=CHECKOUT@BASE:CMAKE_VAR, a source dependency')
    bundle.add_argument('--flag', action='append', default=[], help='extra -DNAME=value for CMake')
    bundle.add_argument('-o', '--output', required=True)
    build = sub.add_parser('assemble', help='lab side: build a bundle here')
    build.add_argument('bundle')
    build.add_argument('--cache', default=os.environ.get('FACTORY_LAB_BUILD_CACHE', '~/.jiuwenswarm-factory/lab-build'))
    build.add_argument('--jobs', type=int)
    build.add_argument('--tag')
    build.add_argument('--no-image', action='store_true')
    build.add_argument('--oci', help='also export the image as an OCI layout into this directory (reused across builds)')
    sub.add_parser('recipes', help='list the recipes this lab knows')
    args = parser.parse_args(argv)
    try:
        if args.command == 'recipes':
            result = {name: recipe['does'] for name, recipe in load_recipes().items()}
        elif args.command == 'bundle':
            deps = []
            for value in args.dep:
                match = re.fullmatch(r'([^=]+)=(.+)@([^:]+):([A-Z][A-Z0-9_]*)', value)
                if not match:
                    raise BuildError('--dep takes NAME=CHECKOUT@BASE:CMAKE_VAR')
                deps.append(dict(name=match[1], checkout=match[2], base=match[3], cmake_var=match[4]))
            result = make_bundle(args.checkout, args.base, args.output, args.recipe, args.repository,
                                 args.include_base, not args.committed, deps, args.flag)
        else:
            result = assemble(args.bundle, args.cache, jobs=args.jobs, tag=args.tag, image=not args.no_image,
                              log=lambda line: print(line, file=sys.stderr), oci=args.oci)
    except (BuildError, OSError) as exc:
        print(json.dumps(dict(error=str(exc))), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
