"""Factory cleanup: dry run by default, only owned things of finished tasks, pins and locks respected."""
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import time

import pytest

from jiuwenswarm.factory import cleanup, parallel
from jiuwenswarm.factory.blobstore import BlobStore
from jiuwenswarm.factory.store import Store

OLD = time.time() - 30 * 86400


def make_home(tmp_path, tasks):
    """A factory home with ``tasks`` = {task_id: (outcome, [attempt states])}."""
    home = tmp_path / 'home'
    Store(home).close()
    db = sqlite3.connect(home / 'factory.sqlite')
    columns = db.execute('PRAGMA table_info(tasks)').fetchall()
    attempt_columns = db.execute('PRAGMA table_info(attempts)').fetchall()

    def row(cols, values):
        out = {}
        for _, name, kind, notnull, default, _ in cols:
            out[name] = values.get(name, 0 if kind in {'INTEGER', 'REAL'} else '{}' if kind == 'JSON' else 'x')
        return out
    (home / 'sessions').mkdir(exist_ok=True)
    for task_id, (outcome, attempts) in tasks.items():
        values = row(columns, dict(task_id=task_id))
        db.execute(f'INSERT INTO tasks ({",".join(values)}) VALUES ({",".join("?" * len(values))})', list(values.values()))
        for index, state in enumerate(attempts):
            values = row(attempt_columns, dict(task_id=task_id, attempt_id=f'{task_id}-a{index}', state=state,
                                               idem_key=f'{task_id}-{index}', history='[]', result_refs='[]'))
            db.execute(f'INSERT INTO attempts ({",".join(values)}) VALUES ({",".join("?" * len(values))})',
                       list(values.values()))
        (home / 'sessions' / f'{task_id}.state.json').write_text(json.dumps(dict(outcome=outcome, finished=OLD)))
    db.commit()
    db.close()
    return home


def age(path, when=OLD):
    for directory, dirs, files in os.walk(path):
        for name in dirs + files:
            os.utime(os.path.join(directory, name), (when, when))
    os.utime(path, (when, when))


def worktree(home, task_id):
    path = home / 'node-worktrees' / task_id / 'n1-abc'
    path.mkdir(parents=True)
    (path / 'file').write_text('x' * 100)
    return path


@pytest.fixture(autouse=True)
def private_places(tmp_path, monkeypatch):
    for key in ('FACTORY_LAB_MAILBOX', 'FACTORY_LAB_BLOB_CACHE', 'FACTORY_LAB_CACHE', 'FACTORY_LAB_BUILD_CACHE',
                'FACTORY_TASK_ID'):
        monkeypatch.delenv(key, raising=False)
    system = tmp_path / 'system-tmp'
    system.mkdir()
    monkeypatch.setattr(cleanup.tempfile, 'gettempdir', lambda: str(system))


@pytest.fixture
def no_docker(monkeypatch):
    calls = []

    def run(argv, timeout=120):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, '', '')
    monkeypatch.setattr(cleanup, 'docker_run', run)
    return calls


@pytest.fixture
def remover(monkeypatch):
    removed = []

    def remove(store, task_id, node_ids=None, *, all_idle=False):
        import shutil
        assert all_idle is True                    # a finished task: every idle node's worktree goes
        removed.append(task_id)
        shutil.rmtree(store.home / 'node-worktrees' / task_id)
        return [task_id]
    monkeypatch.setattr(parallel, 'remove_node_worktrees', remove, raising=False)
    return removed


def test_dry_run_lists_and_deletes_nothing(tmp_path, no_docker, remover, capsys):
    home = make_home(tmp_path, {'done': ('accept', ['succeeded'])})
    path = worktree(home, 'done')
    code = cleanup.main(['--home', str(home), '--task', 'done', '--json'])
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out['dry_run'] is True
    assert [(i['target'], i['item']) for i in out['items']] == [('worktrees', 'done (1 worktrees)')]
    assert out['total_bytes'] >= 100
    assert path.exists() and remover == []


def test_apply_removes_finished_only_and_protects_running_and_paused(tmp_path, no_docker, remover, capsys):
    home = make_home(tmp_path, {'done': ('accept', ['succeeded']), 'live': (None, ['running']),
                                'held': ('paused', ['succeeded'])})
    paths = {t: worktree(home, t) for t in ('done', 'live', 'held')}
    scratch = tmp_path / 'outside-scratch'
    scratch.mkdir()
    cleanup.register('tmp', scratch, task_id='done', home=home)
    stranger = tmp_path / 'not-ours'
    stranger.mkdir()
    code = cleanup.main(['--home', str(home), '--task', 'done', '--task', 'live', '--task', 'held', '--apply'])
    text = capsys.readouterr().out
    assert code == 0
    assert not paths['done'].exists() and not scratch.exists()
    assert paths['live'].exists() and paths['held'].exists() and stranger.exists()
    assert remover == ['done']
    assert 'task is running' in text and 'task is paused' in text


def test_all_finished_skips_unfinished(tmp_path, no_docker, remover):
    home = make_home(tmp_path, {'a': ('report_inconclusive', []), 'b': ('waiting', [])})
    plan = cleanup.build_plan(home, all_finished=True)
    assert plan.selected == {'a'}


