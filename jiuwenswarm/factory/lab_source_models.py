"""Resolve native source-workload weights from operator-verified local packs."""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import platform
import tempfile

from . import lab_build, pack_parts, release
from .blobstore import check_digest, safe_relative


SCHEMA = 'factory.lab-models/1'
MANIFEST_ENV = 'FACTORY_LAB_MODELS_MANIFEST'
MIMO_ARGS = ('--cpu-moe', '--load-mode', 'mmap', '--fit', 'off', '--no-warmup',
             '--cache-ram', '0', '-t', '8', '-tb', '8')
# The adapter supplies model identity, the loopback listener, and sealed workload settings.
RESERVED_ARGS = frozenset({
    '-m', '-mu', '-dr', '-hf', '-hfr', '-hff', '-hft', '-md', '-hfd', '-hfrd',
    '--model', '--model-url', '--docker-repo', '--hf-repo', '--hf-file', '--hf-token', '--models-dir', '--models-preset',
    '--ple', '--shard', '--mmproj', '--mmproj-url',
    '--model-draft', '--spec-draft-model', '--hf-repo-draft', '--spec-draft-hf',
    '--lora', '--lora-scaled', '--control-vector', '--control-vector-scaled',
    '--host', '--port', '-c', '--ctx-size', '-ngl', '--gpu-layers', '--n-gpu-layers', '-np', '--parallel',
})


class SourceModelError(ValueError):
    def __init__(self, reason, message):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class SourceModel:
    model_id: str
    path: Path
    launch_args: tuple[str, ...]
    library_paths: tuple[str, ...]
    sha256: str | None
    legacy_file_identity: tuple[int, ...] | None = None


def native_source_subject(package):
    """Identify the native single-arm route from the sealed package, before fetching it."""
    contract = package['contract']['document']
    ifbench = (contract.get('extensions') or {}).get('factory.ifbench') or {}
    if isinstance(ifbench, dict) and (ifbench.get('bundle') or ifbench.get('config')):
        return None
    engine = ((package.get('release') or {}).get('document') or {}).get('engine') or {}
    if isinstance(engine, dict) and engine.get('manifest'):
        return None
    sources = {name for name, item in package.get('subjects', {}).items()
               if (item.get('payload') or {}).get('format') == 'source-bundle'}
    if not sources:
        return None
    arms = package['lab_task']['arms']
    if len(arms) != 1 or next(iter(arms.values()))['subject'] not in sources:
        raise SourceModelError('unsupported_source_arms', 'Native source evaluation requires one source candidate arm')
    return next(iter(arms.values()))['subject']


def _requested_model(package):
    return (package['contract']['document'].get('subject') or {}).get('model') or {}


def _release_pack(package):
    return ((package.get('release') or {}).get('document') or {}).get('pack') or {}


def requested_source_model(package, subject):
    return _requested_model(package).get('name') or subject


def _strings(value):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError('Expected a list of nonempty strings')
    return tuple(value)


def _configured_models(path):
    document = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(document, dict) or document.get('schema') != SCHEMA or not isinstance(document.get('models'), dict):
        raise ValueError('Expected a factory.lab-models/1 model inventory')
    models = document['models']
    names = {}
    for key, entry in models.items():
        if not key or not isinstance(entry, dict):
            raise ValueError('Each model needs an identifier and a configuration object')
        for name in (key, *_strings(entry.get('aliases', []))):
            if name in names:
                raise ValueError('Model identifiers and aliases must be unique')
            names[name] = key
    return models, names


def _pack(config, entry):
    manifest = config.parent / entry['manifest']
    root = release.payload_path(config.parent / entry.get('root', manifest.parent), directory=True)
    section, _ = release.pack_section(manifest=manifest, root=root)
    files = {row['name']: (row, release.payload_path(root / row['name'], root)) for row in section['members']}
    if len(files) != len(section['members']):
        raise ValueError('Weight pack names must be unique')
    entrypoint = safe_relative(entry['entrypoint'])
    return files, entrypoint, release.pack_identity(section)


def _file_identity(stream):
    info = os.fstat(stream.fileno())
    return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def _fingerprint(path):
    with release.open_payload(path) as stream:
        return list(_file_identity(stream))


