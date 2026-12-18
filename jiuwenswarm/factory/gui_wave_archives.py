"""Read retained wave attempts without treating a stage verdict as a wave result."""
from contextlib import ExitStack, contextmanager, suppress
from itertools import islice
import json
import os
from pathlib import Path
import re
import stat

from .gui_wave_attempts import STAGES, diagnostic, failure_details, failed_result, model_bridge_failed, valid_time


# Only archive containers and attempt directories are eligible. In particular,
# neither the active wave's own files nor .campaigns receipts are legacy attempts.
_CONTAINERS = ('.attempts', '.wave-attempts', '.archives', '.wave-archives',
               'attempts', 'wave-attempts', 'archives', 'wave-archives')
# Legacy archives use tempfile suffixes. Recorded starts have separate UUIDs.
_ATTEMPT = re.compile(r'attempt-[a-z0-9_]{8}')
_IDENTITY = ('campaign_id', 'wave_id', 'iteration', 'attempt_id')
_MAX_BYTES = 64 * 1024
_MAX_ATTEMPTS = 64
_MAX_CANDIDATES = 256


@contextmanager
def _directory(path, parent=None):
    """Pin each component while opening its children; never follow directory links."""
    if os.name != 'posix':
        raise OSError('Safe archive traversal requires POSIX directory descriptors')
    with ExitStack() as stack:
        for component in path.parts:
            if component == '..':
                raise ValueError('Invalid archive directory')
            parent = os.open(component, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        yield parent


@contextmanager
def _receipt(directory, name):
    def unique_fields(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError('Duplicate field in wave receipt')
        return result

    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_BYTES:
            raise ValueError('Invalid wave receipt')
        data = os.read(fd, _MAX_BYTES + 1)
        if len(data) != info.st_size:
            raise ValueError('Incomplete wave receipt')
        record = json.loads(data, object_pairs_hook=unique_fields)
        if not isinstance(record, dict):
            raise ValueError('Invalid wave receipt')
        yield record, fd
    finally:
        os.close(fd)


def _read(directory, name):
    with _receipt(directory, name) as (record, _):
        return record


def _folders(directory):
    with os.scandir(directory) as entries:
        return {entry.name for entry in islice(entries, _MAX_CANDIDATES) if entry.is_dir(follow_symlinks=False)}


def _stage_status(directory, identity, stage, folder):
    try:
        with _directory(Path(folder), directory) as run:
            status = _read(run, 'status.json')
    except FileNotFoundError:
        return dict(stage=stage)
    if not _matches(status, identity):
        raise ValueError('Mismatched stage receipt')
    state = status.get('state')
    details = (failure_details(f'{stage.title()} {state}', stage=stage)
               if state in ('failed', 'rejected') else dict(stage=stage))
    if stage == 'planner' and state == 'awaiting_cc':
        details = dict(
            stage=stage,
            reason='Planner awaiting missing capability capsules',
            error_id='planner_awaiting_cc',
        )
    if state == 'failed':
        error = status.get('error')
        if stage == 'planner' and isinstance(error, str) and error.startswith('TLC unavailable:'):
            tool = 'planner_java_unavailable' if 'FACTORY_JAVA' in error else 'planner_tlc_unavailable'
            details = diagnostic(tool, stage)
        elif model_bridge_failed(error):
            details = diagnostic('model_bridge_unavailable', stage)
    if state in ('running', 'succeeded', 'failed', 'rejected', 'awaiting_cc'):
        details['stage_status'] = state
    return details


def _lab_has_wave_candidates(directory, wave_id: str | None) -> bool:
    """Distinguish post-Factory Lab candidate receipts from pre-admission baseline seed files."""
    if not wave_id:
        return False
    prefix = f'{wave_id}-'
    try:
        with _directory(Path('lab'), directory) as lab_fd:
            with os.scandir(lab_fd) as entries:
                for entry in islice(entries, _MAX_CANDIDATES):
                    if entry.name.startswith(prefix):
                        return True
    except OSError:
        return False
    return False


def _stage(directory, identity):
    if (type(identity.get('iteration')) is int
            and all(isinstance(identity.get(k), str) and identity[k] for k in ('campaign_id', 'wave_id', 'attempt_id'))):
        with suppress(FileNotFoundError):
            marker = _read(directory, 'wave-stage.json')
            if _matches(marker, identity, required=True) and marker.get('stage') in STAGES:
                stage, folder = marker['stage'], marker.get('run_id')
                prefix = {'intent': 'intent', 'planner': 'plan'}.get(stage)
                if prefix and isinstance(folder, str) and re.fullmatch(prefix + r'-[0-9]{8}T[0-9]{6}Z-[a-f0-9]{6}', folder):
                    return _stage_status(directory, identity, stage, folder)
                return dict(stage=stage)
    folders = _folders(directory)
    has_factory = any(re.fullmatch(r'factory-[1-9][0-9]{0,3}', name) for name in folders)
    if 'lab' in folders and (has_factory or _lab_has_wave_candidates(directory, identity.get('wave_id'))):
        return dict(stage='lab')
    if has_factory:
        return dict(stage='factory')
    for prefix, stage in (('plan-', 'planner'), ('intent-', 'intent')):
        # Native folder names start with a UTC timestamp. Use the latest attempt
        # of this stage rather than a failure from a superseded Planner retry.
        latest = max((name for name in folders if name.startswith(prefix)), default=None)
        if latest:
            return _stage_status(directory, identity, stage, latest)
    return dict(stage='worker')


def stage_evidence(directory: Path) -> dict:
    """Last identifiable phase for a worker that left no terminal result."""
    try:
        with _directory(directory.absolute()) as fd:
            identity = {}
            with suppress(FileNotFoundError):
                request = _read(fd, 'wave-request.json')
                identity = {key: request[key] for key in _IDENTITY if key in request}
            return _stage(fd, identity)
    except (OSError, ValueError, RecursionError):
        return dict(stage='worker')


def _pending_result(directory, request):
    try:
        return _read(directory, 'wave-result.json')
    except FileNotFoundError:
        # Fresh Bluezone writes a private worker result before the controller
        # certifies the wave. Only a scoped failure can be recovered from it.
        from .fresh_bluezone import MODE
        if isinstance(request.get(MODE), dict):
            return _read(directory, 'worker-result.json')
        return {}


def observe_start(root, row, *, managed):
    """Project a pending start without trusting a different attempt's files or rewriting history."""
    directory = root / row['wave_id']
    active = managed
    try:
        with _directory(directory.absolute()) as fd:
            identity = {key: row[key] for key in _IDENTITY}
            with _receipt(fd, 'wave-request.json') as (request, request_fd):
                owner = request.get('attempt_id')
                if (not isinstance(owner, str) or not re.fullmatch('attempt-[a-f0-9]{32}', owner)
                        or not _matches(request, dict(identity, attempt_id=owner), required=True)):
                    return dict(row, status='incomplete')
                if owner != identity['attempt_id']:
                    return dict(row, **diagnostic('superseded', row['stage']), status='superseded')
                active = managed or _worker_active(request_fd)
            if not managed:
                with suppress(FileNotFoundError):
                    result = _pending_result(fd, request)
                    if (result.get('status') == 'failed' and result.get('terminal', True) is True
                            and _matches(result, identity, required=True)):
                        row.update(failed_result(result), status='failed', terminal=True)
                        finished = result.get('finished_at')
                        if valid_time(finished) and finished >= row['started_at']:
                            row['finished_at'] = finished
                        return row
            row.update(_stage(fd, identity))
    except (OSError, ValueError, RecursionError):
        pass
    if not active:
        row['status'] = 'incomplete'
    return row


def _worker_active(request_fd):
    # The executor holds an exclusive lock on this exact request for the dispatch.
    try:
        import fcntl
        fcntl.flock(request_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except (ImportError, OSError):
        pass
    return False


def _matches(record, identity, *, required=False):
    if required and not identity.keys() <= record.keys():
        return False
    return all(key not in record or (type(record[key]) is type(value) and record[key] == value)
               for key, value in identity.items())


def _candidates(root, waves):
    # A retained archive may be grouped by wave or store its attempts together.
    # In either case require the original request, never infer scope from a path.
    containers = []
    for wave in waves:
        containers.extend(((Path(wave), wave), (Path(f'.{wave}-attempts'), wave)))
        for name in _CONTAINERS:
            containers.extend(((Path(name) / wave, wave), (Path(wave) / name, wave)))
    containers.extend((Path(name), None) for name in _CONTAINERS)
    for path, wave in containers:
        with suppress(OSError):
            with _directory(path, root) as directory:
                for name in sorted(_folders(directory)):
                    if _ATTEMPT.fullmatch(name):
                        yield directory, Path(name), name, wave
    # Bluezone 5x128 preadmission archives also live at .campaigns/<wave_id>-attempt-<8chars>/wave/
    # (strictly wave-prefixed; bare .campaigns/attempt-* entries are intentionally excluded).
    with suppress(OSError):
        with _directory(Path('.campaigns'), root) as campaigns_dir:
            for name in sorted(_folders(campaigns_dir)):
                for wave in waves:
                    prefix = f'{wave}-'
                    if not name.startswith(prefix):
                        continue
                    attempt_id = name[len(prefix):]
                    if not _ATTEMPT.fullmatch(attempt_id):
                        continue
                    rel = Path(name)
                    with suppress(OSError):
                        with _directory(rel, campaigns_dir) as outer_fd:
                            if 'wave' in _folders(outer_fd):
                                rel = rel / 'wave'
                    yield campaigns_dir, rel, attempt_id, wave
                    break


def _attempt(directory, attempt_id, campaign_id, waves, expected_wave):
    request = _read(directory, 'wave-request.json')
    wave = request.get('wave_id')
    if not isinstance(wave, str) or wave not in waves or (expected_wave and expected_wave != wave):
        return None
    identity = dict(campaign_id=campaign_id, wave_id=wave, iteration=waves[wave], attempt_id=attempt_id)
    if not {'campaign_id', 'iteration'} <= request.keys() or not _matches(request, identity):
        return None
    row = dict(identity, source='archive', status='incomplete', terminal=False)
    started = request.get('started_at')
    if valid_time(started):
        row['started_at'] = float(started)
    try:
        result = _read(directory, 'wave-result.json')
    except FileNotFoundError:
        return dict(row, **_stage(directory, identity))
    # M2 failed worker results only contained status and error. Success always
    # included a wave ID. Explicit identity fields must agree in both formats.
    if not _matches(result, identity):
        return None
    if result.get('terminal', True) is not True:
        return dict(row, **_stage(directory, identity))
    status = result.get('status')
    if status == 'failed' and isinstance(result.get('error'), str):
        row.update(failed_result(result))
    elif status == 'completed' and result.get('wave_id') == wave and not result.get('error'):
        row['stage'] = 'lab'
    else:
        return None
    finished = result.get('finished_at')
    if valid_time(finished) and finished >= row.get('started_at', 0):
        row['finished_at'] = float(finished)
    return dict(row, status=status, terminal=True)


def archived_attempts(root: Path, campaign: dict) -> list[dict]:
    """Return scoped historical observations only. They never authorize recovery."""
    campaign_id = campaign.get('campaign_id')
    current = campaign.get('current_iteration')
    size = campaign.get('iterations_k', current)
    if (not isinstance(campaign_id, str) or not re.fullmatch(r'crun-[a-f0-9]{12}', campaign_id)
            or type(current) is not int or type(size) is not int or not 1 <= current <= size <= 20):
        return []
    waves = {f'gui-wave-{campaign_id}-iter{i}': i for i in range(1, current + 1)}
    rows = {}
    with suppress(OSError, ValueError):
        with _directory(root.absolute()) as directory:
            for container, rel_path, attempt_id, wave in islice(_candidates(directory, waves), _MAX_CANDIDATES):
                with suppress(OSError, ValueError, RecursionError):
                    with _directory(rel_path, container) as attempt:
                        row = _attempt(attempt, attempt_id, campaign_id, waves, wave)
                    if row:
                        key = row['wave_id'], attempt_id
                        # Two different records claiming the same identity are ambiguous.
                        rows[key] = row if rows.get(key, row) == row else None
    ordered = sorted((row for row in rows.values() if row), key=lambda r: (r['iteration'], r['attempt_id']))
    return ordered[:_MAX_ATTEMPTS]