def test_scope_required_and_worktrees_skipped_without_remover(tmp_path, no_docker, monkeypatch):
    monkeypatch.delattr(parallel, 'remove_node_worktrees', raising=False)
    home = make_home(tmp_path, {'done': ('accept', [])})
    path = worktree(home, 'done')
    with pytest.raises(ValueError, match='scope'):
        cleanup.build_plan(home)
    plan = cleanup.build_plan(home, tasks=['done'])
    assert plan.items == [] and 'remove_node_worktrees' in plan.skipped[0]['reason']
    cleanup.apply(plan)
    assert path.exists()


def test_home_lock_refuses(tmp_path, no_docker, capsys):
    home = make_home(tmp_path, {'done': ('accept', [])})
    with (home / 'controller.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cleanup.main(['--home', str(home), '--all-finished']) == 3
    assert 'refused' in capsys.readouterr().err
    assert cleanup.main(['--home', str(home), '--all-finished']) == 0


def test_blobs_pinned_kept_lru_to_keep_bytes(tmp_path, no_docker):
    home = make_home(tmp_path, {})
    store = BlobStore(tmp_path / 'blobs')
    digests = []
    for index in range(4):
        source = tmp_path / f'src{index}'
        source.write_bytes(bytes([index]) * 1000)
        sha, _ = store.put_file(source)
        when = OLD + index * 100                   # blob 0 least recently used
        os.utime(store.path(sha), (when, when))
        digests.append(sha)
    store.pin('release-1', [digests[0]])
    plan = cleanup.build_plan(home, older_than=0, targets=['blobs'], keep_bytes=2000, blob_stores=[store.root])
    chosen = [i['item'].split('/')[-1] for i in plan.items]
    assert chosen == [digests[1][:16], digests[2][:16]]   # pinned 0 kept; stop once 2000 bytes remain
    assert all(store.has(d) for d in digests)              # dry run
    cleanup.apply(plan)
    assert [store.has(d) for d in digests] == [True, False, False, True]


def test_blobs_need_explicit_target_and_budget(tmp_path, no_docker):
    home = make_home(tmp_path, {})
    store = BlobStore(home / 'lab-blobs')
    source = tmp_path / 'src'
    source.write_bytes(b'x')
    sha, _ = store.put_file(source)
    os.utime(store.path(sha), (OLD, OLD))
    assert not any(i['target'] == 'blobs' for i in cleanup.build_plan(home, older_than=0).items)
    plan = cleanup.build_plan(home, older_than=0, targets=['blobs'])
    assert [i['target'] for i in plan.items] == ['blobs']


def test_docker_uses_label_filters_and_keeps_unowned(tmp_path, monkeypatch):
    home = make_home(tmp_path, {'done': ('accept', []), 'live': (None, ['running'])})
    me = cleanup.home_digest(home)
    images = {
        'sha256:' + 'a' * 64: dict(Id='sha256:' + 'a' * 64, RepoTags=['m2pr2-cleanup-test:1'], Size=10,
                                   Created='2026-01-01T00:00:00Z',
                                   Config=dict(Labels={cleanup.LABEL: '1', cleanup.LABEL + '.home': me,
                                                       cleanup.LABEL + '.task': 'done'})),
        'sha256:' + 'b' * 64: dict(Id='sha256:' + 'b' * 64, RepoTags=['x:live'], Size=10, Created='2026-01-01T00:00:00Z',
                                   Config=dict(Labels={cleanup.LABEL: '1', cleanup.LABEL + '.home': me,
                                                       cleanup.LABEL + '.task': 'live'})),
        'sha256:' + 'c' * 64: dict(Id='sha256:' + 'c' * 64, RepoTags=['x:other'], Size=10, Created='2026-01-01T00:00:00Z',
                                   Config=dict(Labels={cleanup.LABEL: '1', cleanup.LABEL + '.home': 'f' * 16,
                                                       cleanup.LABEL + '.task': 'done'})),
    }
    containers = [dict(Id='1' * 64, Name='/old', Image='sha256:' + 'd' * 64, Created='2026-01-01T00:00:00Z',
                       State=dict(Running=False), Config=dict(Labels={cleanup.LABEL: '1', cleanup.LABEL + '.task': 'done'})),
                  dict(Id='2' * 64, Name='/busy', Image='sha256:' + 'd' * 64, Created='2026-01-01T00:00:00Z',
                       State=dict(Running=True), Config=dict(Labels={cleanup.LABEL: '1', cleanup.LABEL + '.task': 'done'}))]
    calls = []

    def run(argv, timeout=120):
        calls.append(argv)
        out, code = '', 0
        if argv[1:3] == ['image', 'ls']:
            out = '\n'.join(images)
        elif argv[1:3] == ['container', 'ls']:
            out = '\n'.join(c['Id'] for c in containers)
        elif argv[1:3] == ['image', 'inspect']:
            out = json.dumps([images[i] for i in argv[3:] if i in images])
        elif argv[1:3] == ['container', 'inspect']:
            out = json.dumps([c for c in containers if c['Id'] in argv[3:]])
        elif argv[1:3] == ['buildx', 'inspect']:
            code = 1
        return subprocess.CompletedProcess(argv, code, out, '')
    monkeypatch.setattr(cleanup, 'docker_run', run)
    plan = cleanup.build_plan(home, tasks=['done'], targets=['images', 'containers', 'volumes', 'buildx-cache'])
    label = f'label={cleanup.LABEL}=1'
    for kind in ('image', 'container', 'volume'):
        listing = next(c for c in calls if c[1:3] == [kind, 'ls'])
        assert listing[listing.index('--filter') + 1] == label
    assert sorted((i['target'], i['item'].split()[0]) for i in plan.items) == [('containers', '1' * 12),
                                                                              ('images', 'a' * 12)]
    reasons = {s['item'].split()[0]: s['reason'] for s in plan.skipped}
    assert reasons['b' * 12].startswith('task live is running')
    assert reasons['c' * 12] == 'belongs to another factory home'
    assert reasons['2' * 12] == 'running'
    assert not any(c[1] == 'buildx' and c[2] == 'prune' for c in calls)
    calls.clear()
    assert all(r['removed'] for r in cleanup.apply(plan))
    removals = [c[1:] for c in calls if c[2] == 'rm']
    assert sorted(removals) == [['container', 'rm', '1' * 64], ['image', 'rm', 'm2pr2-cleanup-test:1']]


def test_jobs_only_factory_jobs_of_this_home(tmp_path, no_docker):
    home = make_home(tmp_path, {'done': ('accept', ['succeeded']), 'live': (None, ['running'])})
    queue = tmp_path / 'jobq'
    queue.mkdir(exist_ok=True)
    (queue / 'env').mkdir()
    jobs = {'job-1': ('factory:done-a0', 'succeeded'), 'job-2': ('factory:live-a0', 'running'),
            'job-3': ('someone-else', 'succeeded'), 'job-4': ('factory:other-home', 'succeeded')}
    for jid, (name, state) in jobs.items():
        (queue / f'{jid}.json').write_text(json.dumps(dict(id=jid, name=name, state=state, end=OLD)))
        (queue / f'{jid}.log').write_text('log')
        (queue / 'env' / f'{jid}.json').write_text('{}')
    plan = cleanup.build_plan(home, tasks=['done'], targets=['jobs'], jobq_dir=queue)
    assert [i['item'] for i in plan.items] == ['job-1']
    cleanup.apply(plan)
    assert sorted(p.name for p in queue.glob('job-*.json')) == ['job-2.json', 'job-3.json', 'job-4.json']
    assert not (queue / 'job-1.log').exists() and not (queue / 'env' / 'job-1.json').exists()


def test_tmp_leftovers_by_age_and_views_by_pin(tmp_path, no_docker):
    home = make_home(tmp_path, {})
    cache = home / 'lab-build'
    old_tmp, new_tmp = cache / 'tmp' / 'old', cache / 'tmp' / 'new'
    old_tmp.mkdir(parents=True)
    new_tmp.mkdir()
    age(old_tmp)
    store = BlobStore(home / 'lab-blobs')
    source = tmp_path / 'src'
    source.write_bytes(b'pack')
    sha, size = store.put_file(source)
    for name in ('kept', 'gone'):
        store.view(name, [dict(name='w.bin', sha256=sha, size=size)])
        age(store.root / 'views' / name)
    os.utime(store.path(sha), (OLD, OLD))
    store.pin('pack', views=['kept'])
    plan = cleanup.build_plan(home, older_than=7 * 86400, targets=['tmp', 'pack-views', 'blobs'],
                              keep_bytes=0)
    items = {(i['target'], Path(i['item']).name) for i in plan.items}
    assert ('tmp', 'old') in items and ('tmp', 'new') not in items
    assert ('pack-views', 'gone') in items and ('pack-views', 'kept') not in items
    assert not any(t == 'blobs' for t, _ in items)          # linked by the pinned view
    cleanup.apply(plan)
    assert not old_tmp.exists() and new_tmp.exists()
    assert (store.root / 'views' / 'kept').is_dir() and not (store.root / 'views' / 'gone').exists()


def test_labels_and_cli_dispatch(tmp_path, monkeypatch, capsys):
    from jiuwenswarm.factory import cli
    monkeypatch.setenv('FACTORY_TASK_ID', 't1')
    labels = cleanup.docker_labels(home=tmp_path, created=False)
    assert labels == {cleanup.LABEL: '1', cleanup.LABEL + '.home': cleanup.home_digest(tmp_path),
                      cleanup.LABEL + '.task': 't1'}
    assert cleanup.LABEL + '.created' in cleanup.docker_labels(home=tmp_path)
    home = make_home(tmp_path, {})
    with pytest.raises(SystemExit) as exit_info:
        cli.main(['--home', str(home), 'cleanup', '--all-finished', '--target', 'tmp'])
    assert exit_info.value.code == 0
    assert 'DRY RUN' in capsys.readouterr().out