def _verification_path(config, model_id):
    return config.with_name(f'.{config.name}.{release.digest_of(model_id)}.verified.json')


def _check_shards(files, entrypoint):
    headers = {name: pack_parts.header(path) for name, (_, path) in files.items()
               if name.lower().endswith('.gguf')}
    first = headers.get(entrypoint)
    if first is None:
        raise ValueError('The entrypoint must name a GGUF member of the pack')
    declared = first['metadata'].get('split.count', 1)
    if not isinstance(declared, int) or declared < 1 or len(headers) != declared:
        raise ValueError('The pack does not contain all declared GGUF shards')
    if declared > 1:
        split_numbers = {header['metadata'].get('split.no') for header in headers.values()}
        counts = {header['metadata'].get('split.tensors.count') for header in headers.values()}
        suffix = f'-00001-of-{declared:05d}.gguf'
        prefix = entrypoint.removesuffix(suffix)
        if (prefix == entrypoint or first['metadata'].get('split.no') != 0
                or split_numbers != set(range(declared))
                or any(header['metadata'].get('split.count') != declared for header in headers.values())
                or any(name != f'{prefix}-{header["metadata"]["split.no"] + 1:05d}-of-{declared:05d}.gguf'
                       for name, header in headers.items())
                or counts != {sum(len(header['tensors']) for header in headers.values())}):
            raise ValueError('GGUF shard metadata is inconsistent')
    for header in headers.values():
        if any(header['data_offset'] + offset >= header['size'] for _, _, _, offset in header['tensors']):
            raise ValueError('A GGUF shard is truncated')
    if not any(header['tensors'] for header in headers.values()):
        raise ValueError('The GGUF pack has no tensors')


def verify_model(config, name):
    """Verify staged bytes once and publish a receipt bound to current file identities."""
    config = Path(config).expanduser().resolve()
    models, names = _configured_models(config)
    model_id = names[name]
    entry = models[model_id]
    files, entrypoint, identity = _pack(config, entry)
    before = {filename: _fingerprint(path) for filename, (_, path) in files.items()}
    _check_shards(files, entrypoint)
    for row, path in files.values():
        with release.open_payload(path) as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != check_digest(row['sha256']):
                raise ValueError('A staged file does not match the pack SHA-256')
    if before != {filename: _fingerprint(path) for filename, (_, path) in files.items()}:
        raise ValueError('A staged file changed while being verified')
    receipt = dict(pack_sha256=identity['sha256'], entrypoint=entrypoint, files=before)
    destination = _verification_path(config, model_id)
    with tempfile.NamedTemporaryFile(mode='w', dir=config.parent, encoding='utf-8', delete=False) as output:
        temporary = Path(output.name)
        try:
            json.dump(receipt, output)
            output.flush()
            os.fsync(output.fileno())
            temporary.replace(destination)
        finally:
            temporary.unlink(missing_ok=True)
    return receipt


def _require_recipe(package, subject, environ):
    recipe_name = (package.get('subjects', {}).get(subject, {}).get('payload') or {}).get('recipe')
    if not recipe_name:
        raise SourceModelError('recipe_not_supported', 'Native source bundle has no build recipe')
    try:
        extra = environ.get('FACTORY_LAB_RECIPES')
        recipes = lab_build.load_recipes(extra) if extra else lab_build.RECIPES
        recipe = recipes.get(recipe_name) or {}
        machines = recipe.get('machine')
        if Path(recipe.get('executable', '')).name == 'llama-server' and (not machines or platform.machine() in machines):
            return
    except (AttributeError, OSError, TypeError, ValueError):
        raise SourceModelError('recipe_not_supported', 'Native source build recipes could not be read') from None
    raise SourceModelError('recipe_not_supported', 'Native source recipe cannot run a compatible llama-server')


