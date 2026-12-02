"""Clean up what factory work leaves behind, safely. Dry run by default.

What the factory creates, and how cleanup knows it is the factory's (docs/architecture/factory/CLEANUP.md):

* Docker images, containers and volumes carry ``org.jiuwenswarm.factory=1`` plus ``...home`` (a digest of the
  factory home), ``...task`` (when known) and, for containers, ``...created``. Cleanup lists Docker objects
  only through that label filter; an object without the label is never touched.
* Paths the factory creates outside obvious per-home places (and images it loads with ``docker load``, which
  cannot carry labels) are appended to ``<home>/cleanup/registry.jsonl`` by :func:`register`.
* Per-node worktrees live in ``<home>/node-worktrees/<task>/``; they are removed through
  ``parallel.remove_node_worktrees`` (git owns the worktree metadata) and skipped when that is unavailable.
* Blob caches keep ``pins/`` (see ``BlobStore.pin``); pinned blobs and views, and blobs a request that is not
  finished still links, are never collected.

Safety rules: nothing is deleted without ``--apply``; a task that is running, paused or otherwise unfinished keeps
everything; a home whose controller lock is held is refused; the lock is held while deleting so no controller
starts meanwhile. Not task-scoped things (build slots, blobs, views, tmp) go only by age or byte budget.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

LABEL = 'org.jiuwenswarm.factory'
TARGETS = ('worktrees', 'build-slots', 'images', 'containers', 'volumes', 'buildx-cache', 'blobs', 'pack-views',
           'mailbox', 'jobs', 'tmp')
OPT_IN = {'blobs', 'images'}           # these need an explicit --target
FINISHED = {'reject', 'accept', 'report_inconclusive', 'stop_missing_prerequisite', 'partial', 'cancelled'}
ACTIVE_ATTEMPT = {'queued', 'running', 'cancel_requested', 'unknown'}
JOB_TERMINAL = {'succeeded', 'failed', 'cancelled', 'skipped_dep_failed', 'timeout'}
MAILBOX_TERMINAL = {'rejected', 'reported', 'failed', 'cancelled'}
TMP_MIN_AGE = 24 * 3600                # crash leftovers; a live temp dir is younger than this
# Temporary directories the factory makes in the system temp dir (tempfile prefixes in the factory code).
TMP_PREFIXES = ('factory-scratch-*', 'smoke-scheduler-*', 'factory-monitor-*', 'factory-review-*', 'factory-replay-*', 'factory-view-*')
BUILDX_BUILDER = os.environ.get('FACTORY_BUILDX_BUILDER', 'jiuwenswarm-factory')


class Refused(RuntimeError):
    pass


# ---- ownership ---------------------------------------------------------------------------------
def home_path(home=None):
    return Path(home or os.environ.get('FACTORY_HOME', '~/.jiuwenswarm-factory')).expanduser().resolve()


def home_digest(home=None):
    return hashlib.sha256(str(home_path(home)).encode()).hexdigest()[:16]


def docker_labels(task_id=None, home=None, created=True):
    """Ownership labels for a Docker object the factory creates.

    Images get ``created=False``: a timestamp label would change the image ID of every rebuild."""
    labels = {LABEL: '1', f'{LABEL}.home': home_digest(home)}
    task_id = task_id or os.environ.get('FACTORY_TASK_ID', '').strip()
    if task_id:
        labels[f'{LABEL}.task'] = task_id
    if created:
        labels[f'{LABEL}.created'] = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return labels


def label_argv(task_id=None, home=None, created=True):
    return [arg for key, value in sorted(docker_labels(task_id, home, created).items())
            for arg in ('--label', f'{key}={value}')]


def register(target, path=None, task_id=None, home=None, **extra):
    """Record something the factory created outside a per-home place, for ``cleanup``. Never raises."""
    try:
        directory = home_path(home) / 'cleanup'
        directory.mkdir(parents=True, exist_ok=True)
        # Same file and line shape as parallel._register (kind, path, task_id, created); ``target`` names the
        # cleanup target. The file is append-only: a path already gone is skipped when read.
        row = dict(kind=target, target=target, path=None if path is None else str(Path(path).resolve()),
                   task_id=task_id or os.environ.get('FACTORY_TASK_ID') or None, created=time.time(), **extra)
        with (directory / 'registry.jsonl').open('a') as out:
            out.write(json.dumps(row, sort_keys=True) + '\n')
    except (OSError, TypeError, ValueError):
        pass


def registry(home):
    path = Path(home) / 'cleanup' / 'registry.jsonl'
    rows = []
    if path.is_file():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                if 'target' not in row and row.get('kind') == 'worktree':   # parallel._register's rows
                    row['target'] = 'worktrees'
                rows.append(row)
    return rows


# ---- helpers -------------------------------------------------------------------------------------
def parse_age(text):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)([smhdw]?)', str(text).strip())
    if not match:
        raise ValueError(f'Invalid age {text!r} (use e.g. 90m, 12h, 7d, 2w)')
    return float(match[1]) * {'': 1, 's': 1, 'm': 60, 'h': 3600, 'd': 86400, 'w': 604800}[match[2]]


def parse_bytes(text):
    match = re.fullmatch(r'(\d+(?:\.\d+)?)\s*([kmgt]?)i?b?', str(text).strip().lower())
    if not match:
        raise ValueError(f'Invalid size {text!r} (use e.g. 500G, 2T, 0)')
    return int(float(match[1]) * 1024 ** ' kmgt'.index(match[2] or ' '))


def human(size):
    size = float(size or 0)
    for unit in ('B', 'K', 'M', 'G', 'T'):
        if size < 1024 or unit == 'T':
            return f'{size:.0f}{unit}' if unit == 'B' else f'{size:.1f}{unit}'
        size /= 1024


def tree(path):
    """(apparent bytes, newest mtime) of a path without following symlinks."""
    path = Path(path)
    try:
        info = path.lstat()
    except OSError:
        return 0, 0
    size, newest = info.st_size, info.st_mtime
    if path.is_dir() and not path.is_symlink():
        for directory, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    entry = os.lstat(os.path.join(directory, name))
                except OSError:
                    continue
                newest = max(newest, entry.st_mtime)
                if name in files:
                    size += entry.st_size
    return size, newest


def remove_path(path, root):
    """Delete ``path`` (file or tree) only when it is inside ``root`` and not a symlink escape."""
    path, root = Path(path), Path(root).resolve()
    resolved = path.parent.resolve() / path.name
    if resolved == root or root not in resolved.parents:
        raise Refused(f'{path} is outside {root}')
    if path.is_symlink() or path.is_file():
        path.unlink()
        return
    for directory, _, _ in os.walk(path):        # views and blobs are read-only by design
        try:
            os.chmod(directory, 0o755)
        except OSError:
            pass
    shutil.rmtree(path)


def docker_run(argv, timeout=120):
    return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)


def _docker(args, timeout=120):
    argv = ['docker', *args]
    try:
        return docker_run(argv, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, '', str(exc))


def _docker_time(text):
    if not text:
        return None
    text = re.sub(r'(\.\d{6})\d*', r'\1', text.strip()).replace('Z', '+00:00')
    text = re.sub(r' ([+-]\d{4}) \w+$', r'\1', text)
    for parse in (dt.datetime.fromisoformat, lambda t: dt.datetime.strptime(t, '%Y-%m-%d %H:%M:%S%z')):
        try:
            return parse(text).timestamp()
        except ValueError:
            continue
    return None


@contextmanager
def home_lock(home, hold):
    """Refuse a home whose controller lock is held; with ``hold`` keep it for the duration."""
    path = Path(home) / 'controller.lock'
    if not path.parent.is_dir():
        yield
        return
    try:
        import fcntl
    except ImportError:                  # not POSIX: no controller can run here either
        yield
        return
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused(f'A controller holds {path}; stop it (or wait) before cleaning this home') from None
        try:
            if not hold:
                fcntl.flock(handle, fcntl.LOCK_UN)
            yield
        finally:
            if hold:
                fcntl.flock(handle, fcntl.LOCK_UN)


# ---- task state ----------------------------------------------------------------------------------
def task_states(home):
    """{task_id: dict(status, outcome, finished)}; status is finished, running, paused or unfinished."""
    home = Path(home)
    tasks = {}
    database = home / 'factory.sqlite'
    active = set()
    attempts = {}
    if database.is_file():
        db = sqlite3.connect(f'file:{database}?mode=ro', uri=True, timeout=30)
        try:
            for (task_id,) in db.execute('SELECT task_id FROM tasks'):
                tasks[task_id] = dict(status='unfinished', outcome=None, finished=None)
            for task_id, attempt_id, state in db.execute('SELECT task_id, attempt_id, state FROM attempts'):
                attempts[attempt_id] = task_id
                if state in ACTIVE_ATTEMPT:
                    active.add(task_id)
        finally:
            db.close()
    sessions = home / 'sessions'
    if sessions.is_dir():
        for path in sessions.glob('*.state.json'):
            task_id = path.name[:-len('.state.json')]
            row = tasks.setdefault(task_id, dict(status='unfinished', outcome=None, finished=None))
            try:
                state = json.loads(path.read_text())
            except (OSError, ValueError):
                continue                          # unreadable: stays unfinished (protected)
            row['outcome'] = state.get('outcome')
            row['finished'] = state.get('finished') or path.stat().st_mtime
            if state.get('outcome') == 'paused':
                row['status'] = 'paused'
            elif state.get('outcome') in FINISHED:
                row['status'] = 'finished'
    for task_id in active:
        tasks.setdefault(task_id, dict(outcome=None, finished=None))['status'] = 'running'
    return tasks, attempts


# ---- the plan -------------------------------------------------------------------------------------
class Plan:
    def __init__(self, home, tasks, older_than, all_finished, targets, now):
        self.home, self.now, self.older_than, self.targets = Path(home), now, older_than, set(targets)
        self.states, self.attempts = task_states(home)
        self.home_tag = home_digest(home)
        self.items, self.skipped, self.notes = [], [], []
        self.selected = set()
        for task_id in tasks:
            status = self.states.get(task_id, {}).get('status', 'unknown')
            if status == 'finished':
                self.selected.add(task_id)
            else:
                self.skip('task', task_id, f'task is {status}; nothing of it is cleaned')
        for task_id, row in self.states.items():
            if row['status'] != 'finished':
                continue
            if all_finished or (older_than is not None and row['finished'] and now - row['finished'] >= older_than):
                self.selected.add(task_id)

    def add(self, target, item, size, reason, remove):
        self.items.append(dict(target=target, item=str(item), size=int(size or 0), reason=reason, remove=remove))

    def skip(self, target, item, reason):
        self.skipped.append(dict(target=target, item=str(item), reason=reason))

    def task_ok(self, task_id, target, item):
        """True when ``task_id``'s things are in scope; records a skip for a protected task."""
        if task_id in self.selected:
            return True
        status = self.states.get(task_id, {}).get('status')
        if status and status != 'finished':
            self.skip(target, item, f'task {task_id} is {status}')
        return False

    def old(self, stamp, minimum=None):
        limit = self.older_than if minimum is None else max(self.older_than or 0, minimum)
        return limit is not None and stamp is not None and self.now - stamp >= limit

    def protected_tasks(self):
        return {t for t, row in self.states.items() if row['status'] != 'finished'}


