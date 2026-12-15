import io
import json
import subprocess
import sys

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import api
from jiuwenswarm.factory.inspector import Inspector
from jiuwenswarm.factory.scheduler_brief import ccs_root


def init_repo(path):
    path.mkdir(parents=True)
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    subprocess.run([
        'git', '-C', str(path), '-c', 'user.name=Test', '-c', 'user.email=test@example.com',
        '-c', 'commit.gpgsign=false', 'commit', '-qm', f'Initial commit for {path}', '--allow-empty',
    ], check=True)
    return subprocess.check_output(['git', '-C', str(path), 'rev-parse', 'HEAD'], text=True).strip()


@pytest.fixture
def inspect_source(tmp_path, monkeypatch):
    root = tmp_path / 'agent-workspace' / 'llama.cpp'
    commit = init_repo(root)
    inspector = Inspector(tmp_path)
    monkeypatch.setattr(inspector, 'docker', lambda *args: subprocess.CompletedProcess(args, 1))
    packet = {'resources': {'checkout': {'kind': 'workspace', 'path': str(root)}}}

    def inspect(subpath):
        return inspector.inspect({'source': 'checkout', 'subpath': subpath}, packet)

    return root, commit, inspect


def test_inspector_accepts_redundant_workspace_basename(inspect_source):
    root, commit, inspect = inspect_source
    assert inspect(root.name)['source']['commit'] == commit
    nested_commit = init_repo(root / 'src' / 'vendor')
    assert inspect(f'{root.name}/src/vendor')['source']['commit'] == nested_commit
    with pytest.raises(ValueError, match='subpath must name the repository root'):
        inspect(f'{root.name}/src')


def test_inspector_prefers_existing_same_named_directory(inspect_source):
    root, _, inspect = inspect_source
    nested_commit = init_repo(root / root.name)
    assert inspect(root.name)['source']['commit'] == nested_commit


@pytest.mark.parametrize(('subpath', 'message'), [
    ('../outside', 'source must remain in workspace'),
    ('absolute', 'subpath must be relative'),
    ('llama.cpp/../llama.cpp', 'source must remain in workspace'),
    ('escape', 'source must remain in workspace'),
    ('llama.cpp/escape', 'source must remain in workspace'),
])
def test_inspector_rejects_traversal_absolute_paths_and_symlink_escapes(inspect_source, subpath, message):
    root, _, inspect = inspect_source
    outside = root.parent / 'outside'
    init_repo(outside)
    (root / 'escape').symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match=message):
        inspect(str(outside) if subpath == 'absolute' else subpath)


@pytest.mark.parametrize('dangling', [False, True])
def test_inspector_does_not_normalize_over_a_same_named_symlink(inspect_source, dangling):
    root, _, inspect = inspect_source
    outside = root.parent / 'outside'
    if not dangling:
        init_repo(outside)
    (root / root.name).symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match='source must remain in workspace'):
        inspect(root.name)


def test_observation_publish_rejects_unknown_fields_with_schema_hint(store, monkeypatch, capsys):
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 't')
    monkeypatch.setattr(sys, 'argv', [api.__name__, 'evidence.publish'])

    def publish(record):
        packet = {'inputs': {'type': 'observation', 'record': record}}
        monkeypatch.setattr(sys, 'stdin', io.StringIO(json.dumps(packet)))
        api.main()
        return json.loads(capsys.readouterr().out)

    payload = {'summary': 'one', 'text': 'two', 'hypothesis': 'three'}
    cursor = store.get_task('t')['evidence_cursor']
    invalid = publish({'kind': 'note', **payload})
    assert invalid['outcome'] == 'error'
    assert invalid['error']['code'] == 'INVALID_INPUT'
    message = invalid['error']['message']
    assert 'Unknown record fields: hypothesis, summary, text' in message
    assert ('Allowed top-level fields: confidence, created, error, kind, limitations, obs_id, '
            'source_artifacts, task_id, values.' in message)
    assert 'Nest payload fields inside "values"' in message
    assert '{"kind": "<str>", "values": {...}}' in message
    reserved = publish({'kind': 'note', 'host_run': {}})
    assert reserved['outcome'] == 'error'
    assert reserved['error']['code'] == 'SCOPE_DENIED'
    assert store.get_task('t')['evidence_cursor'] == cursor

    valid = publish({'kind': 'note', 'values': payload})
    assert valid['outcome'] == 'ok'
    assert valid['outputs']['values'] == payload


@pytest.mark.parametrize(
    ('capability', 'inputs', 'missing', 'required'),
    [
        ('verify_executable', {'node_id': 'source'}, ['measurement_id'], ['measurement_id', 'node_id']),
        ('inspect', {'subpath': '.'}, ['source'], ['source']),
    ],
)
def test_missing_input_diagnostic_lists_required_and_provided_ports(
    tmp_path, capability, inputs, missing, required,
):
    host = Host(tmp_path / 'ccstore')
    release = host.seal(ccs_root() / 'engine_inspector')
    receipt = host.call(release, capability, inputs, grants=['workspace.read', 'process.exec'])
    assert receipt['state'] == 'blocked'
    assert receipt['reason'] == 'INVALID_INPUT'
    diagnostic, = receipt['diagnostics']
    assert diagnostic['code'] == 'INVALID_INPUT'
    assert diagnostic['message'] == (
        f'Missing input ports: {missing}. Required input ports: {required}. '
        f'Provided input keys: {sorted(inputs)}.'
    )


def test_verify_source_accepts_a_single_pin_or_citation_and_checks_fresh_head(store, monkeypatch):
    checkout = store.home / 'agent-workspace' / 'src'
    commit = init_repo(checkout)
    store.create_task(dict(task_id='pinned', objective='inspect',
                           source=dict(subpath='src', pre_integration_commit=commit)))
    store.create_task(dict(task_id='legacy', objective='inspect', source=dict(subpath='src')))
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    host = Host(store.home / 'ccstore')
    release = host.seal(ccs_root() / 'engine_inspector')

    def verify(task, **inputs):
        monkeypatch.setenv('FACTORY_TASK_ID', task)
        receipt = host.call(release, 'verify_source', inputs, grants=['workspace.read', 'process.exec'])
        return receipt['outputs']

    assert verify('legacy', expected_commit=commit)['done']
    assert verify('pinned', observed_commit=commit)['done']
    assert not verify('legacy', observed_commit=commit)['done']
    assert not verify('pinned', expected_commit=commit, observed_commit='a' * 40)['done']
    assert not verify('pinned', expected_commit='a' * 40)['done']
    (checkout / 'untracked').write_text('dirty', encoding='utf-8')
    assert not verify('pinned', commit=commit)['done']
