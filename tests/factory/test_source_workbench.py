"""Real local Git/files/CC transport; no shell agent, build, remote or GPU work."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.source_workbench import MAX_FILE_BYTES
from jiuwenswarm.factory.store import ScopeDenied, Store

ROOT = Path(__file__).resolve().parents[2]


def git(root, *args):
    return subprocess.check_output(['git', '-C', str(root), *args], text=True).strip()


@pytest.fixture
def owned(tmp_path):
    with Store(tmp_path / 'factory') as store:
        root = store.home / 'agent-workspace' / 'engine'
        root.mkdir(parents=True)
        git(root, 'init', '-q')
        git(root, 'config', 'user.name', 'Test')
        git(root, 'config', 'user.email', 'test@localhost')
        (root / 'CMakeLists.txt').write_text('project(original)\n')
        git(root, 'add', 'CMakeLists.txt')
        git(root, 'commit', '-qm', 'initial')
        store.create_task(dict(task_id='task', objective='Construct source', source={'subpath': 'engine'},
            allowed_effects=['process.exec', 'workspace.write'], constraints={'local_commits': True}))
        yield store, root


def call(store, operation, **inputs):
    return dispatch(store.scoped('task'), 'task', 'source_workbench.' + operation,
                    {'inputs': inputs})['result']


def test_read_write_commit_preserves_other_changes_and_refuses_stale_inputs(owned):
    store, root = owned
    inspected = call(store, 'inspect')
    before = call(store, 'read', path='CMakeLists.txt')
    assert before['text'] == 'project(original)\n'
    changed = call(store, 'write', path='CMakeLists.txt', text='project(candidate)\n', expected_sha256=before['sha256'])
    with pytest.raises(ValueError, match='Source changed'):
        call(store, 'write', path='CMakeLists.txt', text='stale', expected_sha256=before['sha256'])
    call(store, 'write', path='tools/oracle.txt', text='keep unstaged\n', expected_sha256=None)
    committed = call(store, 'localcommit', paths=['CMakeLists.txt'], message='candidate source', expected_head=inspected['head'])
    assert committed['commit'] == git(root, 'rev-parse', 'HEAD')
    assert committed['parent'] == inspected['head'] and committed['pushed'] is False
    assert git(root, 'show', 'HEAD:CMakeLists.txt') == 'project(candidate)'
    assert 'tools/' in committed['status']
    assert changed['sha256'] == hashlib.sha256(b'project(candidate)\n').hexdigest()
    with pytest.raises(ValueError, match='HEAD changed'):
        call(store, 'localcommit', paths=['tools/oracle.txt'], message='stale head', expected_head=inspected['head'])


@pytest.mark.parametrize('path', ['../outside', '/tmp/outside', '.git/config', 'a/../b', 'a/.git/config', 'a\\b'])
def test_metadata_and_path_escape_are_refused(owned, path):
    store, _ = owned
    with pytest.raises((ScopeDenied, ValueError)):
        call(store, 'write', path=path, text='escape', expected_sha256=None)


def test_symlink_hardlink_and_oversized_files_are_refused(owned, tmp_path):
    store, root = owned
    outside = tmp_path / 'outside'
    outside.mkdir()
    target = outside / 'secret'
    target.write_text('unchanged')
    (root / 'link').symlink_to(outside, target_is_directory=True)
    (root / 'file-link').symlink_to(target)
    os.link(target, root / 'hardlink')
    for path in ['link/secret', 'file-link', 'hardlink']:
        with pytest.raises((ScopeDenied, OSError)):
            call(store, 'write', path=path, text='escape', expected_sha256=None)
    assert target.read_text() == 'unchanged'
    with pytest.raises(ValueError, match='1 MiB'):
        call(store, 'write', path='large', text='x' * (MAX_FILE_BYTES + 1), expected_sha256=None)
    (root / 'large').write_bytes(b'x' * (MAX_FILE_BYTES + 1))
    with pytest.raises(ScopeDenied):
        call(store, 'read', path='large')


def test_commit_does_not_execute_filters_hooks_or_signing(owned, tmp_path):
    store, root = owned
    marker = tmp_path / 'executed'
    hook = root / '.git/hooks/pre-commit'
    hook.write_text('#!/bin/sh\ntouch ' + str(marker) + '\nexit 1\n')
    hook.chmod(0o755)
    git(root, 'config', 'filter.evil.clean', 'touch ' + str(marker))
    git(root, 'config', 'filter.evil.process', 'touch ' + str(marker))
    git(root, 'config', 'filter.evil.required', 'true')
    git(root, 'config', 'commit.gpgsign', 'true')
    git(root, 'config', 'gpg.program', str(marker))
    (root / '.gitattributes').write_text('*.txt filter=evil\n')
    before = call(store, 'inspect')
    call(store, 'write', path='new.txt', text='raw source\n', expected_sha256=None)
    result = call(store, 'localcommit', paths=['new.txt'], message='safe plumbing', expected_head=before['head'])
    assert result['commit'] != before['head']
    assert not marker.exists()
    assert git(root, 'show', 'HEAD:new.txt') == 'raw source'


def test_authority_and_foreign_task_scope_are_required(owned):
    store, root = owned
    store.create_task(dict(task_id='foreign', objective='foreign', source={'subpath':'engine'},
        allowed_effects=['workspace.write'], constraints={'local_commits':True}))
    with pytest.raises(ScopeDenied):
        dispatch(store.scoped('task', ['foreign']), 'foreign', 'source_workbench.inspect', {'inputs':{}})
    for task_id, effects, constraints in [('no-write', [], {'local_commits':True}),
                                           ('no-commit', ['workspace.write'], {})]:
        store.create_task(dict(task_id=task_id, objective='unauthorized', source={'subpath':'engine'},
            allowed_effects=effects, constraints=constraints))
        with pytest.raises(ScopeDenied):
            dispatch(store.scoped(task_id), task_id, 'source_workbench.inspect', {'inputs':{}})


def test_native_read_only_workbench_needs_no_commit_or_write_authority(owned, tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host

    store, root = owned
    store.create_task(dict(task_id='inspect-only', objective='Read source', source={'subpath': 'engine'},
                           allowed_effects=['process.exec', 'workspace.read']))
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'inspect-only')
    monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    host = Host(tmp_path / 'read-ccstore', python=sys.executable,
                session_grants=['process.exec', 'workspace.read'])
    release = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/source_workbench')
    index = root / '.git' / 'index'
    index_mtime = index.stat().st_mtime_ns
    inspected = host.call(release, 'inspect', {})
    read = host.call(release, 'read', {'path': 'CMakeLists.txt'})
    assert inspected['state'] == 'succeeded'
    assert read['outputs']['result']['text'] == 'project(original)\n'
    assert index.stat().st_mtime_ns == index_mtime
    with pytest.raises(ScopeDenied, match='requires local_commits and workspace.write'):
        dispatch(store.scoped('inspect-only'), 'inspect-only', 'source_workbench.write',
                 {'inputs': {'path': 'CMakeLists.txt', 'text': 'denied', 'expected_sha256': None}})
    with pytest.raises((ScopeDenied, OSError)):
        dispatch(store.scoped('inspect-only'), 'inspect-only', 'source_workbench.read',
                 {'inputs': {'path': '../outside'}})


def test_existing_staged_changes_are_not_hidden_in_commit(owned):
    store, root = owned
    (root / 'staged').write_text('retain')
    git(root, 'add', 'staged')
    head = git(root, 'rev-parse', 'HEAD')
    with pytest.raises(ScopeDenied, match='staged changes'):
        call(store, 'localcommit', paths=['CMakeLists.txt'], message='do not hide staged work', expected_head=head)
    assert git(root, 'rev-parse', 'HEAD') == head
    assert git(root, 'diff', '--cached', '--name-only') == 'staged'


def test_bounded_file_listing_and_read_pages(owned):
    store, _ = owned
    call(store, 'write', path='nested/probe.txt', text='abcdef', expected_sha256=None)
    page = call(store, 'read', path='nested/probe.txt', offset=2, limit=2)
    assert page['text'] == 'cd' and page['next_offset'] == 4
    listed = call(store, 'inspect', prefix='nested/', limit=1)
    assert listed['files'] == ['nested/probe.txt']
    with pytest.raises(ValueError):
        call(store, 'read', path='nested/probe.txt', limit=MAX_FILE_BYTES)


def test_actual_native_cc_transport_without_agent_shell(owned, tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    store, root = owned
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    host = Host(tmp_path / 'ccstore', python=sys.executable,
                session_grants=['process.exec', 'workspace.write'])
    release = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/source_workbench')
    inspected = host.call(release, 'inspect', {})
    assert inspected['state'] == 'succeeded', inspected
    wrote = host.call(release, 'write', {'path':'probe.txt', 'text':'candidate\n', 'expected_sha256':None})
    assert wrote['state'] == 'succeeded', wrote
    edited = host.call(release, 'edit', {'path':'probe.txt',
        'replacements':[{'old':'candidate', 'new':'edited candidate'}],
        'expected_sha256':wrote['outputs']['result']['sha256'],
        'result_sha256':hashlib.sha256(b'edited candidate\n').hexdigest()})
    assert edited['state'] == 'succeeded', edited
    committed = host.call(release, 'localcommit', {'paths':['probe.txt'], 'message':'native construction',
        'expected_head':inspected['outputs']['result']['head']})
    assert committed['state'] == 'succeeded', committed
    assert git(root, 'show', 'HEAD:probe.txt') == 'edited candidate'


def test_native_workbench_uses_the_bound_parallel_worktree(owned, tmp_path, monkeypatch):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory.parallel import _register, worktree_root

    store, root = owned
    task_id = 'parallel'
    store.create_task(dict(task_id=task_id, objective='Construct isolated source', source={'subpath': 'engine'},
        allowed_effects=['process.exec', 'workspace.read', 'workspace.write'],
        constraints={'local_commits': True, 'parallel': {'max_nodes': 2, 'worktrees': True}}))
    folder = worktree_root(store.home) / task_id
    folder.mkdir(parents=True)
    left, right = folder / 'left-fixture', folder / 'right-fixture'
    head = git(root, 'rev-parse', 'HEAD')
    for key, checkout in [('left', left), ('right', right)]:
        git(root, 'worktree', 'add', '--detach', str(checkout), head)
        _register(store.home, checkout, task_id, key)

    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', task_id)
    monkeypatch.setenv('FACTORY_NODE_ID', 'left')
    monkeypatch.setenv('FACTORY_WORKSPACE', str(left))
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    host = Host(tmp_path / 'ccstore', python=sys.executable,
                session_grants=['process.exec', 'workspace.read', 'workspace.write'])
    release = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/source_workbench')
    candidate = host.call(release, 'write', {'path': 'probe.txt', 'text': 'candidate\n', 'expected_sha256': None})
    assert candidate['state'] == 'succeeded', candidate
    assert (left / 'probe.txt').read_text() == 'candidate\n'
    assert not (right / 'probe.txt').exists() and not (root / 'probe.txt').exists()

    checked = host.call(release, 'verify_change', {'checkout': str(left)})
    assert checked['outputs']['done'], checked
    unbound = host.call(release, 'verify_change', {'checkout': str(right)})
    assert not unbound['outputs']['done'] and 'assigned workbench' in unbound['outputs']['checks'][0]['detail']
    for other in (root, right):
        monkeypatch.setenv('FACTORY_WORKSPACE', str(other))
        with pytest.raises(ScopeDenied, match='registered node worktree'):
            dispatch(store.scoped(task_id), task_id, 'source_workbench.inspect', {'inputs': {}})
    monkeypatch.delenv('FACTORY_NODE_ID')
    monkeypatch.delenv('FACTORY_WORKSPACE')
    retried = host.call(release, 'verify_change', {'checkout': str(left)})
    assert retried['outputs']['done'], retried

    monkeypatch.setenv('FACTORY_NODE_ID', 'left')
    monkeypatch.setenv('FACTORY_WORKSPACE', str(left))
    committed = host.call(release, 'localcommit', {'paths': ['probe.txt'], 'message': 'node work', 'expected_head': head})
    assert committed['state'] == 'succeeded', committed
    assert git(left, 'show', 'HEAD:probe.txt') == 'candidate'
    assert git(root, 'rev-parse', 'HEAD') == git(right, 'rev-parse', 'HEAD') == head
    from jiuwenswarm.factory.builder import Builder
    builder = Builder(store)
    monkeypatch.setattr(builder.jobs, 'submit', lambda task_id, kind, request, *args: request)
    revision = dict(path=str(left), commit=committed['outputs']['result']['commit'])
    build = dict(target='spark-gb10', build_target='llama-server', tag='factory/llamacpp:fixture',
                 source=revision, dependency=revision)
    submitted = builder.submit(task_id, build, 'left-build', 'left')
    assert submitted['source']['commit'] == git(left, 'rev-parse', 'HEAD')
    for other in (right, root):
        with pytest.raises(ValueError, match='outside the task-owned checkout'):
            builder.submit(task_id, dict(build, source=dict(path=str(other), commit=head)), 'wrong', 'left')


def test_exact_edits_validate_entire_result_before_write(owned):
    store, root = owned
    before = call(store, 'read', path='CMakeLists.txt')
    args = dict(path='CMakeLists.txt', expected_sha256=before['sha256'],
                result_sha256=hashlib.sha256(b'project(candidate)\n').hexdigest())
    for replacements, message in [([{'old': 'missing', 'new': 'x'}], 'exactly once'),
            ([{'old': 'original', 'new': 'wrong'}], 'result sha256'),
            ([{'old': 'original', 'new': 'candidate'}, {'old': 'missing', 'new': 'x'}], 'exactly once'),
            ([{'old': '', 'new': 'x'}], 'nonempty')]:
        with pytest.raises(ValueError, match=message):
            call(store, 'edit', replacements=replacements, **args)
        assert (root / 'CMakeLists.txt').read_bytes() == b'project(original)\n'
    result = call(store, 'edit', replacements=[{'old': 'original', 'new': 'candidate'}], **args)
    assert result['sha256'] == args['result_sha256']
    with pytest.raises(ValueError, match='Source changed'):
        call(store, 'edit', replacements=[{'old': 'original', 'new': 'candidate'}], **args)


def test_exact_edit_rejects_ambiguous_match_and_symlink(owned):
    store, root = owned
    before = call(store, 'read', path='CMakeLists.txt')
    with pytest.raises(ValueError, match='exactly once'):
        call(store, 'edit', path='CMakeLists.txt', expected_sha256=before['sha256'],
             result_sha256='0'*64, replacements=[{'old': 'r', 'new': 'x'}])
    (root / 'linked').symlink_to('CMakeLists.txt')
    with pytest.raises(OSError):
        call(store, 'edit', path='linked', expected_sha256=before['sha256'],
             result_sha256='0'*64, replacements=[{'old': 'original', 'new': 'x'}])


def test_actor_source_find_and_digest_checked_edit(owned, tmp_path, monkeypatch):
    from types import SimpleNamespace
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory.actor_source_tools import register
    store, root = owned
    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    monkeypatch.setenv('FACTORY_TASK_ID', 'task')
    monkeypatch.setenv('FACTORY_PYTHON', sys.executable)
    monkeypatch.setenv('PYTHONPATH', str(ROOT))
    host = Host(tmp_path / 'tools-store', python=sys.executable,
                session_grants=['process.exec', 'workspace.write'])
    release = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/source_workbench')
    tools = {}
    def tool():
        def attach(fn):
            tools[fn.__name__] = fn
            return fn
        return attach
    evidence_release = host.prepare(ROOT / 'jiuwenswarm/factory/ccs/evidence')
    catalog = SimpleNamespace(host=host, dispatch_digest='test', release_for={
        'factory.source_workbench': release, 'factory.evidence': evidence_release}.__getitem__)
    register(SimpleNamespace(tool=tool), catalog)
    read_sizes = []
    host_call = host.call
    def observe_call(release, capability, inputs):
        if capability == 'read' and release != evidence_release:
            read_sizes.append(inputs['limit'])
        return host_call(release, capability, inputs)
    monkeypatch.setattr(host, 'call', observe_call)
    original = 'a' * 65535 + 'é\nneedle\n'
    (root/'anchor.cpp').write_text(original, encoding='utf8')
    found = tools['cc_source_find']('anchor.cpp', 'needle')
    assert [m['line'] for m in found['matches']] == [2]
    read_sizes.clear()
    batch = tools['cc_source_find']('anchor.cpp', 'needle', also_find=['é', 'absent'])
    assert read_sizes == [1]
    assert batch['sha256'] == found['sha256']
    assert batch['also_found']['é']['matches'][0]['line'] == 1
    assert batch['also_found']['absent']['matches'] == []
    window = tools['cc_source_find']('anchor.cpp', start_line=2)
    assert window['lines'] == [dict(line=2, text='needle', truncated=False)]
    assert window['next_line'] is None
    replacements = [{'old':'needle', 'new':'edited'}]
    with pytest.raises(ValueError, match='Source changed'):
        tools['cc_source_edit']('anchor.cpp', 'stale', replacements)
    receipt = tools['cc_source_edit']('anchor.cpp', found['sha256'], replacements)
    assert receipt['state'] == 'succeeded' and receipt['capability'] == 'edit'
    assert (root/'anchor.cpp').read_text(encoding='utf8') == original.replace('needle', 'edited')
    assert tools['cc_source_find']('anchor.cpp', 'edited')['matches'][0]['line'] == 2
    assert tools['cc_source_find']('anchor.cpp', 'needle')['matches'] == []

    data = json.dumps(dict(path='new.cpp', expected_sha256=None, text='reviewed source')).encode()
    ref = store.put_artifact('task', 'repair', data, 'application/json', None)
    apply = tools['cc_source_apply_input']
    with pytest.raises(ValueError, match='digest-matched'):
        apply('repair', '0'*64, 'new.cpp')
    with pytest.raises(ValueError, match='requested path'):
        apply('repair', ref['sha256'], 'other.cpp')
    assert apply('repair', ref['sha256'], 'new.cpp')['state'] == 'succeeded'
    assert (root/'new.cpp').read_text() == 'reviewed source'
    assert apply('repair', ref['sha256'], 'new.cpp')['state'] != 'succeeded'
