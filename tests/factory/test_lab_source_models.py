import hashlib
import json

import pytest

from jiuwenswarm.factory import lab_source_models as models, pack_parts
from test_pack_parts import q2_pack


def _package(subject, recipe='llama-server-cpu', model=None):
    document = {} if model is None else {'subject': {'model': model}}
    return {
        'contract': {'document': document},
        'lab_task': {'arms': {'candidate': {'subject': subject}}},
        'subjects': {subject: {'payload': {'format': 'source-bundle', 'recipe': recipe}}},
    }


def _inventory(root, shards):
    files = [{'name': path.name, 'size': path.stat().st_size,
              'sha256': hashlib.sha256(path.read_bytes()).hexdigest()} for path in shards]
    (root / 'pack.json').write_text(json.dumps({
        'format': 'factory.pack-manifest/1',
        'files': [dict(name=row['name'], bytes=row['size'], sha256=row['sha256']) for row in files],
    }))
    config = root / 'models.json'
    config.write_text(json.dumps({'schema': models.SCHEMA, 'models': {
        'muse-q2-k': {'aliases': ['pinned-muse'], 'manifest': 'pack.json', 'entrypoint': shards[0].name,
                      'launch_args': ['--no-warmup'], 'library_paths': ['lib']},
    }}))
    return config, files


def test_verified_pack_resolves_explicit_pins_and_rejects_changed_files(tmp_path):
    shards = q2_pack(tmp_path)
    config, files = _inventory(tmp_path, shards)
    package = _package('candidate-source', model={'name': 'pinned-muse', 'files': files})
    env = {models.MANIFEST_ENV: str(config), 'FACTORY_LAB_MIMO_MODEL': str(shards[0])}
    subject = models.native_source_subject(package)
    with pytest.raises(models.SourceModelError, match='needs verification'):
        models.resolve_source_model(package, subject, env)

    receipt = models.verify_model(config, 'muse-q2-k')
    selected = models.resolve_source_model(package, subject, env)
    assert selected.model_id == 'muse-q2-k'
    assert selected.path == shards[0]
    assert selected.launch_args == ('--no-warmup',)
    assert selected.library_paths == (str(tmp_path / 'lib'),)
    assert selected.sha256 == receipt['pack_sha256']

    package['release'] = {'document': {'pack': {'first': shards[0].name, 'members': files}}}
    assert models.resolve_source_model(package, subject, env) == selected
    files[1]['sha256'] = '0' * 64
    with pytest.raises(models.SourceModelError, match='sealed release pack'):
        models.resolve_source_model(package, subject, env)
    del package['release']
    with pytest.raises(models.SourceModelError) as mismatch:
        models.resolve_source_model(package, subject, env)
    assert mismatch.value.reason == 'model_identity_mismatch'
    files[1]['sha256'] = hashlib.sha256(shards[1].read_bytes()).hexdigest()
    data = shards[1].read_bytes()
    shards[1].write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    with pytest.raises(models.SourceModelError, match='changed after verification'):
        models.resolve_source_model(package, subject, env)
    with pytest.raises(ValueError, match='does not match the pack SHA-256'):
        models.verify_model(config, 'muse-q2-k')


@pytest.mark.parametrize('pin_field', ['pack_manifest_sha256', 'manifest_sha256'])
def test_native_source_pins_raw_manifest_bytes(tmp_path, pin_field):
    config, _ = _inventory(tmp_path, q2_pack(tmp_path))
    env = {models.MANIFEST_ENV: str(config)}
    receipt = models.verify_model(config, 'muse-q2-k')
    manifest = tmp_path / 'pack.json'
    digest = hashlib.sha256(manifest.read_bytes()).hexdigest()
    model = {'name': 'pinned-muse', pin_field: f' SHA256:{digest.upper()} '}
    package = _package('candidate-source', model=model)

    selected = models.resolve_source_model(package, 'candidate-source', env)
    assert selected.model_id == 'muse-q2-k'
    assert selected.sha256 == receipt['pack_sha256']

    model[pin_field] = receipt['pack_sha256']
    with pytest.raises(models.SourceModelError) as mismatch:
        models.resolve_source_model(package, 'candidate-source', env)
    assert mismatch.value.reason == 'model_identity_mismatch'

    model[pin_field] = digest
    manifest.write_text(json.dumps(json.loads(manifest.read_bytes()), indent=2))
    with pytest.raises(models.SourceModelError) as changed:
        models.resolve_source_model(package, 'candidate-source', env)
    assert changed.value.reason == 'model_identity_mismatch'


