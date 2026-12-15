"""Lease and read-only projection of pending Cockpit recovery receipts."""

from contextlib import ExitStack, closing
import fcntl
import json
import math
import os
import re
import sqlite3

from . import run_pause, run_record, scheduler_handoff
from .contract import atomic_json
from .gui_wave_isolation import file_lease
from .gui_wave_recovery import object_file, require, retained_path


PENDING_STATUSES = frozenset({'accepted', 'pause_released'})


def _incumbent_paths(root, home):
    return root / '.gui-wave.lock', home / 'controller.lock'


def _inode(stat):
    return [stat.st_dev, stat.st_ino]


def incumbent_pins(root, home):
    return [_inode(retained_path(lock).stat()) for lock in _incumbent_paths(root, home)]


def publish_pending(path, receipt, locks):
    """Publish a pending receipt with an exclusive lease already held on its inode."""
    atomic_json(path, receipt, before_publish=lambda pending: locks.enter_context(
        file_lease(pending, 'Another owner holds the pending recovery receipt')))


def _open_retained(path, stack):
    fd = os.open(retained_path(path), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    stack.callback(os.close, fd)
    require(os.path.samestat(os.fstat(fd), retained_path(path).stat()), 'Retained inode changed')
    return fd


def _sqlite_identity(path):
    try:
        stat = retained_path(path).stat()
    except FileNotFoundError:
        if path.is_symlink():
            raise
        return None
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _native_records(home, task_id):
    metadata = object_file(home / 'planner_handoff' / 'metadata.json')
    run_id = scheduler_handoff.compute_run_id(home, task_id)
    require(metadata.get('schema') == scheduler_handoff.HANDOFF and metadata.get('mode') == 'live'
            and metadata.get('task_id') == task_id and metadata.get('run_id') == run_id,
            'Retained store does not match the admitted Factory task')
    database, wal, shm, journal = (home / f'factory.sqlite{suffix}' for suffix in ('', '-wal', '-shm', '-journal'))
    files = (database, wal, shm, journal)
    before = tuple(_sqlite_identity(path) for path in files)
    require(before[0] is not None and before[3] is None, 'No safe retained SQLite snapshot')
    # Immutable SQLite reads can omit committed WAL frames. Use read-only SHM
    # for an existing WAL, and fail closed if SQLite cannot read that index.
    has_wal = before[1] is not None and before[1][2] > 0
    if has_wal:
        require(before[2] is not None, 'Retained WAL has no read-only index')
        uri = '?mode=ro&readonly_shm=1'
    else:
        uri = '?mode=ro&immutable=1'
    with closing(sqlite3.connect(database.as_uri() + uri, uri=True, timeout=0)) as db:
        db.execute('PRAGMA temp_store=MEMORY')
        db.execute('BEGIN')
        require(not has_wal or db.execute('PRAGMA journal_mode').fetchone() == ('wal',),
                'SQLite did not open the retained WAL')
        require(db.execute('SELECT task_id FROM tasks').fetchall() == [(task_id,)],
                'Retained store contains a different Factory task')
        admission = db.execute(
            'SELECT "values", host_run FROM observations WHERE task_id=? AND kind=? AND obs_id=?',
            (task_id, run_record.CONTRACT_KIND, metadata['planner_handoff_receipt']),
        ).fetchone()
        require(admission is not None and json.loads(admission[1]) ==
                {'by': 'scheduler_handoff', 'module': run_record.__name__}
                and json.loads(admission[0])['planner_handoff']['run_id'] == run_id,
                'Retained store lacks the exact host admission')
        rows = db.execute(
            'SELECT obs_id, "values", host_run FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
            (task_id, run_pause.KIND),
        ).fetchall()
    require(before == tuple(_sqlite_identity(path) for path in files), 'Retained SQLite snapshot changed')
    return [(obs_id, json.loads(values), json.loads(host)) for obs_id, values, host in rows]


def _native_event(row, action):
    obs_id, values, host = row
    return (re.fullmatch(r'[a-f0-9]{32}', obs_id) and values.get('action') == action
            and isinstance(values.get('by'), str) and values['by']
            and host == {'by': values['by'], 'module': run_pause.__name__}
            and type(values.get('at')) in (float, int) and math.isfinite(values['at']))


def _reconcile_native(receipt, rows):
    pause_id = receipt['pause_id']
    published_release = receipt['status'] == 'pause_released'
    reason = f"Cockpit recovery {receipt['receipt_id']}"  # Native run_pause.resume reason.
    releases = [row for row in rows if row[1].get('reason') == reason]
    for index, pause in enumerate(rows):
        if pause[0] != pause_id:
            continue
        require(_native_event(pause, 'pause') and pause[1]['at'] <= receipt['accepted_at'],
                'Receipt does not match its native pause')
        if not published_release and index == len(rows) - 1 and not releases:
            return dict(status='reconciliation_required', code='interrupted_before_release',
                        detail='The recovery owner exited with the exact Factory pause still in force. '
                               'Operator reconciliation is required.')
        if index + 1 < len(rows):
            release = rows[index + 1]
            if (releases == [release] and _native_event(release, 'resume') and release[1]['by'] == 'operator'
                    and release[1].get('pause') == pause_id and receipt['accepted_at'] <= release[1]['at']):
                view = dict(status='reconciliation_required', code='interrupted_after_release',
                            detail='Factory committed the exact pause release. Operator reconciliation is required.')
                if published_release:
                    require(release[0] == receipt['release_id'], 'Published release differs from native evidence')
                else:
                    view.update(release_id=release[0], released_at=release[1]['at'])
                return view
        break
    raise ValueError('No exact native pause or release evidence')


def pending_status(path, receipt, root, wave_id):
    """Inspect a pending receipt and its exact owner without changing retained state."""
    try:
        checkpoint = receipt['checkpoint']
        task_id = receipt['task_id']
        batch = re.fullmatch(re.escape(wave_id) + r'-batch([1-9][0-9]*)', task_id)
        require(batch and receipt['wave_id'] == wave_id and re.fullmatch(r'[a-f0-9]{64}', checkpoint)
                and receipt['receipt_id'] == 'recovery-' + checkpoint
                and re.fullmatch(r'[a-f0-9]{32}', receipt['pause_id'])
                and type(receipt['accepted_at']) in (int, float) and math.isfinite(receipt['accepted_at']),
                'Malformed pending recovery receipt')
        if receipt['status'] == 'pause_released':
            require(re.fullmatch(r'[a-f0-9]{32}', receipt['release_id'])
                    and type(receipt['released_at']) in (int, float) and math.isfinite(receipt['released_at']),
                    'Malformed published release')
        home = retained_path(root / wave_id / f'factory-{batch[1]}', directory=True)
        with ExitStack() as stack:
            claim = _open_retained(path, stack)
            with os.fdopen(os.dup(claim)) as stream:
                require(json.load(stream) == receipt, 'Pending receipt changed')
            incumbents = _incumbent_paths(root, home)
            leases = [_open_retained(lock, stack) for lock in incumbents]
            pins = receipt.get('incumbent_locks')
            require(pins is None or pins == [_inode(os.fstat(fd)) for fd in leases],
                    'Incumbent recovery lock changed')
            try:
                fcntl.flock(claim, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                # Only the publisher locks this exact receipt inode exclusively.
                require(pins is not None, 'Receipt has no exact owner proof')
                return {}
            # A different owner already using either incumbent lock is ambiguous.
            for fd in leases:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            status = _reconcile_native(receipt, _native_records(home, task_id))
            require(all(os.path.samestat(os.fstat(fd), retained_path(lock).stat())
                        for lock, fd in zip(incumbents, leases, strict=True)), 'Incumbent recovery lock changed')
            return status
    except (KeyError, TypeError, ValueError, OverflowError, AttributeError, OSError, sqlite3.Error):
        return dict(status='reconciliation_required', code='recovery_evidence_ambiguous',
                    detail='The recovery owner or native pause release could not be verified. '
                           'Operator reconciliation is required.')