def _worktrees(plan):
    root = plan.home / 'node-worktrees'
    remover = None
    try:
        from . import parallel
        remover = getattr(parallel, 'remove_node_worktrees', None)
    except Exception:  # noqa: BLE001 - an import problem only means no remover
        remover = None
    tasks = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
    registered = {}
    for row in registry(plan.home):
        if row.get('target') == 'worktrees' and row.get('task_id') and row.get('path'):
            registered.setdefault(row['task_id'], set()).add(row['path'])
    for task_id in sorted(set(tasks) | set(registered)):
        if not plan.task_ok(task_id, 'worktrees', task_id):
            continue
        paths = sorted(p for p in (root / task_id).iterdir()) if (root / task_id).is_dir() else []
        paths += [Path(p) for p in sorted(registered.get(task_id, ())) if Path(p).exists()]
        size = sum(tree(p)[0] for p in paths)
        if not paths:
            continue
        if remover is None:
            plan.skip('worktrees', f'{task_id} ({len(paths)} worktrees, {human(size)})',
                      'parallel.remove_node_worktrees is not available in this build; worktrees left')
            continue

        def remove(task_id=task_id):
            from .store import Store
            import inspect
            finished = {'all_idle': True} if 'all_idle' in inspect.signature(remover).parameters else {}
            with Store(plan.home) as store:
                remover(store, task_id, **finished)
        plan.add('worktrees', f'{task_id} ({len(paths)} worktrees)', size, 'node worktrees of a finished task', remove)


