"""Check an existing Cockpit wave or run one paired stock/seed qualification."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import fields
import json
import os
from pathlib import Path
import signal
import sqlite3
import subprocess
import sys
from threading import Event
from uuid import uuid4

from jiuwenswarm.factory import (
    bluezone_wave_dispatch, fresh_bluezone, fresh_bluezone_evidence, gui_wave_executor,
    gui_wave_isolation, lab_dispatcher,
)
from jiuwenswarm.factory.lab_report_custody import read_received_report
from jiuwenswarm.factory.redact import sanitize
from jiuwenswarm.factory.store import Store


_EXTERNAL_SETTINGS = ('FACTORY_BLUEZONE_LAB_', 'FACTORY_LAB_DISCORD_')


def check_dispatcher():
    # default_dispatcher initializes SQLite on open. Never initialize the Manager's
    # device queue or a placeholder file and mistake it for the shared dispatcher.
    path = Path(os.environ.get('FACTORY_LAB_DISPATCH_DB', ''))
    error = 'Set FACTORY_LAB_DISPATCH_DB to the existing shared Lab dispatcher database'
    if not path.is_absolute() or not path.is_file():
        raise ValueError(error)
    try:
        with closing(sqlite3.connect(path.resolve(strict=True).as_uri() + '?mode=ro', uri=True)) as db:
            required = {'jobs': {f.name for f in fields(lab_dispatcher.LabJob)},
                        'gpu_leases': {'target_id', 'gpu_id', 'job_id'}}
            tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            for name, columns in required.items():
                actual = {row[0] for row in db.execute('SELECT name FROM pragma_table_info(?)', (name,))}
                if name not in tables or not columns <= actual:
                    raise ValueError(error)
    except sqlite3.Error as exc:
        raise ValueError(error) from exc
    locks = Path(os.environ.get('FACTORY_GPU_LOCK_DIR', ''))
    if not locks.is_absolute() or not locks.is_dir():
        raise ValueError('Set FACTORY_GPU_LOCK_DIR to the provisioned GPU lock directory')
    return path.resolve(strict=True)


def _descendant(pid):
    # Bubblewrap creates its own session and PID namespace. Follow the host parent chain.
    seen = set()
    while pid > 1 and pid not in seen:
        seen.add(pid)
        # The command name in /proc/PID/stat can contain spaces and closing parentheses.
        fields = Path(f'/proc/{pid}/stat').read_bytes().rpartition(b')')[2].split()
        pid = int(fields[1])  # state, ppid, ...
        if pid == os.getpid():
            return True
    return False


def _gpu_usage(fresh, gpus, stop):
    """Require driver evidence for each executable. Device-wide VRAM can include unrelated work."""
    binaries = {'stock': fresh.files['stock'].stat(), 'seed': fresh.seed_binary.stat()}
    if os.path.samestat(binaries['stock'], binaries['seed']):
        raise ValueError('Stock and seed must be distinguishable executable files')
    peaks = {'stock': {}, 'seed': {}}
    while not stop.is_set():
        rows = subprocess.check_output(
            ['nvidia-smi', '--query-compute-apps=gpu_uuid,pid,used_memory', '--format=csv,noheader,nounits'],
            text=True, timeout=5,
        )
        for line in rows.splitlines():
            gpu, pid, used = map(str.strip, line.split(','))
            if gpu not in gpus or not pid.isdecimal() or not used.isdecimal() or int(used) == 0:
                continue
            try:
                if not _descendant(int(pid)):
                    continue
                executable = Path(f'/proc/{pid}/exe').stat()
            except (OSError, IndexError, ValueError):  # Race with a process exit.
                continue
            for role, expected in binaries.items():
                if os.path.samestat(executable, expected):
                    peaks[role][gpu] = max(peaks[role].get(gpu, 0), int(used))
        stop.wait(0.5)
    return peaks


def _verified_job(root, handoff, board):
    """Reconcile the immutable Manager receipt with the shared ledger without opening a runner."""
    task = bluezone_wave_dispatch.wave_task_id(root, handoff.get('attempt_id'))
    job_id = lab_dispatcher._job_id(task)
    with closing(sqlite3.connect(check_dispatcher().as_uri() + '?mode=ro', uri=True)) as db:
        db.row_factory = sqlite3.Row
        job = lab_dispatcher.HeterogeneousLabDispatcher._get(db, job_id)
        held = db.execute('SELECT 1 FROM gpu_leases WHERE job_id=?', (job_id,)).fetchone()
    if (not job or job.state != 'completed' or held or job.assigned_target != gui_wave_executor.BLUEZONE
            or job.campaign_id != handoff['continuous_campaign_id'] or job.wave_id != root.name
            or job.required_gpus != 2 or len(set(job.assigned_gpus)) != 2
            or set(job.assigned_gpus) != set(handoff['gpu_ids'])):
        raise ValueError('Expected a completed, released two-GPU Bluezone job')
    receipt = job.receipt
    if (receipt['job_id'] != job.job_id or receipt['task_id'] != task or job.payload['bluezone_wave_task'] != task
            or receipt['package_id'] != job.payload['package_id']):
        raise ValueError('Dispatch receipt differs from the queued job')
    rid = receipt['request_id']
    with Store.open_readonly(root / 'wave-lab') as store:
        request = store.read(task, rid + ':request')['values']
        observed, message = read_received_report(store, task, rid, store.read(task, rid + ':report'))
        attached, = observed['report']['files']
        native = store.read_artifact(task, attached['artifact_id'])
    if (not observed['valid'] or observed['evidence_id'] != receipt['evidence_id']
            or request['idem_key'] != job.job_id or request['package_id'] != receipt['package_id']
            or observed['report_sha256'] != receipt['manager_report_sha256']
            or message['body']['package_id'] != receipt['package_id'] or message['body']['outcome'] != receipt['outcome']
            or attached['name'] != 'lab-report.json' or native['sha256'] != receipt['report_sha256']
            or message['files'][0]['sha256'] != receipt['report_sha256']):
        raise ValueError('Manager report differs from the dispatch receipt')
    bluezone_wave_dispatch.verify_wave_report(root, handoff, board, job.campaign_id, receipt['report_sha256'])
    return job


def check_wave(directory):
    """Read back a completed Factory wave, without starting a new paid campaign."""
    root = directory.resolve(strict=True)
    result = gui_wave_executor.read_object(root / 'wave-result.json')
    handoff = gui_wave_executor.read_object(root / 'wave-handoff.json')
    board = gui_wave_executor.read_object(root / f'{root.name}-leaderboard.json')
    job = _verified_job(root, handoff, board)
    if (result['status'] != 'completed' or result['wave_id'] != job.wave_id or result.get('lab_dispatch') != job.receipt
            or result['report_sha256'] != job.receipt['report_sha256']):
        raise ValueError('Cockpit wave result differs from the verified queue receipt')
    return dict(wave_id=job.wave_id, campaign_id=job.campaign_id, queued_at=job.created_at, started_at=job.started_at,
                finished_at=job.finished_at, receipt={k: job.receipt[k] for k in (
                    'job_id', 'task_id', 'package_id', 'request_id', 'evidence_id', 'outcome',
                    'manager_report_sha256', 'report_sha256')})


def _summary(directory, attempt, profile):
    root = directory / 'qualification'
    handoff = gui_wave_executor.read_object(root / 'wave-handoff.json')
    board = gui_wave_executor.read_object(root / 'qualification-leaderboard.json')
    job = _verified_job(root, handoff, board)
    receipt = job.receipt
    gpus = set(profile['gpu_ids'])
    inputs = profile['inputs']
    if (job.campaign_id != directory.name or receipt['outcome'] != 'completed' or set(job.assigned_gpus) != gpus
            or handoff['attempt_id'] != attempt or handoff['fresh_inputs'] != inputs
            or board['results'] != [profile['seed'], profile['stock']]):
        raise ValueError('Seed profile differs from the dispatched comparison')
    pins = {'stock': inputs['stock']['executable_sha256'], 'model': inputs['model']['sha256']}
    summary = dict(schema='factory.bluezone-seed-verification/1', model_sha256=pins['model'],
                   queued_at=job.created_at, started_at=job.started_at, finished_at=job.finished_at,
                   receipt={k: receipt[k] for k in ('job_id', 'task_id', 'package_id', 'request_id',
                                                    'evidence_id', 'manager_report_sha256', 'report_sha256')})
    control = None
    for role in ('stock', 'seed'):
        row, pin = profile[role], inputs[role]
        if row['parity'] is not True:
            raise ValueError('Paired greedy parity failed')
        binding = dict(cell=None, delivery=None, runtime=inputs['seed_runtime'] if role == 'seed' else {},
                       executable_sha256=pin['executable_sha256'],
                       runtime_libraries={**pin['runtime_libraries'], **inputs['cuda_runtime_libraries']})
        control = fresh_bluezone_evidence._measurement(
            root, row, binding, pins, gpus, handoff['vram_limit_mib'], control)
        summary[role] = dict(commit=pin['commit'], executable_sha256=pin['executable_sha256'],
                             decode_tok_s=row['decode_tok_s'], gpu_results=row['gpu_results'])
    return summary


def _qualify(directory, attempt):
    if any(key.startswith(_EXTERNAL_SETTINGS) for key in os.environ):
        raise ValueError('The verification worker requires a private mailbox and disabled Discord notifications')
    check_dispatcher()
    gpus = gui_wave_executor._gpu_ids()
    fresh = fresh_bluezone.inputs()
    gui_wave_isolation.check_isolation()
    bluezone_wave_dispatch.preflight(directory / 'qualification', gpus)
    dispatcher = lab_dispatcher.default_dispatcher()
    budget = dispatcher.status()['targets'][gui_wave_executor.BLUEZONE]['vram_mib_per_gpu']
    stop = Event()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monitor = pool.submit(_gpu_usage, fresh, gpus, stop)
        try:
            profile = fresh_bluezone.qualify(directory, fresh, gpus, budget, attempt_id=attempt)
        finally:
            stop.set()
    peaks = monitor.result()
    summary = _summary(directory, attempt, profile)
    for role in ('stock', 'seed'):
        if peaks[role].keys() != gpus.keys() or not all(0 < mib <= budget for mib in peaks[role].values()):
            raise ValueError(f'Expected driver evidence within the VRAM budget for {role} on both GPUs')
        summary[role]['process_peak_mib'] = peaks[role]
    return sanitize(summary)


def run(directory: Path, timeout_s: int = 1800):
    if not directory.is_absolute() or not 1 <= timeout_s <= 3600:
        raise ValueError('Use a new absolute output directory and a timeout of 1–3600 seconds')
    check_dispatcher()
    directory.mkdir(mode=0o700)
    directory = directory.resolve(strict=True)
    attempt = uuid4().hex
    # The real dispatcher is shared, but the co-located mailbox and report store are private.
    env = {k: v for k, v in os.environ.items() if not k.startswith(_EXTERNAL_SETTINGS)}
    env.update(GIT_ALLOW_PROTOCOL='file', GIT_TERMINAL_PROMPT='0')
    command = [sys.executable, '-m', 'deploy.lab_agent.verify_bluezone_wave',
               '--output-dir', str(directory), '--worker', attempt]
    with subprocess.Popen(command, env=env, start_new_session=True, stdin=subprocess.DEVNULL) as worker:
        try:
            if worker.wait(timeout=timeout_s):
                raise RuntimeError('Bluezone qualification failed')
        except BaseException:
            if worker.poll() is None:
                gui_wave_executor.WaveExecutor._terminate(worker)
                worker.wait()
            gui_wave_executor.WaveExecutor._abandon_dispatch(directory, attempt)
            raise
    (directory / 'verified.json').replace(directory / 'summary.json')
    return gui_wave_executor.read_object(directory / 'summary.json')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument('--check-wave', type=Path, help='Read a completed Cockpit wave and verify its queue receipt')
    action.add_argument('--output-dir', type=Path, help='Run a stock/seed qualification in a new directory')
    parser.add_argument('--timeout-s', type=int, default=1800)
    parser.add_argument('--worker', help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.check_wave:
            print(json.dumps(check_wave(args.check_wave), indent=2))
        elif args.worker:
            report = _qualify(args.output_dir, args.worker)
            gui_wave_executor.write_json(args.output_dir / 'verified.json', report)
        else:
            def cancel(signum, _frame):
                raise SystemExit(128 + signum)

            signal.signal(signal.SIGTERM, cancel)
            signal.signal(signal.SIGHUP, cancel)
            print(json.dumps(run(args.output_dir, args.timeout_s), indent=2))
    except Exception as exc:
        parser.exit(1, sanitize(f'{type(exc).__name__}: {exc}\n'))


if __name__ == '__main__':
    main()