def _legacy_model(package, subject, environ):
    if subject != 'mimo' or _requested_model(package) or _release_pack(package):
        raise SourceModelError('model_not_staged', 'The requested model is absent from the verified local inventory')
    value = environ.get('FACTORY_LAB_MIMO_MODEL')
    if not value:
        raise SourceModelError('model_not_configured', 'Configure a verified MiMo pack or FACTORY_LAB_MIMO_MODEL')
    try:
        path = release.payload_path(value)
        with release.open_payload(path) as stream:
            if stream.read(4) != pack_parts.GGUF_MAGIC:
                raise ValueError('Not a GGUF')
            identity = _file_identity(stream)
    except (OSError, ValueError) as exc:
        raise SourceModelError('model_unreadable', 'The legacy MiMo GGUF cannot be opened') from exc
    return SourceModel(subject, path, MIMO_ARGS, ('/usr/local/cuda/lib64',), None, legacy_file_identity=identity)


def resolve_source_model(package, subject, environ=None):
    """Resolve a sealed request without substituting a different model on a mismatch."""
    environ = os.environ if environ is None else environ
    _require_recipe(package, subject, environ)
    config_name = environ.get(MANIFEST_ENV)
    if not config_name:
        return _legacy_model(package, subject, environ)
    config = Path(config_name).expanduser().resolve()
    name = requested_source_model(package, subject)
    try:
        models, names = _configured_models(config)
    except (OSError, ValueError):
        raise SourceModelError('model_inventory_invalid', 'The local model inventory is invalid or unreadable') from None
    if name not in names:
        return _legacy_model(package, subject, environ)
    model_id = names[name]
    entry = models[model_id]
    try:
        files, entrypoint, identity = _pack(config, entry)
        expected = {filename: _fingerprint(path) for filename, (_, path) in files.items()}
        receipt = json.loads(_verification_path(config, model_id).read_text(encoding='utf-8'))
        path = files[entrypoint][1]
        flags = _strings(entry.get('launch_args', []))
        library_paths = tuple(str((config.parent / item).resolve()) for item in _strings(entry.get('library_paths', [])))
    except (KeyError, OSError, TypeError, ValueError):
        raise SourceModelError('model_not_verified', 'The staged model pack is unavailable or needs verification') from None
    if receipt != dict(pack_sha256=identity['sha256'], entrypoint=entrypoint, files=expected):
        raise SourceModelError('model_not_verified', 'The staged model pack changed after verification')
    if any(arg.partition('=')[0] in RESERVED_ARGS for arg in flags):
        raise SourceModelError('model_launch_config_invalid', 'Local launch arguments override a sealed model or workload setting')
    sealed_pack = _release_pack(package)
    if sealed_pack:
        observed = {name: (row['size'], row['sha256']) for name, (row, _) in files.items()}
        sealed = {row['name']: (row['size'], row['sha256']) for row in sealed_pack['members']}
        if observed != sealed or (sealed_pack.get('first') and sealed_pack['first'] != entrypoint):
            raise SourceModelError('model_identity_mismatch', 'The staged model does not match the sealed release pack')
    requested = _requested_model(package)
    for field in ('pack_manifest_sha256', 'manifest_sha256'):
        pinned = requested.get(field)
        if pinned is not None and (not isinstance(pinned, str)
                                   or pinned.strip().lower().removeprefix('sha256:') != identity['manifest_sha256']):
            raise SourceModelError('model_identity_mismatch', 'The staged manifest does not match the sealed contract')
    for pin in requested.get('files', []):
        row, _ = files.get(pin['name'], ({}, None))
        if row.get('size') != pin['size'] or (pin.get('sha256') and row.get('sha256') != pin['sha256']):
            raise SourceModelError('model_identity_mismatch', 'The staged model does not match the sealed contract files')
    return SourceModel(model_id, path, flags, library_paths, identity['sha256'])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('model', help='configured model identifier or alias to verify')
    parser.add_argument('--manifest', default=os.environ.get(MANIFEST_ENV))
    args = parser.parse_args()
    if not args.manifest:
        parser.error(f'set {MANIFEST_ENV} or pass --manifest')
    try:
        receipt = verify_model(args.manifest, args.model)
    except (KeyError, OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(dict(model=args.model, pack_sha256=receipt['pack_sha256'], files=len(receipt['files']))))


if __name__ == '__main__':
    main()