def _build_caches(plan, extra):
    roots = [Path(p).expanduser() for p in extra]
    if os.environ.get('FACTORY_LAB_BUILD_CACHE'):
        roots.append(Path(os.environ['FACTORY_LAB_BUILD_CACHE']).expanduser())
    roots.append(plan.home / 'lab-build')
    seen, out = set(), []
    for root in roots:
        if root.is_dir() and root.resolve() not in seen:
            seen.add(root.resolve())
            out.append(root.resolve())
    return out


def _build_slots(plan, caches):
    for cache in caches:
        candidates = [p for p in sorted((cache / 'slots').iterdir())] if (cache / 'slots').is_dir() else []
        if (cache / 'ccache').is_dir():
            candidates.append(cache / 'ccache')
        for path in candidates:
            size, newest = tree(path)
            if plan.older_than is None:
                plan.skip('build-slots', path, 'build slots are shared across tasks; clean them with --older-than')
            elif plan.old(newest):
                plan.add('build-slots', path, size, f'unused for {human_age(plan.now - newest)}',
                         lambda path=path, cache=cache: remove_path(path, cache))


def human_age(seconds):
    seconds = max(0, seconds)
    for unit, length in (('d', 86400), ('h', 3600), ('m', 60)):
        if seconds >= length:
            return f'{seconds / length:.1f}{unit}'
    return f'{seconds:.0f}s'