def test_verification_requires_all_declared_shards_and_checks_truncation(tmp_path):
    shards = q2_pack(tmp_path)
    config, _ = _inventory(tmp_path, shards[:1])
    with pytest.raises(ValueError, match='all declared GGUF shards'):
        models.verify_model(config, 'muse-q2-k')

    header = pack_parts.header(shards[1])
    shards[1].write_bytes(shards[1].read_bytes()[:header['data_offset']])
    config, _ = _inventory(tmp_path, shards)
    with pytest.raises(ValueError, match='truncated'):
        models.verify_model(config, 'muse-q2-k')


@pytest.mark.parametrize('args', [('-m', 'other.gguf'), ('--model-url=https://example.invalid/other.gguf',),
                                  ('--shard', 'other.gguf'), ('--host', '0.0.0.0')])
def test_local_launch_arguments_cannot_override_the_bound_model_or_listener(tmp_path, args):
    config, files = _inventory(tmp_path, q2_pack(tmp_path))
    models.verify_model(config, 'muse-q2-k')
    inventory = json.loads(config.read_text())
    inventory['models']['muse-q2-k']['launch_args'] = list(args)
    config.write_text(json.dumps(inventory))
    package = _package('candidate-source', model={'name': 'pinned-muse', 'files': files})
    with pytest.raises(models.SourceModelError) as error:
        models.resolve_source_model(package, 'candidate-source', {models.MANIFEST_ENV: str(config)})
    assert error.value.reason == 'model_launch_config_invalid'


def test_legacy_mimo_is_used_only_when_no_model_is_explicit(tmp_path):
    staged = q2_pack(tmp_path)[0]
    env = {'FACTORY_LAB_MIMO_MODEL': str(staged)}
    legacy = _package('mimo')
    assert models.resolve_source_model(legacy, 'mimo', env).launch_args == models.MIMO_ARGS
    explicit = _package('mimo', model={'name': 'another-model', 'files': []})
    with pytest.raises(models.SourceModelError) as missing:
        models.resolve_source_model(explicit, 'mimo', env)
    assert missing.value.reason == 'model_not_staged'
    with pytest.raises(models.SourceModelError) as unsupported:
        models.resolve_source_model(_package('mimo', recipe='llama-cpu-smoke'), 'mimo', env)
    assert unsupported.value.reason == 'recipe_not_supported'


def test_legacy_mimo_selection_changes_when_the_opened_file_changes(tmp_path):
    staged = tmp_path / 'mimo.gguf'
    staged.write_bytes(b'GGUF original')
    env = {'FACTORY_LAB_MIMO_MODEL': str(staged)}
    package = _package('mimo')
    original = models.resolve_source_model(package, 'mimo', env)
    assert models.resolve_source_model(package, 'mimo', env) == original

    staged.write_bytes(b'GGUF updated in place')
    updated = models.resolve_source_model(package, 'mimo', env)
    assert updated.path == original.path
    assert updated != original

    replacement = tmp_path / 'replacement.gguf'
    replacement.write_bytes(staged.read_bytes())
    replacement.replace(staged)
    replaced = models.resolve_source_model(package, 'mimo', env)
    assert replaced.path == updated.path
    assert replaced != updated


def test_native_source_preflight_skips_oci_and_ifbench_routes():
    package = _package('mimo')
    package['release'] = {'document': {'engine': {'manifest': {'sha256': '0' * 64}}}}
    assert models.native_source_subject(package) is None
    package.pop('release')
    package['contract']['document']['extensions'] = {'factory.ifbench': {'bundle': 'benchmark-config'}}
    assert models.native_source_subject(package) is None
