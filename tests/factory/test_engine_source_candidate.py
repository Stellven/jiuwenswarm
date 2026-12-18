"""Regression coverage for Factory source CC admission and standard Lab replay."""

import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import engine_source_candidate as candidate, lab_build


def _git(checkout, *args):
    return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()


@pytest.fixture
def enrolled_parent(tmp_path):
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    _git(checkout, 'init', '-q')
    source = checkout / 'common'
    source.mkdir()
    main = source / 'ngram-mod.cpp'
    main.write_text('int fast_path() { return 1; }\n')
    (source / 'ngram-cache.cpp').write_text('int alpha = 0;\nint beta = 0;\n')
    (source / 'symlink.cpp').symlink_to(main.name)
    _git(checkout, 'add', '.')
    _git(checkout, '-c', 'user.name=Test', '-c', 'user.email=test@example.invalid',
         'commit', '-m', 'test base')
    base = _git(checkout, 'rev-parse', 'HEAD')
    main.write_text('int fast_path() { return 2; }\n')
    bundle = tmp_path / 'parent.tar'
    parent = lab_build.make_bundle(checkout, base, bundle, repository='https://example.invalid/llama',
                                   include_base=True)
    inputs = {}
    for name in ('model', 'workloads', 'reference'):
        path = tmp_path / name
        path.write_text(name)
        inputs.update({name: str(path), f'{name}_sha256': lab_build.sha256_file(path)})
    config = {
        **inputs, 'root': str(tmp_path / 'parent-worker'), 'cache': str(tmp_path / 'parent-cache'),
        'bundle': str(bundle), 'bundle_sha256': parent['sha256'], 'head_tree': parent['head_tree'],
        'cuda': str(tmp_path / 'cuda'), 'lock_dir': str(tmp_path / 'locks'),
        'gpu_uuid': 'GPU-00000000-0000-0000-0000-000000000001', 'gpu_index': 0, 'reference_index': 0,
        'repeats': 2, 'switches': {'LLAMA_LOG_COLORS': '0'},
    }
    config_path = tmp_path / 'worker.json'
    config_path.write_text(json.dumps(config))
    kwargs = {'parent_config_sha256': lab_build.sha256_file(config_path)}
    context = candidate.source_context(config_path, 'common/ngram-mod.cpp', **kwargs)
    cc = {
        'schema': candidate.CC_SCHEMA, 'parent_head_tree': context['parent_head_tree'],
        'edits': [{'path': context['path'], 'before_sha256': context['before_sha256'],
                   'before': 'return 2;', 'after': 'return 3;'}],
    }
    return config_path, config, cc, kwargs


def test_bounded_cc_seals_a_replayable_lab_bundle(tmp_path, enrolled_parent):
    config_path, config, cc, kwargs = enrolled_parent
    directory = tmp_path / 'candidate'
    receipt = candidate.seal_candidate(config_path, cc, directory, **kwargs)
    assert candidate.seal_candidate(config_path, cc, directory, **kwargs) == receipt
    assert candidate.verify_candidate(config_path, cc, directory, **kwargs) == receipt
    assert receipt['parent_head_tree'] == config['head_tree'] != receipt['head_tree']
    assert receipt['parent_bundle_sha256'] == lab_build.sha256_file(config['bundle'])

    worker = json.loads((directory / candidate.CONFIG_FILE).read_bytes())
    assert worker['root'] == str(directory / 'worker')
    assert worker['cache'] == str(directory / 'cache')
    assert worker['head_tree'] == receipt['head_tree']
    bundle = Path(worker['bundle'])
    assert worker['bundle_sha256'] == lab_build.sha256_file(bundle)
    assert all(worker[key] == config[key] for key in config.keys() - {'root', 'cache', 'head_tree', 'bundle',
                                                                     'bundle_sha256'})
    files = tmp_path / 'members'
    manifest = lab_build._unpack(bundle, files)
    parent = lab_build.read_bundle(config['bundle'])
    assert manifest['recipe'] == parent['recipe']
    assert manifest['source']['base_bundle'] == parent['source']['base_bundle']
    checkout = tmp_path / 'lab-checkout'
    mirror = lab_build._mirror(tmp_path / 'lab-mirror', manifest['source'], files, {})
    lab_build._checkout(mirror, manifest['source'], files, checkout, {})
    assert (checkout / 'common/ngram-mod.cpp').read_text() == 'int fast_path() { return 3; }\n'
    assert (tmp_path / 'checkout/common/ngram-mod.cpp').read_text() == 'int fast_path() { return 2; }\n'
    assert receipt['edits'][0]['after_sha256'] == lab_build.sha256_file(checkout / 'common/ngram-mod.cpp')


@pytest.mark.parametrize(('overrides', 'message'), [
    ({'path': 'src/../CMakeLists.txt'}, 'tracked C\\+\\+'),
    ({'path': 'common/symlink.cpp'}, 'tracked regular'),
    ({'after': 'return system("test");'}, 'capability scope'),
    ({'after': '#include <cstdlib>'}, 'preprocessor'),
    ({'before': 'return 1;'}, 'exactly once'),
    ({'before_sha256': '0' * 64}, 'SHA-256 pin'),
    ({'after': 'return 2;'}, 'change inference code'),
])
def test_rejects_out_of_scope_source_edits(tmp_path, enrolled_parent, overrides, message):
    config_path, _, cc, kwargs = enrolled_parent
    cc['edits'][0].update(overrides)
    directory = tmp_path / 'rejected'
    with pytest.raises(ValueError, match=message):
        candidate.seal_candidate(config_path, cc, directory, **kwargs)
    assert not (directory / candidate.BUNDLE_FILE).exists()
    assert not (directory / candidate.RECEIPT_FILE).exists()


def test_rejects_ambiguous_anchors_and_changed_candidate_receipts(tmp_path, enrolled_parent):
    config_path, _, cc, kwargs = enrolled_parent
    directory = tmp_path / 'candidate'
    receipt = candidate.seal_candidate(config_path, cc, directory, **kwargs)
    context = candidate.source_context(config_path, 'common/ngram-cache.cpp', **kwargs)
    ambiguous = {**cc, 'edits': [
        {'path': context['path'], 'before_sha256': context['before_sha256'], 'before': '= 0', 'after': '= 1'},
    ]}
    with pytest.raises(ValueError, match='exactly once'):
        candidate.seal_candidate(config_path, ambiguous, tmp_path / 'ambiguous', **kwargs)
    conflicting = {**cc, 'edits': [{**cc['edits'][0], 'after': 'return 4;'}]}
    with pytest.raises(ValueError, match='exact replay'):
        candidate.seal_candidate(config_path, conflicting, directory, **kwargs)
    assert candidate.verify_candidate(config_path, cc, directory, **kwargs) == receipt
    bundle = directory / candidate.BUNDLE_FILE
    bundle.chmod(0o600)
    with bundle.open('ab') as stream:
        stream.write(b'changed')
    with pytest.raises(ValueError, match='source.tar differs'):
        candidate.verify_candidate(config_path, cc, directory, **kwargs)