def _owned(plan, target, ident, labels, created):
    """Whether a labelled Docker object is in scope; records the reason it is not."""
    labels = labels or {}
    if labels.get(LABEL) != '1':
        plan.skip(target, ident, 'no factory label')            # defensive: the filter should exclude it
        return False
    if labels.get(f'{LABEL}.pinned') == '1':
        plan.skip(target, ident, 'pinned')
        return False
    if labels.get(f'{LABEL}.home') not in (None, plan.home_tag):
        plan.skip(target, ident, 'belongs to another factory home')
        return False
    task_id = labels.get(f'{LABEL}.task')
    if task_id:
        if task_id in plan.selected:
            return True
        if task_id in plan.protected_tasks():
            plan.skip(target, ident, f'task {task_id} is {plan.states[task_id]["status"]}')
            return False
    if plan.old(created):
        return True
    plan.skip(target, ident, 'not in scope (task not selected, or younger than --older-than)')
    return False


def _inspect(kind, ids):
    if not ids:
        return []
    done = _docker([kind, 'inspect', *ids])
    try:
        return json.loads(done.stdout or '[]')
    except ValueError:
        return []


def _containers(plan):
    done = _docker(['container', 'ls', '-a', '--no-trunc', '--filter', f'label={LABEL}=1', '--format', '{{.ID}}'])
    if done.returncode:
        plan.notes.append('containers: docker unavailable: ' + (done.stderr or '').strip()[:200])
        return
    for row in _inspect('container', done.stdout.split()):
        ident, state = row['Id'][:12], row.get('State', {})
        if state.get('Running') or state.get('Paused') or state.get('Restarting'):
            plan.skip('containers', ident, 'running')
            continue
        labels = row.get('Config', {}).get('Labels') or {}
        created = _docker_time(labels.get(f'{LABEL}.created')) or _docker_time(row.get('Created'))
        if _owned(plan, 'containers', ident, labels, created):
            plan.add('containers', f'{ident} {row.get("Name", "").lstrip("/")}', row.get('SizeRw') or 0,
                     f'exited factory container ({labels.get(f"{LABEL}.task", "no task")})',
                     lambda cid=row['Id']: _checked(_docker(['container', 'rm', cid])))


def _all_container_images():
    done = _docker(['container', 'ls', '-a', '--no-trunc', '--format', '{{.ID}}'])
    return {row.get('Image') for row in _inspect('container', done.stdout.split())} if not done.returncode else None


def _checked(done):
    if done.returncode:
        raise RuntimeError((done.stderr or done.stdout or '').strip()[:300])


def _images(plan):
    done = _docker(['image', 'ls', '--no-trunc', '--filter', f'label={LABEL}=1', '--format', '{{.ID}}'])
    if done.returncode:
        plan.notes.append('images: docker unavailable: ' + (done.stderr or '').strip()[:200])
        return
    ids = sorted(set(done.stdout.split()))
    registered = [r for r in registry(plan.home) if r.get('target') == 'images' and r.get('image')]
    in_use = _all_container_images() if ids or registered else set()
    rows = {row['Id']: row for row in _inspect('image', ids)}
    for row in _inspect('image', sorted({r['image'] for r in registered} - set(rows))):
        # a loaded image carries no label: the registry names it and its task
        task = next((r.get('task_id') for r in registered if r['image'] in (row['Id'], *row.get('RepoTags', []))), None)
        row.setdefault('Config', {})['Labels'] = dict((row['Config'].get('Labels') or {}), **{
            LABEL: '1', f'{LABEL}.home': plan.home_tag, **({f'{LABEL}.task': task} if task else {})})
        rows[row['Id']] = row
    for image_id, row in sorted(rows.items()):
        ident = image_id.split(':')[-1][:12]
        tags = row.get('RepoTags') or []
        name = f'{ident} {",".join(tags)}'.strip()
        if in_use is None or image_id in in_use:
            plan.skip('images', name, 'used by a container' if in_use is not None else 'cannot list containers')
            continue
        labels = row.get('Config', {}).get('Labels') or {}
        if _owned(plan, 'images', name, labels, _docker_time(row.get('Created'))):
            plan.add('images', name, row.get('Size') or 0, f'factory image ({labels.get(f"{LABEL}.task", "no task")})',
                     lambda refs=(tags or [image_id]): _checked(_docker(['image', 'rm', *refs])))


