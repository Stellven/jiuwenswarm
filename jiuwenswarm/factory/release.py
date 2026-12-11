"""One release (``factory.release/1``): everything a lab needs, named by content.

The factory publishes **one** document per delivery. It names the source change, the
engine image, the weight pack, the effective launch of every arm, the workload assets and
the contract, each by digest; it holds no factory path, host name or store id. The
release digest is the SHA-256 of its canonical JSON. Where the bytes come from (the lab
manager's blob cache, a registry, removable storage, or a rebuild from a recipe) is not part
of the identity: the lab package carries that separately (``fetch``).

The lab side needs only the document and the bytes. ``admit`` checks every blob in a
verified cache, cross-checks the pack manifest, the OCI manifest, config, platform and the
executable inside the image layers, the target profile and the launch digest, exposes the
pack as a read-only directory with its file names, and returns an **admission receipt**
(``factory.admission/1``) that binds the release, image, executable, pack and launch digest
before anything is loaded. A refusal names every missing or mismatching digest.

    python -m jiuwenswarm.factory.release make --source src.tar --pack-dir pack/ \\
        --engine-oci engine-oci/ --launch launch.json --contract contract.json -o release.json
    python -m jiuwenswarm.factory.release check release.json
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import struct
import sys
import tarfile
import time

from .blobstore import BlobError, BlobStore, check_digest, hash_file, safe_relative

SCHEMA = 'factory.release/1'
ADMISSION = 'factory.admission/1'
PACK_MANIFEST = 'factory.pack-manifest/1'
MEDIA = {
    'source': 'application/vnd.factory.lab-source+tar',
    'pack': 'application/octet-stream',
    'pack-manifest': 'application/vnd.factory.pack-manifest+json',
    'oci-manifest': 'application/vnd.oci.image.manifest.v1+json',
    'oci-config': 'application/vnd.oci.image.config.v1+json',
}
DIGEST = re.compile(r'^sha256:[a-f0-9]{64}$')
ROLES = ('pack', 'workload', 'output', 'scratch')


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def digest_of(document):
    """The release digest: SHA-256 of the canonical document (64 hex)."""
    return hashlib.sha256(canonical(document).encode()).hexdigest()


def report_admission(receipt):
    """Publish the admitted identities while keeping local staging paths on the Lab."""
    public = {key: value for key, value in receipt.items() if key != 'transfer'}
    if isinstance(public.get('pack'), dict):
        public['pack'] = {key: value for key, value in public['pack'].items() if key != 'view'}
    return public


def _blob(path, name=None, media_type=None, role=None):
    sha, size = hash_file(path)
    row = dict(name=name or Path(path).name, sha256=sha, size=size)
    if media_type:
        row['media_type'] = media_type
    if role:
        row['role'] = role
    return row


def payload_path(path, root=None, *, directory=False):
    """Resolve a regular file or directory against a previously resolved payload root."""
    try:
        resolved = Path(path).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError('Release payload path is missing or invalid') from exc
    if root is not None and not resolved.is_relative_to(root):
        raise ValueError('Release payload path is outside its authorized root')
    if not (resolved.is_dir() if directory else resolved.is_file()):
        raise ValueError('Release payload path must be a directory' if directory else
                         'Release payload path must be a regular file')
    return resolved


def open_payload(path):
    """Open a validated absolute payload path without following replaced symlinks."""
    if os.open not in os.supports_dir_fd:
        if payload_path(path) != path:
            raise ValueError('Release payload path changed before opening')
        return path.open('rb')
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    directory_flags = flags | os.O_DIRECTORY
    directory = os.open(path.anchor, directory_flags)
    try:
        for component in path.parts[1:-1]:
            child = os.open(component, directory_flags, dir_fd=directory)
            os.close(directory)
            directory = child
        descriptor = os.open(path.name, flags, dir_fd=directory)
    except OSError as exc:
        raise ValueError('Release payload path changed before opening') from exc
    finally:
        os.close(directory)
    stream = os.fdopen(descriptor, 'rb')
    if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
        stream.close()
        raise ValueError('Release payload path must remain a regular file')
    return stream


def _payload_json(path):
    with open_payload(path) as stream:
        return json.load(stream)


# ---- factory side: sections ---------------------------------------------------------------
def source_section(bundle_path, recipes=None):
    """Provenance of a ``factory.lab-source/1`` bundle (``lab_build``) and the bundle blob."""
    from .lab_build import RECIPES, load_recipes, read_bundle
    document = read_bundle(bundle_path)
    recipes = load_recipes() if recipes is None else recipes
    recipe = recipes.get(document['recipe'])
    if recipe is None and document['recipe'] == 'source-only':
        recipe = RECIPES.get('source-only')
    source = document['source']
    section = dict(
        bundle=_blob(bundle_path, 'source.tar', MEDIA['source']),
        base_commit=source['base_commit'], head_tree=source['head_tree'],
        patch=dict(sha256=source['patch']['sha256'], size=source['patch']['size']),
        deps=[dict(name=d['name'], base_commit=d['base_commit'], head_tree=d['head_tree'], cmake_var=d['cmake_var'],
                   patch=dict(sha256=d['patch']['sha256'], size=d['patch']['size'])) for d in document['deps']],
        recipe=dict(name=document['recipe'], sha256=recipe_digest(recipe) if recipe else None),
        flags=list(document.get('extra_flags', [])))
    if source.get('repository'):
        section['repository'] = source['repository']
    if recipe and recipe.get('platform'):
        section['target_platform'] = recipe['platform']
    return section


def recipe_digest(recipe):
    """Digest of a build recipe definition: the lab compares it with its own copy."""
    return hashlib.sha256(canonical(recipe).encode()).hexdigest()


def pack_manifest_members(document):
    """Read the ordered model files authorized by a sealed pack manifest."""
    if not isinstance(document, dict) or (document.get('format') or document.get('schema')) != PACK_MANIFEST:
        raise ValueError(f'Expected a {PACK_MANIFEST} document')
    rows = document.get('files') or document.get('members')
    if not isinstance(rows, list) or not rows:
        raise ValueError('The pack manifest must list its model files')
    members, names, sizes = [], set(), {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Each pack manifest file must be an object')
        name = safe_relative(row.get('name'))
        if not name or name in names:
            raise ValueError(f'Invalid or duplicate model file {name!r}')
        digest = check_digest(row.get('sha256'))
        size = row.get('bytes')
        if size is None:
            size = row.get('size')
        if type(size) is not int or size < 0 or (row.get('size') is not None and row['size'] != size):
            raise ValueError(f'Invalid byte size for model file {name!r}')
        role = row.get('role') or 'shard'
        if role not in ('shard', 'sidecar', 'tokenizer'):
            raise ValueError(f'Unsupported role for model file {name!r}: {role!r}')
        if sizes.setdefault(digest, size) != size:
            raise ValueError(f'Conflicting byte sizes for model file digest {digest}')
        names.add(name)
        members.append(dict(name=name, size=size, sha256=digest, role=role))
    return members


def pack_section(files=None, manifest=None, root=None, trust_manifest=True, sidecars=(), parts=False, *,
                 scope_root=None):
    """A weight pack: ordered members with relative names, sizes and SHA-256.

    ``manifest`` is a ``factory.pack-manifest/1`` file; its digests are used as they are when
    ``trust_manifest`` (each byte is verified again on receipt). Without it, ``files`` are hashed.
    With ``parts`` every GGUF shard also lists its header and data parts (pack_parts.py): a change of
    metadata alone then moves only the small header part of each shard. This reads every shard once.
    Returns ``(section, {sha256: local path, or {path, offset, length} for a part})``.
    """
    sources = {}
    members = []
    section = {}
    if manifest:
        original = Path(manifest).expanduser()
        manifest = payload_path(original, scope_root)
        root = payload_path(root or original.parent, scope_root, directory=True)
        document = _payload_json(manifest)
        if document.get('format') != PACK_MANIFEST:
            raise ValueError(f'{manifest.name}: not a {PACK_MANIFEST}')
        for row in document['files']:
            name = safe_relative(row['name'])
            path = payload_path(root / name, root)
            if path.stat().st_size != row['bytes']:
                raise ValueError(f'pack member {row["name"]}: missing or not {row["bytes"]} bytes')
            sha = row['sha256'] if trust_manifest else hash_file(path)[0]
            if sha != row['sha256']:
                raise ValueError(f'pack member {row["name"]}: content differs from the pack manifest')
            members.append(dict(name=name, size=row['bytes'], sha256=sha, role='shard'))
            sources[sha] = path
        section['manifest'] = _blob(manifest, 'pack-manifest.json', MEDIA['pack-manifest'])
        sources[section['manifest']['sha256']] = manifest
    else:
        original_root = Path(root).expanduser().absolute() if root else None
        root = payload_path(original_root, scope_root, directory=True) if original_root else None
        for path in files or []:
            original = Path(path).expanduser()
            path = payload_path(original, root or scope_root)
            name = original.absolute().relative_to(original_root).as_posix() if root else original.name
            row = _blob(path, safe_relative(name), role='shard')
            members.append(row)
            sources[row['sha256']] = path
    for path in sidecars:
        source = payload_path(path, scope_root)
        row = _blob(source, safe_relative(Path(path).name), role='sidecar')
        members.append(row)
        sources[row['sha256']] = source
    if not members:
        raise ValueError('A pack needs at least one member')
    if parts:
        from .pack_parts import PackError, is_gguf, parts_of
        for member in members:
            path = sources[member['sha256']]
            if member.get('role', 'shard') != 'shard' or not is_gguf(path):
                continue
            try:
                found = parts_of(path)
            except (PackError, ValueError, struct.error):  # a header we cannot split: the shard travels whole
                continue
            if found['sha256'] != member['sha256'] or found['size'] != member['size']:
                raise ValueError(f'pack member {member["name"]}: content differs from its recorded digest')
            member['parts'] = found['parts']
            for part in found['parts']:
                sources.setdefault(part['sha256'], dict(path=str(path), offset=part['offset'], length=part['size']))
    section.update(first=members[0]['name'], members=members, bytes=sum(m['size'] for m in members))
    section['format'] = 'gguf-split' if re.search(r'-00001-of-\d{5}\.gguf$', members[0]['name']) else 'files'
    return section, sources


def _oci_blob(layout, digest):
    if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError('Invalid OCI SHA-256 digest')
    return payload_path(layout / 'blobs' / 'sha256' / digest[7:], layout)


def pack_identity(pack):
    """The pack identity independent of where the lab materializes the files."""
    return dict(sha256=hashlib.sha256(canonical(pack['members']).encode()).hexdigest(),
                members=len(pack['members']), bytes=pack['bytes'], first=pack['first'],
                manifest_sha256=(pack.get('manifest') or {}).get('sha256'))


def engine_section(oci_layout=None, platform=None, requires=None, executable=None, entrypoint=None,
                   repository=None, manifest_digest=None, config_digest=None, index_digest=None, *, scope_root=None):
    """An engine image by digest. From an OCI image layout directory (``docker buildx build
    --output type=oci,tar=false``), the platform manifest, config and layers become blobs a lab
    can fetch by digest; without one, the digests name an image the lab pulls or already has.
    Returns ``(section, {sha256: local path})``."""
    sources = {}
    section = {}
    if oci_layout:
        layout = payload_path(oci_layout, scope_root, directory=True)
        index = _payload_json(payload_path(layout / 'index.json', layout))
        entries = index.get('manifests') or []
        chosen = None
        for entry in entries:
            if entry.get('mediaType', '').endswith(('image.index.v1+json', 'manifest.list.v2+json')):
                nested = _payload_json(_oci_blob(layout, entry['digest']))
                index_digest = index_digest or entry['digest']
                entries.extend(nested.get('manifests') or [])
                continue
            plat = entry.get('platform') or {}
            if platform is not None and not plat:
                # Docker image save can omit this descriptor field.
                candidate = _payload_json(_oci_blob(layout, entry['digest']))
                plat = _payload_json(_oci_blob(layout, candidate['config']['digest']))
            if plat.get('architecture') == 'unknown':
                continue  # attestation manifests
            if platform is None or (plat.get('os'), plat.get('architecture')) == tuple(platform.split('/')[:2]):
                chosen = entry
                break
        if chosen is None:
            raise ValueError('The OCI layout holds no image manifest for the requested platform')
        manifest_path = _oci_blob(layout, chosen['digest'])
        manifest = _payload_json(manifest_path)
        config_path = _oci_blob(layout, manifest['config']['digest'])
        config = _payload_json(config_path)
        if platform and (config.get('os'), config.get('architecture')) != tuple(platform.split('/')[:2]):
            raise ValueError('The OCI config differs from the requested platform')
        section['manifest'] = dict(digest=chosen['digest'], size=manifest_path.stat().st_size,
                                   media_type=chosen.get('mediaType', MEDIA['oci-manifest']))
        section['config'] = dict(digest=manifest['config']['digest'], size=manifest['config']['size'])
        section['layers'] = [dict(digest=l['digest'], size=l['size'], media_type=l['mediaType']) for l in manifest['layers']]
        section['platform'] = {k: config[k] for k in ('os', 'architecture', 'variant') if config.get(k)}
        image_config = config.get('config') or {}
        entrypoint = entrypoint or image_config.get('Entrypoint')
        for row in [section['manifest'], section['config'], *section['layers']]:
            blob = _oci_blob(layout, row['digest'])
            sources[row['digest'][7:]] = blob
        if index_digest:
            section['index_digest'] = index_digest
    else:
        if not manifest_digest and not config_digest:
            raise ValueError('An engine needs an OCI layout or its manifest/config digest')
        if manifest_digest:
            section['manifest'] = dict(digest=manifest_digest)
        if config_digest:
            section['config'] = dict(digest=config_digest)
        if index_digest:
            section['index_digest'] = index_digest
        if platform:
            os_name, arch, *variant = platform.split('/')
            section['platform'] = dict(os=os_name, architecture=arch, **({'variant': variant[0]} if variant else {}))
    if repository:
        section['repository'] = repository
    if requires:
        section['requires'] = dict(requires)
    if entrypoint:
        section['entrypoint'] = list(entrypoint)
    if executable:
        section['executable'] = dict(executable)
    return section, sources


def launch_section(arms):
    """Per-arm argv, env, logical mounts and limits, and the digest of the whole launch."""
    arms = json.loads(canonical(arms))
    return dict(arms=arms, digest=hashlib.sha256(canonical(arms).encode()).hexdigest())


def workload_section(paths, *, scope_root=None):
    sources, assets = {}, []
    for path in paths:
        source = payload_path(path, scope_root)
        row = _blob(source, safe_relative(Path(path).name), role='workload')
        assets.append(row)
        sources[row['sha256']] = source
    return dict(assets=assets), sources


def make(source=None, engine=None, pack=None, launch=None, workload=None, contract=None, regenerate=None, run_record=None):
    """Assemble a release document from its sections; returns ``(document, digest)``."""
    document = dict(schema=SCHEMA)
    for key, value in (('source', source), ('engine', engine), ('pack', pack), ('launch', launch),
                       ('workload', workload), ('contract', contract), ('regenerate', regenerate), ('run_record', run_record)):
        if value:
            document[key] = value
    problems = problems_of(document)
    if problems:
        raise ValueError('Invalid release: ' + '; '.join(problems[:20]))
    return document, digest_of(document)


# ---- both sides -------------------------------------------------------------------------------
def blobs(document, parts=False):
    """Every blob a release may need, as ``(role, name, sha256, size)`` descriptors. With ``parts`` the shard
    parts (role ``pack-part``) are listed too: they may be sent instead of a whole shard (pack_parts.py)."""
    rows = []
    source = document.get('source') or {}
    if source.get('bundle'):
        rows.append(dict(source['bundle'], role='source'))
    pack = document.get('pack') or {}
    if pack.get('manifest'):
        rows.append(dict(pack['manifest'], role='pack-manifest'))
    for member in pack.get('members', []):
        rows.append({**{k: v for k, v in member.items() if k != 'parts'}, 'role': 'pack'})
        if parts:
            rows += [dict(name=f'{member["name"]}.{part["role"]}', sha256=part['sha256'], size=part['size'],
                          role='pack-part') for part in member.get('parts') or []]
    engine = document.get('engine') or {}
    if engine.get('layers'):
        for key, row in [('oci-manifest', engine['manifest']), ('oci-config', engine['config'])] + \
                        [('oci-layer', layer) for layer in engine['layers']]:
            rows.append(dict(name=row['digest'].split(':', 1)[1][:16], sha256=row['digest'].split(':', 1)[1],
                             size=row['size'], role=key))
    for asset in (document.get('workload') or {}).get('assets', []):
        rows.append(dict(asset, role='workload'))
    if 'run_record' in document:
        rows.append(document['run_record'])
    unique = {}
    for row in rows:
        unique.setdefault(row['sha256'], row)
    return list(unique.values())


def problems_of(document):
    """Every reason a release document is not well formed (schema and cross-field checks)."""
    from .contract_v2 import HOST_PATH, schema_errors
    found = schema_errors(document, 'release-1.schema.json')
    if found:
        return found
    pack = document.get('pack')
    if pack:
        names = [m['name'] for m in pack['members']]
        if len(names) != len(set(names)):
            found.append('pack/members: a name is listed twice')
        for name in names:
            try:
                safe_relative(name)
            except BlobError as exc:
                found.append(f'pack/members: {exc}')
        if pack['first'] != names[0]:
            found.append('pack/first: is not the first member')
        if pack['bytes'] != sum(m['size'] for m in pack['members']):
            found.append('pack/bytes: differs from the sum of the members')
        for member in pack['members']:
            parts = member.get('parts') or []
            if parts and ([p['role'] for p in parts] != ['gguf-header', 'gguf-data'] or parts[0]['offset'] != 0
                          or parts[1]['offset'] != parts[0]['size'] or sum(p['size'] for p in parts) != member['size']):
                found.append(f'pack/members/{member["name"]}: parts must be the header then the data, covering the shard')
    launch = document.get('launch')
    if launch:
        if launch['digest'] != hashlib.sha256(canonical(launch['arms']).encode()).hexdigest():
            found.append('launch/digest: is not the digest of the arms')
        for arm, spec in launch['arms'].items():
            for mount in spec.get('mounts', []):
                if mount['role'] == 'pack' and not pack:
                    found.append(f'launch/arms/{arm}: mounts the pack, but the release has none')
    engine = document.get('engine') or {}
    if engine.get('layers') and not (engine.get('manifest', {}).get('size') and engine.get('config', {}).get('size')):
        found.append('engine: layers need the manifest and config sizes')
    # Identity only: no factory paths. Image-internal paths (engine) and mount targets are allowed.
    from .contract_v2 import _strings
    for key in ('source', 'pack', 'workload', 'contract', 'regenerate'):
        for path, text in _strings(document.get(key) or {}, '/' + key):
            if HOST_PATH.search(text):
                found.append(f'{path.lstrip("/")}: absolute host path; a release names content, not locations')
    return found


# ---- lab side: admission ------------------------------------------------------------------------
def executable_in_layers(store, engine, path):
    """SHA-256 of ``path`` in the topmost layer holding it (whiteouts respected), or None."""
    import posixpath
    wanted = path.lstrip('/')
    whiteout = posixpath.join(posixpath.dirname(wanted), '.wh.' + posixpath.basename(wanted))
    for layer in reversed(engine.get('layers') or []):
        try:
            with tarfile.open(store.path(layer['digest'].split(':', 1)[1]), mode='r|*') as archive:
                for member in archive:
                    name = member.name[2:] if member.name.startswith('./') else member.name.lstrip('/')
                    if name == whiteout:
                        return None
                    if name == wanted:
                        if not member.isfile():
                            return None
                        extracted = archive.extractfile(member)
                        digest = hashlib.sha256()
                        for block in iter(lambda: extracted.read(1 << 20), b''):
                            digest.update(block)
                        return digest.hexdigest()
        except tarfile.ReadError:
            return None  # a compression this Python cannot read (zstd): checked at launch instead
    return None


def _docker_image(reference, platform=None):
    """``docker image inspect`` of a local image, or None (no Docker, or no such image)."""
    import subprocess
    try:
        argv = ['docker', 'image', 'inspect']
        if platform:
            argv += ['--platform', platform]
        done = subprocess.run([*argv, reference], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if done.returncode:
        return None
    rows = json.loads(done.stdout)
    return rows[0] if rows else None


def oci_view(store, engine, name):
    """An OCI image layout directory (hard links into the cache) for ``docker load`` or skopeo."""
    root = store.root / 'views' / name
    if (root / 'index.json').is_file():
        return root
    staging = store.root / 'views' / ('.oci-' + name)
    if staging.exists():
        import shutil
        shutil.rmtree(staging)
    (staging / 'blobs' / 'sha256').mkdir(parents=True)
    for row in [engine['manifest'], engine['config'], *engine['layers']]:
        sha = row['digest'].split(':', 1)[1]
        target = staging / 'blobs' / 'sha256' / sha
        if not target.exists():
            os.link(store.path(sha), target)
    (staging / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}')
    entry = dict(mediaType=engine['manifest'].get('media_type', MEDIA['oci-manifest']),
                 digest=engine['manifest']['digest'], size=engine['manifest']['size'],
                 platform={k: v for k, v in engine['platform'].items()})
    (staging / 'index.json').write_text(canonical(dict(schemaVersion=2, manifests=[entry])))
    os.rename(staging, root)
    return root


def load_oci(view, tag=None):
    """Stream an OCI layout to ``docker load`` (no tar file on disk); returns docker's output."""
    import subprocess
    interrupted = None
    with subprocess.Popen(['docker', 'load'], stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
        try:
            with process.stdin, tarfile.open(fileobj=process.stdin, mode='w|') as archive:
                for path in sorted(Path(view).rglob('*')):
                    archive.add(str(path), path.relative_to(view).as_posix(), recursive=False)
        except BrokenPipeError as error:
            # Docker can reject the stream before EOF. Read its diagnostic below.
            interrupted = error
        process.stdin = None  # the tar stream is closed; communicate must only drain output
        try:
            out, err = process.communicate(timeout=3600)
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
            raise
    if process.returncode:
        raise ValueError('docker load failed: ' + err.decode(errors='replace')[-400:])
    if interrupted is not None:
        raise ValueError('Docker closed the OCI stream before receiving the full layout') from interrupted
    text = out.decode(errors='replace')
    # A loaded image cannot carry labels: the cleanup registry names it (cleanup.py, target images).
    from .cleanup import register
    for line in text.splitlines():
        if line.startswith(('Loaded image:', 'Loaded image ID:')):
            register('images', image=line.split(':', 1)[1].strip(), source=str(view))
    return text


def admit(document, digest, store, *, profile=None, request_id=None, package_id=None, contract_sha256=None,
          lab=None, verify=False, docker=None, recipes=None, native_binary=None):
    """Check a release against a verified blob cache; return a ``factory.admission/1`` receipt.

    Nothing is loaded or started here. ``verify`` rehashes every cached blob (default: trust the
    hash taken on receipt). ``docker`` is a callable like ``_docker_image`` used to resolve an
    engine named only by digest (default: the local Docker, when present).
    For a native reference release, ``native_binary`` supplies the local path
    whose bytes must match the sealed executable digest.
    """
    store = store if isinstance(store, BlobStore) else BlobStore(store)
    problems = []
    if digest_of(document) != digest:
        problems.append('release: the document does not hash to the release digest')
    problems += problems_of(document)
    receipt = dict(schema=ADMISSION, release_digest=digest, request_id=request_id, package_id=package_id,
                   contract_sha256=contract_sha256, lab=lab or {}, profile=profile)
    contract = document.get('contract') or {}
    if contract_sha256 and contract.get('sha256') and contract['sha256'] != contract_sha256:
        problems.append('contract/sha256: the release names another contract than the package')
    # 1. every byte present and verified
    for row in blobs(document):
        if not store.has(row['sha256'], row['size']):
            problems.append(f'blob {row["role"]} {row.get("name")} {row["sha256"][:16]}: missing')
        elif verify and not store.verify(row['sha256'], row['size']):
            problems.append(f'blob {row["role"]} {row.get("name")} {row["sha256"][:16]}: does not match its digest')
    # 2. source provenance against this lab's recipe
    source = document.get('source')
    if source:
        from .lab_build import RECIPES, load_recipes
        recipes = load_recipes() if recipes is None else recipes
        mine = recipes.get(source['recipe']['name'])
        if mine is None and source['recipe']['name'] == 'source-only':
            mine = RECIPES.get('source-only')
        if mine is None:
            problems.append(f'source/recipe: this lab has no recipe {source["recipe"]["name"]!r}')
        elif source['recipe'].get('sha256') and recipe_digest(mine) != source['recipe']['sha256']:
            problems.append(f'source/recipe: this lab\'s {source["recipe"]["name"]} differs from the sealed recipe')
        if not problems and store.has(source['bundle']['sha256']):
            from .lab_build import read_bundle
            inner = read_bundle(store.path(source['bundle']['sha256']))
            if (inner['source']['head_tree'], inner['source']['base_commit']) != (source['head_tree'], source['base_commit']):
                problems.append('source/bundle: holds another tree or base than the release names')
        receipt['source'] = dict(head_tree=source['head_tree'], base_commit=source['base_commit'],
                                 patch_sha256=source['patch']['sha256'])
    # 3. engine: platform, target, image identity, executable
    engine = document.get('engine')
    if engine:
        from .targets import PROFILES
        wanted = PROFILES.get(profile) if profile else None
        requires = engine.get('requires') or {}
        mode = requires.get('execution_mode')
        if mode is not None and (mode != 'native_x86_64' or native_binary is None):
            problems.append('engine/requires/execution_mode: this release needs a native x86-64 worker')
        if 'native_cuda_series' in requires:
            from .lab_compiled_abi import BLUEZONE_NATIVE_CUDA_SERIES
            if (mode != 'native_x86_64' or profile != 'bluezone-sm89'
                    or requires.get('profile') != profile
                    or requires['native_cuda_series'] != BLUEZONE_NATIVE_CUDA_SERIES
                    or requires.get('sm') != '89'
                    or (engine.get('platform') or {}) != {'os': 'linux', 'architecture': 'amd64'}):
                problems.append('engine/requires/native_cuda_series: expected a Bluezone SM89 native CUDA 13.2 release')
        if profile and requires.get('profile') and requires['profile'] != profile:
            problems.append(f'engine/requires/profile: {requires["profile"]} is not this lab ({profile})')
        if wanted:
            arch = (engine.get('platform') or {}).get('architecture')
            if arch and arch != wanted['architecture']:
                problems.append(f'engine/platform: {arch} cannot run on {profile} ({wanted["architecture"]})')
            for key in ('cuda', 'sm'):
                if requires.get(key) and str(requires[key]) != wanted.get(key):
                    problems.append(f'engine/requires/{key}: {requires[key]} is not {profile} ({wanted.get(key)})')
        image = dict(manifest_digest=(engine.get('manifest') or {}).get('digest'),
                     config_digest=(engine.get('config') or {}).get('digest'), platform=engine.get('platform'))
        if engine.get('layers'):
            sha = engine['manifest']['digest'].split(':', 1)[1]
            present = all(store.has(r['digest'].split(':', 1)[1]) for r in [engine['manifest'], engine['config'], *engine['layers']])
            if present:
                manifest = json.loads(store.path(sha).read_bytes())
                listed = [l['digest'] for l in manifest.get('layers', [])]
                if manifest.get('config', {}).get('digest') != engine['config']['digest'] or listed != [l['digest'] for l in engine['layers']]:
                    problems.append('engine/manifest: its config or layers differ from the release')
                config_sha = engine['config']['digest'].split(':', 1)[1]
                if store.has(config_sha):
                    config = json.loads(store.path(config_sha).read_bytes())
                    if engine.get('platform') and config.get('architecture') != engine['platform'].get('architecture'):
                        problems.append('engine/config: architecture differs from the release platform')
                    if config.get('rootfs', {}).get('diff_ids') and len(config['rootfs']['diff_ids']) != len(listed):
                        problems.append('engine/config: layer count differs from the manifest')
            executable = engine.get('executable')
            if executable and present and not problems:
                found = executable_in_layers(store, engine, executable['path'])
                if found is None:
                    problems.append(f'engine/executable: {executable["path"]} not found in the image layers')
                elif found != executable['sha256']:
                    problems.append(f'engine/executable: {executable["path"]} is {found[:16]}, not {executable["sha256"][:16]}')
                else:
                    receipt['executable_sha256'] = found
            image['delivery'] = 'blobs'
        elif native_binary is not None:
            executable = (engine.get('executable') or {}).get('sha256')
            try:
                with open_payload(payload_path(native_binary)) as stream:
                    actual = hashlib.file_digest(stream, 'sha256').hexdigest()
            except (OSError, ValueError):
                actual = None
            if not executable or actual != executable:
                problems.append('engine/executable: the local native binary must match the sealed SHA-256')
            else:
                receipt['executable_sha256'] = actual
                image.update(delivery='native_binary', resolved=True)
        else:
            inspect = docker or _docker_image
            local = None
            mismatch = False
            platform = engine.get('platform') or {}
            index = engine.get('index_digest')
            if index and image['manifest_digest'] and platform.get('os') and platform.get('architecture'):
                requested = '/'.join(platform[key] for key in ('os', 'architecture', 'variant') if platform.get(key))
                # On Docker's containerd store the top-level image ID can be an
                # index digest. Only the selected manifest identifies this platform's bytes.
                local = docker(index) if docker else _docker_image(index, requested)
                if local and (local.get('Descriptor') or {}).get('digest', local.get('Id')) != image['manifest_digest']:
                    mismatch = True
                    local = None
            else:
                for reference in (image['config_digest'], image['manifest_digest']):
                    if reference:
                        local = inspect(reference)
                        if local:
                            break
            if local is None:
                image['delivery'] = 'reference'
                image['resolved'] = False
                problems.append('engine/manifest: the local index selects a different platform manifest' if mismatch
                                else 'engine: image not present on this lab (pull it by digest or ship its layers)')
            else:
                image.update(delivery='reference', resolved=True, local_id=local.get('Id'))
                arch = local.get('Architecture')
                if engine.get('platform') and arch and arch != engine['platform'].get('architecture'):
                    problems.append(f'engine: the local image is {arch}, not {engine["platform"]["architecture"]}')
                if engine.get('executable'):
                    receipt['executable_sha256'] = engine['executable']['sha256']
                    receipt['executable_checked'] = 'stated (image resolved by digest; executable checked at launch)'
        receipt['image'] = image
    # 4. pack: manifest agreement, then the read-only view
    pack = document.get('pack')
    if pack:
        if pack.get('manifest') and store.has(pack['manifest']['sha256']):
            try:
                listed = pack_manifest_members(json.loads(store.path(pack['manifest']['sha256']).read_text(encoding='utf-8')))
                manifest_names = {row['name'] for row in listed}
                members = [dict(name=row['name'], size=row['size'], sha256=row['sha256'], role=row.get('role', 'shard'))
                           for row in pack['members'] if row.get('role', 'shard') == 'shard' or row['name'] in manifest_names]
                # Historical pack_section called all manifest files shards and appended its sidecars separately.
                legacy = [dict(row, role='shard') for row in listed]
                if members not in (listed, legacy):
                    problems.append('pack/manifest: the pack manifest lists other files than the release')
            except (OSError, ValueError) as exc:
                problems.append(f'pack/manifest: {exc}')
        receipt['pack'] = pack_identity(pack)
        if not problems:
            try:
                view = store.view('pack-' + receipt['pack']['sha256'][:32], pack['members'], verify=verify)
                receipt['pack']['view'] = str(view)
            except BlobError as exc:
                problems.append(f'pack: {exc}')
    launch = document.get('launch')
    if launch:
        receipt['launch_digest'] = launch['digest']
        for arm, spec in launch['arms'].items():
            limits = spec.get('limits') or {}
            if limits.get('swap_bytes') not in (None, 0) and profile == 'spark-gb10':
                problems.append(f'launch/arms/{arm}/limits: the Spark runs with zero swap')
    if document.get('workload'):
        receipt['workload'] = [dict(name=a['name'], sha256=a['sha256']) for a in document['workload']['assets']]
    receipt['decision'] = 'refused' if problems else 'admitted'
    receipt['problems'] = problems
    receipt['admission_id'] = 'adm-' + hashlib.sha256(canonical(receipt).encode()).hexdigest()[:32]
    receipt['at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    return receipt


def materialize(document, store, root):
    """Workload assets and the source bundle as plain files under ``root`` (hard links)."""
    root = Path(root)
    placed = {}
    for row in blobs(document):
        if row['role'] in {'workload', 'source'}:
            target = root / row['role'] / safe_relative(row['name'])
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                try:
                    os.link(store.path(row['sha256']), target)
                except OSError:
                    import shutil
                    shutil.copyfile(store.path(row['sha256']), target)
            placed[row['name']] = str(target)
    return placed


# ---- command line -------------------------------------------------------------------------------
def main(argv=None):
    parser = argparse.ArgumentParser(prog='release', description='Make or check a factory.release/1 document.')
    sub = parser.add_subparsers(dest='command', required=True)
    make_cmd = sub.add_parser('make')
    make_cmd.add_argument('--source', help='source bundle (lab_build bundle)')
    make_cmd.add_argument('--pack-manifest', help='factory.pack-manifest/1 file')
    make_cmd.add_argument('--pack', nargs='*', default=[], help='pack member files, in order')
    make_cmd.add_argument('--engine-oci', help='OCI image layout directory of the engine')
    make_cmd.add_argument('--engine-manifest-digest')
    make_cmd.add_argument('--engine-config-digest')
    make_cmd.add_argument('--platform', default='linux/arm64')
    make_cmd.add_argument('--profile', help='target profile, for example spark-gb10')
    make_cmd.add_argument('--executable', help='PATH=SHA256 of the engine executable inside the image')
    make_cmd.add_argument('--launch', help='JSON file: {arm: {argv, env, mounts, limits}}')
    make_cmd.add_argument('--workload', nargs='*', default=[])
    make_cmd.add_argument('--contract', help='contract file (its id and digest are pinned)')
    make_cmd.add_argument('-o', '--output', required=True)
    check = sub.add_parser('check')
    check.add_argument('release')
    args = parser.parse_args(argv)
    if args.command == 'check':
        document = json.loads(Path(args.release).read_text())
        document = document.get('document', document)
        problems = problems_of(document)
        print(json.dumps(dict(digest=digest_of(document), valid=not problems, problems=problems), indent=1))
        return 0 if not problems else 2
    sources = {}
    sections = {}
    if args.source:
        sections['source'] = source_section(args.source)
        sources[sections['source']['bundle']['sha256']] = args.source
    if args.pack_manifest or args.pack:
        sections['pack'], found = pack_section(args.pack, args.pack_manifest)
        sources.update(found)
    if args.engine_oci or args.engine_manifest_digest or args.engine_config_digest:
        from .targets import PROFILES
        requires = dict(profile=args.profile, **{k: PROFILES[args.profile][k] for k in ('cuda', 'sm')}) if args.profile else None
        executable = None
        if args.executable:
            path, _, sha = args.executable.partition('=')
            executable = dict(path=path, sha256=sha)
        sections['engine'], found = engine_section(args.engine_oci, args.platform, requires, executable,
                                                   manifest_digest=args.engine_manifest_digest,
                                                   config_digest=args.engine_config_digest)
        sources.update(found)
    if args.launch:
        sections['launch'] = launch_section(json.loads(Path(args.launch).read_text()))
    if args.workload:
        sections['workload'], found = workload_section(args.workload)
        sources.update(found)
    if args.contract:
        contract = json.loads(Path(args.contract).read_text())
        sections['contract'] = dict(id=contract.get('contract_id') or Path(args.contract).stem,
                                    sha256=hash_file(args.contract)[0])
    document, digest = make(**sections)
    Path(args.output).write_text(json.dumps(dict(digest=digest, document=document), indent=1, sort_keys=True))
    print(json.dumps(dict(digest=digest, blobs=len(blobs(document)),
                          bytes=sum(b['size'] for b in blobs(document))), indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