def _volumes(plan):
    done = _docker(['volume', 'ls', '--filter', f'label={LABEL}=1', '--format', '{{.Name}}'])
    if done.returncode:
        plan.notes.append('volumes: docker unavailable: ' + (done.stderr or '').strip()[:200])
        return
    for row in _inspect('volume', done.stdout.split()):
        labels = row.get('Labels') or {}
        created = _docker_time(labels.get(f'{LABEL}.created')) or _docker_time(row.get('CreatedAt'))
        if _owned(plan, 'volumes', row['Name'], labels, created):
            plan.add('volumes', row['Name'], 0, 'factory volume (removal fails while a container uses it)',
                     lambda name=row['Name']: _checked(_docker(['volume', 'rm', name])))


def _buildx(plan):
    done = _docker(['buildx', 'inspect', BUILDX_BUILDER])
    if done.returncode:
        plan.notes.append(f'buildx-cache: no dedicated builder {BUILDX_BUILDER!r}; the default builder is shared '
                          'and is never pruned by cleanup')
        return
    if plan.older_than is None:
        plan.skip('buildx-cache', BUILDX_BUILDER, 'builder cache is not task-scoped; use --older-than')
        return
    args = ['buildx', 'prune', '--builder', BUILDX_BUILDER, '-f', '--filter', f'until={int(plan.older_than)}s']
    plan.add('buildx-cache', BUILDX_BUILDER, 0, f'dedicated factory buildx builder cache unused for '
             f'{human_age(plan.older_than)}',
             lambda: _checked(_docker(args, timeout=1800)))


def _mailboxes(plan, extra):
    roots = [Path(p).expanduser() for p in extra]
    if os.environ.get('FACTORY_LAB_MAILBOX'):
        roots.append(Path(os.environ['FACTORY_LAB_MAILBOX']).expanduser())
    roots.append(plan.home / 'lab-mailbox')
    out, seen = [], set()
    for root in roots:
        if (root / 'requests').is_dir() and root.resolve() not in seen:
            seen.add(root.resolve())
            out.append(root.resolve())
    return out


def _mailbox_scan(plan, mailboxes):
    """{mailbox root: (finished request dirs with age info, digests unfinished requests need)}."""
    from .lab_mailbox import Mailbox
    found = {}
    for root in mailboxes:
        box = Mailbox(root)
        finished, needed = [], set()
        for request_id in box.requests():
            directory = root / 'requests' / request_id
            try:
                state = box.thread(request_id)['state']
                package = box.package(request_id)
            except (OSError, ValueError) as exc:
                state, package = f'unreadable ({str(exc)[:60]})', {}
            if state in MAILBOX_TERMINAL:
                finished.append((request_id, directory, state, (package.get('origin') or {}).get('task_id')))
                continue
            files = directory / 'files'
            if files.is_dir():
                needed.update(p.name for p in files.iterdir())
            try:
                needed.update(box.release_blobs(request_id))
            except (OSError, ValueError):
                pass
            plan.skip('mailbox', request_id, f'request is {state}')
        found[root] = (finished, needed)
    return found


def _mailbox(plan, scan):
    for root, (finished, _) in scan.items():
        for request_id, directory, state, task_id in finished:
            size, newest = tree(directory)
            if task_id and task_id in plan.protected_tasks():
                plan.skip('mailbox', request_id, f'task {task_id} is {plan.states[task_id]["status"]}')
                continue
            if (task_id and task_id in plan.selected) or plan.old(newest):
                plan.add('mailbox', request_id, size, f'{state} request, idle {human_age(plan.now - newest)}',
                         lambda directory=directory, root=root: remove_path(directory, root / 'requests'))


def _blob_stores(plan, extra, mailboxes):
    roots = [Path(p).expanduser() for p in extra]
    roots += [m / 'blobs' for m in mailboxes]
    for key, suffix in (('FACTORY_LAB_BLOB_CACHE', ''), ('FACTORY_LAB_CACHE', 'blobs')):
        if os.environ.get(key):
            roots.append(Path(os.environ[key]).expanduser() / suffix)
    roots.append(plan.home / 'lab-blobs')
    out, seen = [], set()
    for root in roots:
        if root.is_dir() and root.resolve() not in seen:
            seen.add(root.resolve())
            out.append(root.resolve())
    return out


def _blobs(plan, stores, needed, keep_bytes):
    from .blobstore import BlobStore
    if keep_bytes is None and plan.older_than is None:
        plan.notes.append('blobs: give --keep-bytes and/or --older-than; nothing chosen')
        return
    for root in stores:
        store = BlobStore(root)
        try:
            pinned, views = store.pinned()
        except (OSError, ValueError) as exc:
            plan.skip('blobs', root, f'unreadable pin file, nothing collected: {exc}')
            continue
        if pinned or views:
            plan.notes.append(f'blobs: {root}: {len(pinned)} pinned blobs, {len(views)} pinned views kept')
        for sha, size, used in store.collectable(keep_bytes, plan.older_than, protect=needed, now=plan.now):
            plan.add('blobs', f'{root.name}/{sha[:16]}', size, f'unpinned, unused for {human_age(plan.now - used)}',
                     lambda store=store, sha=sha: store.remove(sha))


def _pack_views(plan, stores):
    from .blobstore import BlobStore
    for root in stores:
        base = root / 'views'
        if not base.is_dir():
            continue
        try:
            _, pinned = BlobStore(root).pinned()
        except (OSError, ValueError) as exc:
            plan.skip('pack-views', root, f'unreadable pin file: {exc}')
            continue
        for view in sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith('.')):
            marker = view / '.complete'
            stamp = marker.stat().st_mtime if marker.is_file() else view.stat().st_mtime
            if view.name in pinned:
                plan.skip('pack-views', view.name, 'pinned')
            elif plan.older_than is None:
                plan.skip('pack-views', view.name, 'views are shared; clean them with --older-than')
            elif plan.old(stamp):
                size = tree(view)[0]
                plan.add('pack-views', f'{root.name}/views/{view.name}', size,
                         f'unpinned view, made {human_age(plan.now - stamp)} ago (blobs stay in the cache)',
                         lambda store=BlobStore(root), name=view.name: store.drop_view(name))


def _jobs(plan, jobq_dir):
    if jobq_dir is None:
        try:
            from .config import JOBQ_BIN
            from .jobs import default_queue
            jobq_dir = os.environ.get('JOBQ_DIR') or default_queue(JOBQ_BIN)
        except Exception:  # noqa: BLE001
            plan.notes.append('jobs: no job queue directory found')
            return
    queue = Path(jobq_dir).expanduser()
    if not queue.is_dir():
        return
    for path in sorted(queue.glob('job-*.json')):
        try:
            job = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        name = str(job.get('name', ''))
        if not name.startswith('factory:'):
            continue                                 # another user's job on the shared queue
        attempt = name.split(':', 1)[1]
        task_id = plan.attempts.get(attempt)
        if task_id is None:
            continue                                 # another factory home's job
        if job.get('state') not in JOB_TERMINAL:
            plan.skip('jobs', job['id'], f'job is {job.get("state")}')
            continue
        if task_id in plan.protected_tasks():
            plan.skip('jobs', job['id'], f'task {task_id} is {plan.states[task_id]["status"]}')
            continue
        if not (task_id in plan.selected or plan.old(job.get('end'))):
            continue
        files = [path, queue / f'{job["id"]}.log', queue / 'env' / f'{job["id"]}.json']
        size = sum(tree(f)[0] for f in files if f.exists())

        def remove(files=files):
            with _queue_lock(queue):
                for file in files:
                    if file.exists():
                        remove_path(file, queue)
        plan.add('jobs', job['id'], size, f'{job.get("state")} job of task {task_id}', remove)


@contextmanager
def _queue_lock(queue):
    try:
        import fcntl
    except ImportError:
        yield
        return
    with (queue / 'lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _tmp(plan, caches, stores):
    """Crash leftovers only: everything here is normally removed by the code that made it."""
    places = []
    system = Path(tempfile.gettempdir())
    uid = os.getuid() if hasattr(os, 'getuid') else None
    for pattern in TMP_PREFIXES:
        places += [(p, system) for p in system.glob(pattern)
                   if uid is None or p.lstat().st_uid == uid]
    places += [(p, plan.home) for p in plan.home.glob('tmp*') if p.is_dir()]
    for cache in caches:
        places += [(p, cache / 'tmp') for p in (cache / 'tmp').glob('*')] if (cache / 'tmp').is_dir() else []
    for store in stores:
        places += [(p, store / 'partial') for p in (store / 'partial').glob('*')] if (store / 'partial').is_dir() else []
        places += [(p, store / 'views') for p in (store / 'views').glob('.staging-*')]
    for row in registry(plan.home):
        if row.get('target') == 'tmp' and row.get('path') and Path(row['path']).exists():
            path = Path(row['path'])
            if row.get('task_id') and row['task_id'] in plan.protected_tasks():
                plan.skip('tmp', path, f'task {row["task_id"]} is {plan.states[row["task_id"]]["status"]}')
            elif row.get('task_id') in plan.selected or plan.old(tree(path)[1], TMP_MIN_AGE):
                plan.add('tmp', path, tree(path)[0], 'registered scratch of a finished task',
                         lambda path=path: remove_path(path, path.parent))
    for path, root in places:
        size, newest = tree(path)
        if plan.old(newest, TMP_MIN_AGE):
            plan.add('tmp', path, size, f'leftover, untouched for {human_age(plan.now - newest)}',
                     lambda path=path, root=root: remove_path(path, root))


def build_plan(home, *, tasks=(), older_than=None, all_finished=False, targets=None, keep_bytes=None,
               blob_stores=(), mailboxes=(), build_caches=(), jobq_dir=None, now=None):
    targets = [t for t in TARGETS if t not in OPT_IN] if not targets else list(targets)
    unknown = set(targets) - set(TARGETS)
    if unknown:
        raise ValueError('Unknown target: ' + ', '.join(sorted(unknown)))
    if not (tasks or older_than is not None or all_finished):
        raise ValueError('Choose a scope: --task ID, --older-than AGE or --all-finished')
    plan = Plan(home, tasks, older_than, all_finished, targets, time.time() if now is None else now)
    boxes = _mailboxes(plan, mailboxes)
    caches = _build_caches(plan, build_caches)
    stores = _blob_stores(plan, blob_stores, boxes)
    need_scan = {'mailbox', 'blobs'} & plan.targets
    scan = _mailbox_scan(plan, boxes) if need_scan else {}
    needed = set().union(*[n for _, n in scan.values()]) if scan else set()
    if 'worktrees' in plan.targets:
        _worktrees(plan)
    if 'build-slots' in plan.targets:
        _build_slots(plan, caches)
    if 'containers' in plan.targets:
        _containers(plan)
    if 'images' in plan.targets:
        _images(plan)
    if 'volumes' in plan.targets:
        _volumes(plan)
    if 'buildx-cache' in plan.targets:
        _buildx(plan)
    if 'mailbox' in plan.targets:
        _mailbox(plan, scan)
    if 'pack-views' in plan.targets:
        _pack_views(plan, stores)
    if 'blobs' in plan.targets:
        _blobs(plan, stores, needed, keep_bytes)
    if 'jobs' in plan.targets:
        _jobs(plan, jobq_dir)
    if 'tmp' in plan.targets:
        _tmp(plan, caches, stores)
    if 'mailbox' not in plan.targets:      # the scan's own skips only matter when mailbox is a target
        plan.skipped = [s for s in plan.skipped if s['target'] != 'mailbox']
    return plan


def apply(plan):
    """Delete the plan's items in order; one failure does not stop the rest. Returns the applied rows."""
    rows = []
    for item in plan.items:
        try:
            item['remove']()
            rows.append(dict(item, removed=True))
        except Exception as exc:  # noqa: BLE001 - report every failure, keep going
            rows.append(dict(item, removed=False, error=str(exc)[:300]))
    return rows


def report(plan, applied=None, as_json=False):
    rows = applied if applied is not None else plan.items
    total = sum(r['size'] for r in rows if applied is None or r.get('removed'))
    public = [{k: v for k, v in r.items() if k != 'remove'} for r in rows]
    if as_json:
        return json.dumps(dict(home=str(plan.home), dry_run=applied is None, tasks=sorted(plan.selected),
                               items=public, skipped=plan.skipped, notes=plan.notes, total_bytes=total), indent=2)
    lines = [f'{"DRY RUN: nothing deleted" if applied is None else "APPLIED"} · home {plan.home} · '
             f'tasks {", ".join(sorted(plan.selected)) or "none"}']
    width = max([len(r['item']) for r in public] + [4])
    width = min(width, 70)
    lines.append(f'{"TARGET":<13} {"ITEM":<{width}} {"SIZE":>8}  REASON')
    for row in public:
        status = '' if applied is None else ('removed · ' if row['removed'] else f'FAILED ({row["error"]}) · ')
        lines.append(f'{row["target"]:<13} {row["item"][:width]:<{width}} {human(row["size"]):>8}  {status}{row["reason"]}')
    lines.append(f'TOTAL {human(total)} ({total} bytes) in {sum(1 for r in public if applied is None or r["removed"])} items')
    if plan.skipped:
        lines.append(f'kept {len(plan.skipped)}:')
        lines += [f'  {s["target"]:<13} {s["item"][:70]}  {s["reason"]}' for s in plan.skipped]
    lines += [f'note: {n}' for n in plan.notes]
    if applied is None and plan.items:
        lines.append('run again with --apply to delete the items above')
    return '\n'.join(lines)


# ---- command line ----------------------------------------------------------------------------------
def main(argv=None, home=None):
    raw = list(sys.argv[1:] if argv is None else argv)
    if raw[:1] and raw[0] in {'pin', 'unpin', 'pins'}:
        return _pins(raw[0], raw[1:])
    parser = argparse.ArgumentParser(prog='cleanup', description='Remove what finished factory work left behind. '
                                     'Dry run unless --apply. See docs/architecture/factory/CLEANUP.md. '
                                     'Pins: cleanup pin|unpin|pins --store DIR ...')
    parser.add_argument('--home', default=home, help='factory home (default FACTORY_HOME or ~/.jiuwenswarm-factory)')
    parser.add_argument('--task', action='append', default=[], help='a finished task (repeatable)')
    parser.add_argument('--older-than', help='age, e.g. 12h, 7d: finished tasks and untracked leftovers this old')
    parser.add_argument('--all-finished', action='store_true', help='every finished task of the home')
    parser.add_argument('--target', action='append', choices=TARGETS,
                        help='what to clean (repeatable); default all but blobs and images')
    parser.add_argument('--keep-bytes', help='blobs: collect least recently used until the cache fits, e.g. 500G')
    parser.add_argument('--blob-store', action='append', default=[], help='extra blob cache directory')
    parser.add_argument('--mailbox', action='append', default=[], help='extra lab mailbox directory')
    parser.add_argument('--build-cache', action='append', default=[], help='extra lab build cache directory')
    parser.add_argument('--jobq-dir', help='job queue directory (default JOBQ_DIR or the lab kit queue)')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', default=True, help='list only (default)')
    mode.add_argument('--apply', action='store_true', help='delete the listed items')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(raw)
    home = home_path(args.home)
    try:
        older = parse_age(args.older_than) if args.older_than else None
        keep = parse_bytes(args.keep_bytes) if args.keep_bytes is not None else None
        with home_lock(home, hold=args.apply):
            plan = build_plan(home, tasks=args.task, older_than=older, all_finished=args.all_finished,
                              targets=args.target, keep_bytes=keep, blob_stores=args.blob_store,
                              mailboxes=args.mailbox, build_caches=args.build_cache, jobq_dir=args.jobq_dir)
            applied = apply(plan) if args.apply else None
    except Refused as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 3
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(report(plan, applied, args.json))
    return 1 if applied and not all(r['removed'] for r in applied) else 0


def _pins(command, raw):
    from .blobstore import BlobStore
    parser = argparse.ArgumentParser(prog=f'cleanup {command}')
    parser.add_argument('--store', required=True, help='blob cache directory')
    if command != 'pins':
        parser.add_argument('name')
    if command == 'pin':
        parser.add_argument('--release', help='release document (JSON); pins every blob it names')
        parser.add_argument('--blob', action='append', default=[], help='blob digest (repeatable)')
        parser.add_argument('--view', action='append', default=[], help='view name (repeatable)')
        parser.add_argument('--note', default='')
    args = parser.parse_args(raw)
    store = BlobStore(args.store)
    try:
        if command == 'pins':
            print(json.dumps(store.pins(), indent=2))
        elif command == 'unpin':
            print('unpinned' if store.unpin(args.name) else 'no such pin')
        else:
            digests = list(args.blob)
            if args.release:
                from .release import blobs
                document = json.loads(Path(args.release).read_text())
                digests += [row['sha256'] for row in blobs(document.get('document', document), parts=True)]  # shard parts too
            print(store.pin(args.name, digests, args.view, args.note))
    except (OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
