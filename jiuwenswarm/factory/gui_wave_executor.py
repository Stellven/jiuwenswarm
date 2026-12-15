"""Managed execution of Cockpit waves through the Factory and Bluezone lab."""
from __future__ import annotations

import asyncio
import fcntl
from functools import lru_cache
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
from xml.etree import ElementTree

import yaml

from .contract import atomic_json
from .gui_wave_isolation import GPU_UUID, check_isolation, gpu_locks, lab_python
from .redact import sanitize

BLUEZONE = 'bluezone-sm89'
DEFAULT_ROOT = Path.home() / 'studio-runs' / 'run5-hillclimb'
WAVE_PATTERN = r'gui-wave-(?P<campaign>crun-[a-f0-9]{12})-iter(?P<iteration>[1-9][0-9]?)'
WAVE_ID = re.compile(WAVE_PATTERN)
MANAGED_WINNER = re.compile(rf'(?P<wave>{WAVE_PATTERN})-[1-9][0-9]*')
ACTOR_MODEL = 'gpt-6.2-sol'
CAPSULES = (
    'profiler.cuda_op_timer', 'compute.kernel_variant_evolver', 'compute.mamba_moe_fusion_methods',
    'runtime.speculative_decode_suite', 'compute.moe_router_fusion_methods',
    'compute.rmsnorm_epilogue_fusion_methods',
)


def read_object(path):
    value = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(value, dict):
        raise ValueError(f'{path.name} must contain a JSON object')
    return value


def write_json(path, value):
    atomic_json(path, sanitize(value))


def _configured_path(name, default):
    return Path(os.environ.get(name) or default).expanduser().resolve()


def _gpu_ids():
    result = subprocess.run(
        ['nvidia-smi', '--query-gpu=index,name,compute_cap,uuid', '--format=csv,noheader'],
        check=True, capture_output=True, text=True, timeout=8,
    )
    rows = [tuple(field.strip() for field in line.split(',')) for line in result.stdout.splitlines()]
    uuids = {uuid for _, name, sm, uuid in rows if 'RTX 4080 SUPER' in name and sm == '8.9'}
    devices = ElementTree.fromstring(subprocess.check_output(['nvidia-smi', '-q', '-x'], timeout=8))
    cards = {gpu.findtext('uuid'): gpu.findtext('minor_number', '') for gpu in devices.findall('gpu')
             if gpu.findtext('uuid') in uuids}
    if len(cards) != 2 or len(set(cards.values())) != 2 or any(
        not GPU_UUID.fullmatch(uuid) or not index.isascii() or not index.isdecimal()
        for uuid, index in cards.items()
    ):
        raise ValueError('Bluezone verification requires two distinct RTX 4080 SUPER sm_89 GPUs')
    return cards


def _inputs(root):
    paths = {
        'profile': _configured_path('FACTORY_BLUEZONE_OP_PROFILE', root / 'op_profile_sm89.json'),
        'stock': _configured_path('FACTORY_BLUEZONE_STOCK_BINARY',
                                  root.parent / 'run4-granite-production/build-cuda-sm89/bin/llama-server'),
        'model': _configured_path('FACTORY_BLUEZONE_MODEL',
                                  Path.home() / 'models/granite-4.0-h-tiny/granite-4.0-h-tiny-Q2_K.gguf'),
        'cuda': _configured_path('FACTORY_BLUEZONE_CUDA_ROOT', Path.home() / 'cuda-13.2'),
    }
    missing = [name for name in ('profile', 'model', 'stock') if not paths[name].is_file()]
    if not (paths['cuda'] / 'bin/nvcc').is_file():
        missing.append('CUDA toolkit')
    if missing:
        raise ValueError('Bluezone lab inputs unavailable: ' + ', '.join(missing))
    return paths


def resolve_target_spec(target, ontology):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', target):
        raise ValueError('Invalid Factory target profile')
    configured = os.environ.get('FACTORY_TARGET_SPEC_ROOT')
    roots = [Path(configured).expanduser()] if configured else []
    roots.append(ontology / 'examples/specs')
    for root in roots:
        candidate = root / f'{target}.target.yaml'
        if candidate.is_file():
            spec = yaml.safe_load(candidate.read_text(encoding='utf-8'))
            if (not isinstance(spec, dict) or spec.get('kind') != 'engine_spec'
                    or spec.get('spec_level') != 'target' or spec.get('id') != target):
                raise ValueError(f'Invalid target declaration in {candidate.name}')
            return candidate.resolve()
    raise ValueError(f'No ontology target declaration for {target}')


def _phase_succeeded(result, phase):
    if result.get('state') != 'succeeded':
        raise RuntimeError(f"{phase} {result.get('state', 'failed')}: {result.get('error') or 'see retained status'}")


def wave_id(campaign_id, iteration):
    value = f'gui-wave-{campaign_id}-iter{iteration}'
    if not WAVE_ID.fullmatch(value):
        raise ValueError('Invalid GUI wave identity')
    return value


class WaveExecutor:
    def __init__(self, root=None):
        self.root = Path(root).expanduser().resolve() if root else _configured_path(
            'FACTORY_CONTINUOUS_RUN_ROOT', DEFAULT_ROOT,
        )
        self._process_lock = threading.Lock()
        self._process = None
        self._closed = False

    @staticmethod
    def _terminate(process):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def close(self):
        with self._process_lock:
            self._closed = True
            if self._process is not None:
                self._terminate(self._process)

    def command_for(self, target):
        configured = os.environ.get('FACTORY_CONTINUOUS_RUN_EXECUTOR', '').strip()
        if os.environ.get('FACTORY_CONTINUOUS_RUN_MOCK', '').lower() in {'1', 'true', 'yes'}:
            return None
        if configured.lower() in {'off', 'mock', '0'}:
            return None
        if configured and configured.lower() not in {'auto', 'builtin', '1', 'true'}:
            command = shlex.split(configured)
            if command and shutil.which(command[0]):
                return command
            raise ValueError('Configured Cockpit wave executor is unavailable')
        if target != BLUEZONE:
            raise ValueError('The integrated Cockpit wave executor supports bluezone-sm89')
        return [sys.executable, '-m', 'jiuwenswarm.factory.gui_wave_executor']

    def run(self, campaign, iteration, spec, command):
        wave = wave_id(campaign['campaign_id'], iteration)
        directory = self.root / wave
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / '.gui-wave.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another Cockpit worker owns the wave lab') from None
            parent = self._parent(campaign, spec)
            directory.mkdir(mode=0o700)
            request = directory / 'wave-request.json'
            outcome = directory / 'wave-result.json'
            write_json(request, dict(spec, wave_id=wave, campaign_id=campaign['campaign_id'], parent=parent))
            env = dict(os.environ, FACTORY_ACTOR_MODEL=ACTOR_MODEL, PYTHONDONTWRITEBYTECODE='1')
            env.pop('COCKPIT_OPERATOR_TOKEN', None)
            env.setdefault('FACTORY_PLANNER_MODEL', ACTOR_MODEL)
            env.setdefault('FACTORY_SCHEDULER_MODEL', ACTOR_MODEL)
            timeout = int(os.environ.get('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '28800'))
            with tempfile.TemporaryFile() as log:
                with self._process_lock:
                    if self._closed:
                        raise RuntimeError('Cockpit is shutting down')
                    child = subprocess.Popen(
                        [*command, str(request), str(outcome)], env=env, start_new_session=True,
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                    )
                    self._process = child
                try:
                    code = child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    self._terminate(child)
                    child.wait()
                    raise RuntimeError(f'Wave exceeded its {timeout}-second execution budget') from None
                finally:
                    self._terminate(child)
                    with self._process_lock:
                        self._process = None
                    log.seek(0, os.SEEK_END)
                    log.seek(max(0, log.tell() - 65536))
                    (directory / 'worker.log').write_text(
                        sanitize(log.read().decode(errors='replace')), encoding='utf-8',
                    )
            result = read_object(outcome) if outcome.is_file() else {}
            if code or result.get('error'):
                raise RuntimeError(result.get('error') or f'Wave worker exited {code}; see worker.log')
            return verified_completion(directory, campaign['campaign_id'], iteration, spec['target_profile'])

    def _parent(self, campaign, spec):
        requested = spec.get('parent_winner')
        choice = spec.get('resolved_parent_winner', requested)
        if requested not in (None, '', 'latest', choice):
            raise ValueError('Requested and resolved starting points disagree')
        if choice in (None, '') and requested != 'latest':
            return None
        if choice in (None, '', 'latest'):
            raise ValueError('No certified parent is available for latest')
        if not isinstance(choice, str):
            raise ValueError('Starting point must identify a managed wave winner')
        named_wave, separator, candidate = choice.partition(':')
        candidate = candidate if separator else named_wave
        identity = MANAGED_WINNER.fullmatch(candidate)
        if identity is None:
            raise ValueError('Starting point must identify a managed wave winner')
        prior = identity['wave']
        if separator and named_wave != prior:
            raise ValueError('Starting point candidate belongs to a different wave')
        source_iteration = int(identity['iteration'])
        same_campaign = identity['campaign'] == campaign.get('campaign_id')
        if same_campaign and source_iteration >= spec['iteration']:
            raise ValueError('Starting point must come from an earlier iteration')
        if requested == 'latest':
            previous = campaign['iterations'][spec['iteration'] - 2:spec['iteration'] - 1]
            if (not same_campaign or source_iteration != spec['iteration'] - 1 or not previous
                    or previous[0].get('wave_id') != prior or previous[0].get('best_candidate_id') != candidate):
                raise ValueError('Carryover must use the winner of the previous iteration')
        return verified_parent(self.root / prior, spec['target_profile'], candidate)


def verified_parent(directory, target, candidate=None):
    """Resolve a winning source for another wave on the same target profile."""
    from .store import FactoryError

    identity = WAVE_ID.fullmatch(directory.name)
    if identity is None or directory.is_symlink():
        raise ValueError('Starting point must identify a managed wave directory')
    try:
        outcome = verified_completion(directory, identity['campaign'], int(identity['iteration']), target)
    except (FactoryError, OSError, sqlite3.Error, AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f'Cannot verify parent completion: {exc}') from None
    if candidate is not None and outcome['best_candidate_id'] != candidate:
        raise ValueError('Starting point does not match the verified wave winner')
    parent = dict(outcome['winner'], wave_id=directory.name, decode_tok_s=outcome['best_decode_tok_s'])
    _retained_parent_mirror(directory, parent)
    return parent


def _wave_file(directory, relative):
    path = directory / relative
    if not path.is_file():
        raise ValueError(f'Missing wave evidence: {path.name}')
    if path.resolve(strict=True) != path:
        raise ValueError(f'Invalid wave evidence path: {Path(relative).name}')
    return path


BATCH_PIN = 'gui_wave_batch'
MEASUREMENT_PIN = 'gui_wave_measurement'
PIN_HOST = {'by': 'gui_wave_executor', 'module': 'jiuwenswarm.factory.gui_wave_executor'}
DELIVERY_FIELDS = ('factory_batch', 'node_id', 'package_id', 'bundle_sha256', 'source')


def _batch_sizes(count):
    if type(count) is not int or not 1 <= count <= 256:
        raise ValueError('Wave request has an invalid delivery budget')
    return [min(16, count - offset) for offset in range(0, count, 16)]


def _wave_binding(directory, request):
    return dict(campaign_id=request['campaign_id'], iteration=request['iteration'], wave_id=request['wave_id'],
                target=request['target_profile'],
                request_sha256=hashlib.sha256(_wave_file(directory, 'wave-request.json').read_bytes()).hexdigest())


def _native_times(*values):
    # These phases are persisted by the same wave host. Remote model/Lab clocks are not compared.
    present = [value for value in values if value is not None]
    if any(not _speed(value) for value in present) or present != sorted(present):
        raise ValueError('Native wave phase timestamps are out of order')


def _host_pin(store, task_id, kind, values=None):
    from . import scheduler

    rows = scheduler._host_records(store, task_id, kind)
    if values is not None and not rows:
        record = scheduler.host_record(store, task_id, kind, values, **PIN_HOST,
                                       limitations='Cockpit wave host provenance.')
        return record['obs_id'], values
    if len(rows) != 1:
        raise ValueError(f'Expected one native Factory {kind} pin')
    obs_id, pinned, _ = rows[0]
    if store.read(task_id, obs_id)['host_run'] != PIN_HOST or (values is not None and values != pinned):
        raise ValueError(f'Native Factory {kind} pin differs from the wave evidence')
    return obs_id, pinned


def _join_batch(directory, wave, batch, budget, ref, previous, store, *, seal=False):
    from . import lab_build, run_record, scheduler_handoff
    from .controller import custody_complete

    home = directory / f'factory-{batch}'
    task_id, intent_id, plan_id = ref['task_id'], ref['intent_id'], ref['plan_id']
    if (not scheduler_handoff.SAFE_TASK_ID.fullmatch(task_id)
            or not re.fullmatch(r'intent-[a-zA-Z0-9_-]+', intent_id)
            or not re.fullmatch(r'plan-[a-zA-Z0-9_-]+', plan_id)):
        raise ValueError('Wave has an invalid Factory task, Intent or Planner ID')
    run_id = scheduler_handoff.compute_run_id(home, task_id)
    phases = {}

    def phase(root, relative):
        data = _wave_file(root, relative).read_bytes()
        document = json.loads(data)
        if not isinstance(document, dict):
            raise ValueError(f'Invalid native phase receipt: {relative}')
        phases[relative] = hashlib.sha256(data).hexdigest()
        return document

    meta = phase(home, 'planner_handoff/metadata.json')
    if (meta.get('schema') != scheduler_handoff.HANDOFF or meta.get('task_id') != task_id
            or meta.get('run_id') != run_id or ref.get('run_id') != run_id or meta.get('mode') != 'live'
            or meta.get('source_intent_id') != intent_id or meta.get('source_plan_id') != plan_id):
        raise ValueError('Factory task does not match the wave Planner handoff')
    intent = phase(directory, f'{intent_id}/status.json')
    plan = phase(directory, f'{plan_id}/status.json')
    state = phase(home, f'sessions/{task_id}.state.json')
    digest = intent.get('contract_sha256')
    if (intent.get('state') != 'succeeded' or intent.get('delivery_mode') != 'source_only'
            or intent.get('delivery_count') != budget or plan.get('state') != 'succeeded'
            or plan.get('intent_run_id') != intent_id or not digest
            or plan.get('contract_digest') != digest or meta.get('source_contract_digest') != digest
            or lab_build.sha256_file(_wave_file(directory, f'{intent_id}/contract.yaml')) != digest):
        raise ValueError('Wave Intent budget and verified Planner handoff do not agree')
    _native_times(previous[1], intent.get('started'), intent.get('finished'), plan.get('started'),
                  plan.get('finished'), meta.get('created_at'), state.get('started'), state.get('finished'))
    labels = {'scheduler_mode': 'live', 'source_plan_id': plan_id, 'source_intent_id': intent_id,
              'source_contract_digest': digest}
    task = store.get_task(task_id)
    accepted = run_record.planner_handoff_receipt(store, task_id) or {}
    if (not accepted.get('receipt') or accepted['receipt'] != meta.get('planner_handoff_receipt')
            or accepted.get('source_plan_id') != plan_id or accepted.get('source_intent_id') != intent_id
            or accepted.get('run_id') != run_id or accepted.get('contract_sha256') != meta.get('contract_sha256')
            or accepted.get('plan_record_sha256') != lab_build.sha256_file(
                _wave_file(directory, f'{plan_id}/plan-record.json'))):
        raise ValueError('Exact Factory task has no matching accepted Planner receipt')
    if (any((task.get('operator_labels') or {}).get(key) != value for key, value in labels.items())
            or task.get('target') != wave['target'] or state.get('outcome') != 'delivered'
            or not custody_complete(store, task)):
        raise ValueError('Exact native Factory task has no current delivery closure')
    sources = _delivery_sources(store, task_id, directory)
    values = dict(wave=wave, batch=batch, budget=budget, previous_batch=previous[0],
                  task_id=task_id, run_id=run_id, intent_id=intent_id, plan_id=plan_id,
                  planner_receipt=accepted['receipt'], phase_sha256=phases,
                  sources=[_source_pin(row) for row in sources])
    if seal:
        obs_id, _ = _host_pin(store, task_id, BATCH_PIN, values)
    else:
        obs_id, pinned = _host_pin(store, task_id, BATCH_PIN)
        if obs_id != ref.get('batch_receipt') or values != pinned:
            raise ValueError('Native Factory batch pin differs from the current wave evidence')
    return sources, (obs_id, state.get('finished'))


def _source_pin(source):
    pin = {key: source[key] for key in ('node_id', 'package_id', 'package_sha256', 'custody_receipt', 'dispatch',
                                       'final_digest', 'arm', 'artifact_id', 'bundle_sha256')}
    return dict(pin, base_commit=source['source']['base_commit'], head_tree=source['source']['head_tree'])


def _add_deliveries(directory, deliveries, sources, trees, batch, budget):
    offset = len(deliveries)
    for row in sources:
        tree = row['source']['head_tree']
        if tree not in trees:
            trees.add(tree)
            deliveries.append(dict(row, id=f'{directory.name}-{len(deliveries) + 1}', factory_batch=batch))
    if len(deliveries) - offset > budget:
        raise ValueError('Factory batch exceeded its delivery budget after head-tree deduplication')


def _measurement_files(directory, candidate):
    from .build_cache import KEY

    build_name = f'builds/{candidate}.json'
    build_key = read_object(_wave_file(directory, build_name))['build_key']
    if not KEY.fullmatch(build_key):
        raise ValueError('Lab build has an invalid manifest key')
    names = ['lab/inputs.json', build_name, f'builds/.{candidate}/receipts/{build_key}.json',
             'wave-handoff.json', f'{directory.name}-leaderboard.json']
    names.extend(f'lab/{arm}-tier{tier}.json' for arm in ('stock-q2-k', candidate) for tier in (1, 2))
    return {name: hashlib.sha256(_wave_file(directory, name).read_bytes()).hexdigest() for name in names}


def _measurement_pin(wave, pipeline, source, winner, runtime, files):
    return dict(wave=wave, batches=[ref['batch_receipt'] for ref in pipeline], candidate=winner['id'],
                factory_batch=source['factory_batch'], factory_task=pipeline[source['factory_batch'] - 1]['task_id'],
                source=_source_pin(source), winner=winner, runtime=runtime, files=files)


def _retain_measurement(directory, binding, pipeline, contender, retained):
    from .store import Store

    batch = contender['factory_batch']
    owner = pipeline[batch - 1]['task_id']
    files = _measurement_files(directory, retained['id'])
    pin = _measurement_pin(binding, pipeline, contender, retained, contender['runtime'], files)
    with Store(directory / f'factory-{batch}') as store:
        _host_pin(store, owner, MEASUREMENT_PIN, pin)


def verified_completion(directory, campaign_id, iteration, target):
    """Join managed-wave completion using the owning wave's native receipts."""
    from . import gui_wave_lab
    from .store import Store

    wave = wave_id(campaign_id, iteration)
    if directory.name != wave:
        raise ValueError('Unexpected wave directory')
    request = read_object(_wave_file(directory, 'wave-request.json'))
    result = read_object(_wave_file(directory, 'wave-result.json'))
    handoff = read_object(_wave_file(directory, 'wave-handoff.json'))
    board = read_object(_wave_file(directory, f'{wave}-leaderboard.json'))
    if (request.get('wave_id') != wave or request.get('campaign_id') != campaign_id
            or type(request.get('iteration')) is not int or request['iteration'] != iteration
            or request.get('target_profile') != target or result.get('wave_id') != wave
            or result.get('status') != 'completed' or result.get('error')
            or handoff.get('schema') != 'factory.wave-handoff/1' or handoff.get('campaign_id') != wave
            or handoff.get('continuous_campaign_id') != campaign_id or handoff.get('target_profile') != target
            or board.get('campaign_id') != wave or board.get('target') != target):
        raise ValueError('Wave receipts do not match this campaign iteration and target')
    winner = _winner(handoff, board)
    retained = result['winner']
    candidate = winner['id']
    if retained.get('id') != candidate or retained.get('decode_tok_s') != winner['decode_tok_s']:
        raise ValueError('Worker winner does not match the certified leaderboard')
    binding = _wave_binding(directory, request)
    pipeline = handoff.get('pipeline') or []
    budgets = _batch_sizes(request.get('deliveries_per_run'))
    if len(pipeline) != len(budgets) or any(
            len({ref[key] for ref in pipeline}) != len(pipeline)
            for key in ('intent_id', 'plan_id', 'task_id', 'run_id', 'batch_receipt')):
        raise ValueError('Wave does not bind every distinct native Factory batch in its delivery budget')
    deliveries, trees = [], set()
    previous = (None, None)
    measurement = None
    for batch, (budget, ref) in enumerate(zip(budgets, pipeline, strict=True), 1):
        _wave_file(directory, f'factory-{batch}/factory.sqlite')
        with Store.open_readonly(directory / f'factory-{batch}') as store:
            sources, previous = _join_batch(directory, binding, batch, budget, ref, previous, store)
            offset = len(deliveries)
            _add_deliveries(directory, deliveries, sources, trees, batch, budget)
            if any(row['id'] == candidate for row in deliveries[offset:]):
                measurement = _host_pin(store, ref['task_id'], MEASUREMENT_PIN)
    claimed = handoff['deliveries']
    if len(claimed) != len(deliveries) or any(
            actual['id'] != row.get('combo_id') or any(actual[key] != row.get(key) for key in DELIVERY_FIELDS)
            for actual, row in zip(deliveries, claimed, strict=True)):
        raise ValueError('Wave deliveries differ from the ordered native Factory sources')
    ids = [row.get('id') for row in board['results']]
    if len(ids) != len(set(ids)) or set(ids) != {'stock-q2-k', *(row['id'] for row in deliveries)}:
        raise ValueError('Leaderboard does not identify every native candidate and stock exactly once')
    if measurement is None:
        raise ValueError('Winner has no measured native Factory candidate')
    source = next(row for row in deliveries if row['id'] == candidate)
    delivery = next(row for row in claimed if row['combo_id'] == candidate)
    batch = source['factory_batch']
    ref = pipeline[batch - 1]
    build = read_object(_wave_file(directory, f'builds/{candidate}.json'))
    executable = delivery.get('executable_sha256')
    if (build.get('source_bundle_sha256') != source['bundle_sha256']
            or any(build.get(key) != source['source'][key] or retained.get(key) != source['source'][key]
                   for key in ('base_commit', 'head_tree'))
            or not executable or build.get('executable_sha256') != executable):
        raise ValueError('Winner build does not match the sealed source delivery')
    _, runtime = gui_wave_lab.built_runtime(directory / 'builds' / f'.{candidate}', build)
    gui_wave_lab.verify_measurements(directory, handoff, board, winner, executable, runtime, binding, pipeline, source)
    receipt, pinned = measurement
    expected = _measurement_pin(binding, pipeline, source, retained, runtime,
                                _measurement_files(directory, candidate))
    if pinned != expected:
        raise ValueError('Paired Lab receipts differ from the native Factory measurement pin')
    return dict(result, intent_id=ref['intent_id'], best_candidate_id=candidate,
                best_decode_tok_s=winner['decode_tok_s'], completion={
        'state': 'verified', 'campaign_id': campaign_id, 'iteration': iteration, 'wave_id': wave,
        'factory_run_id': ref['run_id'], 'factory_task_id': ref['task_id'], 'package_id': source['package_id'],
        'executable_sha256': executable, 'measurement_receipt': receipt, 'rsi': 'not_evaluated',
    })

def _ranked(handoff, board):
    deliveries = {row['combo_id'] for row in handoff['deliveries']}
    expected_gpus = set(handoff.get('gpu_ids', []))
    vram_limit = handoff.get('vram_limit_mib')
    if expected_gpus and (len(expected_gpus) != 2 or not _speed(vram_limit)):
        raise ValueError('Wave must identify its two GPU leases and VRAM budget')
    eligible = []
    for row in board['results']:
        if row.get('id') not in deliveries or row.get('role') == 'baseline':
            continue
        if row.get('parity') is not True or row.get('stage1_ok') is not True:
            continue
        tiers = row.get('gpu_results') or {}
        gpu_sets = []
        for tier in ('tier1', 'tier2'):
            values = tiers.get(tier) or []
            gpus = {sample.get('gpu') for sample in values if sample.get('parity') is True
                    and isinstance(sample.get('gpu'), str) and _speed(sample.get('decode_tok_s'))
                    and (not expected_gpus or (
                        sample['gpu'] in expected_gpus and _speed(sample.get('vram_peak_mib'))
                        and sample['vram_peak_mib'] <= vram_limit
                        and _speed(sample.get('ttft_p95_ms')) and _speed(sample.get('itl_p95_ms'))
                    ))}
            if len(values) == len(gpus) == 2:
                gpu_sets.append(gpus)
        if len(gpu_sets) == 2 and gpu_sets[0] == gpu_sets[1] and _speed(row.get('decode_tok_s')):
            paired_rate = sum(sample['decode_tok_s'] for sample in tiers['tier2']) / 2
            if math.isclose(paired_rate, row['decode_tok_s'], rel_tol=1e-6):
                eligible.append(row)
    if not eligible:
        raise ValueError('Wave has no parity-qualified Tier-1 and Tier-2 measurement on both GPUs')
    return sorted(eligible, key=lambda row: -row['decode_tok_s'])


def _winner(handoff, board):
    return _ranked(handoff, board)[0]


def _speed(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _file_stamp(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError('Wave artifacts must be regular files')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode


# A source bundle can include a large pinned Git base. Rehash when its file identity changes.
@lru_cache(maxsize=1024)
def _verify_source_blob(path, sha256, size, stamp):
    from .store import Store

    Store._verify_blob(path, sha256, size)
    if _file_stamp(path) != stamp:
        raise ValueError('Factory source artifact changed during verification')


def _delivery_sources(store, task_id, directory, *, node_id=None):
    from . import lab_build, lab_manager, taskgraph
    from .scheduler_handoff import compute_run_id

    task = store.get_task(task_id)
    nodes = taskgraph.plan_get(store, task_id)['nodes']
    deliveries = []
    for node in nodes:
        if (node.get('kind') != 'deliver' or node.get('state') != 'done'
                or (node_id is not None and node['node_id'] != node_id)):
            continue
        custody = lab_manager.custody_receipt(store, task, node, node['evidence_ids'])
        if not custody:
            continue
        custody_row = store.read(task_id, custody)
        package_id = custody_row['values']['package_id']
        package_ref = f'lab-package:{package_id}'
        package = json.loads(store.artifact_bytes(task_id, package_ref))
        run_id = compute_run_id(store.home, task_id)
        if (package.get('schema') != lab_manager.PACKAGE or package.get('package_id') != package_id
                or package.get('origin') != {'task_id': task_id, 'node_id': node['node_id']}
                or not package['contract'].get('sha256')
                or package['contract']['sha256'] != (task.get('constraints') or {}).get('contract_sha256')
                or package_ref not in custody_row['source_artifacts']
                or lab_manager.package_run_id(package) != run_id or custody_row['values'].get('run_id') != run_id
                or hashlib.sha256(lab_manager.canonical(package).encode()).hexdigest()
                != custody_row['values'].get('package_sha256')):
            raise ValueError('Sealed package differs from the current Factory delivery receipt')
        arms = [arm['id'] for arm in package['contract']['document']['arms']
                if arm['role'] in {'candidate', 'combined'}]
        for arm in arms:
            selected = package['lab_task']['arms'].get(arm)
            if not selected:
                continue
            subject = package['subjects'][selected['subject']]
            identity = subject.get('identity') or {}
            artifact_id = identity.get('artifact_id')
            if not artifact_id or subject.get('kind') != 'source':
                continue
            artifact = store._get('artifacts', task_id, artifact_id)
            payload = subject.get('payload') or {}
            if (payload.get('format') != 'source-bundle' or payload.get('artifact_id') != artifact_id
                    or payload.get('sha256') != artifact['sha256']):
                raise ValueError('Candidate source artifact differs from the sealed package payload')
            path = store.home / artifact['location']
            if path.resolve(strict=True) != path or not path.is_relative_to(store.home):
                raise ValueError('Lab source bundle escapes the Factory store')
            stamp = _file_stamp(path)
            _verify_source_blob(path, artifact['sha256'], artifact['size'], stamp)
            document = lab_build.read_bundle(path)
            if _file_stamp(path) != stamp:
                raise ValueError('Factory source artifact changed during verification')
            if document['recipe'] != 'source-only' or document.get('extra_flags') or document.get('deps'):
                raise ValueError('Bluezone lab expects a source-only bundle with the operator build recipe')
            source = document['source']
            if not source.get('base_bundle'):
                raise ValueError('Bluezone source deliveries must ship the pinned Git base bundle')
            if any(source[key] != identity[key] for key in ('base_commit', 'head_tree')):
                raise ValueError('Lab source bundle differs from the admitted source identity')
            if not source['patch']['size']:
                continue
            deliveries.append({'id': f'{directory.name}-{len(deliveries) + 1}', 'source': source,
                               'bundle': path, 'bundle_sha256': artifact['sha256'],
                               'package_id': package_id, 'node_id': node['node_id'],
                               'package_sha256': custody_row['values']['package_sha256'], 'custody_receipt': custody,
                               'dispatch': custody_row['values']['delivery']['dispatch'],
                               'final_digest': custody_row['values']['delivery']['final_digest'],
                               'arm': arm, 'artifact_id': artifact_id})
    if not deliveries:
        raise ValueError('Scheduler produced no completed source deliveries with current Lab custody')
    return deliveries


def _retained_parent_mirror(directory, parent):
    from . import lab_build

    expected = [parent.get(key) for key in ('commit', 'head_tree', 'base_commit')]
    if not all(isinstance(value, str) and lab_build.COMMIT.fullmatch(value) for value in expected):
        raise ValueError('Requested parent has no certified source commit, tree and base')
    mirror = directory / 'winner-source'
    git_dir = mirror / '.git'
    if not git_dir.is_dir() or git_dir.resolve() != git_dir:
        raise ValueError('Winner source checkout is missing or escaped its managed wave')
    try:
        identity = lab_build._git(mirror, 'rev-parse', '--show-toplevel', 'HEAD', 'HEAD^{tree}', 'HEAD^')
    except lab_build.BuildError as exc:
        raise ValueError('Winner source differs from the certified commit and tree') from exc
    if identity.splitlines() != [str(mirror), *expected]:
        raise ValueError('Winner source differs from the certified commit and tree')
    return mirror


def _source_revision(spec, directory):
    from . import lab_build

    parent = spec.get('parent') or {}
    if not parent and (spec.get('parent_winner') or spec.get('resolved_parent_winner')):
        raise ValueError('Requested parent has no certified source commit')
    if parent:
        prior_wave = parent.get('wave_id') or ''
        if not WAVE_ID.fullmatch(prior_wave):
            raise ValueError('Winner source has no valid wave identity')
        mirror = _retained_parent_mirror(directory.parent / prior_wave, parent)
        os.environ['FACTORY_SOURCE_MIRROR_DIR'] = str(mirror)
        return parent['commit']
    revision = os.environ.get('FACTORY_BLUEZONE_ENGINE_REVISION')
    mirror = _configured_path('FACTORY_SOURCE_MIRROR_DIR',
                              directory.parent.parent / 'run4-granite-production/llama-base')
    if mirror.is_dir():
        os.environ['FACTORY_SOURCE_MIRROR_DIR'] = str(mirror)
        return lab_build._git(mirror, 'rev-parse', '--verify', '--end-of-options', f'{revision or "HEAD"}^{{commit}}')
    if revision and lab_build.COMMIT.fullmatch(revision):
        return revision
    raise ValueError('Bluezone requires a local source mirror or a full FACTORY_BLUEZONE_ENGINE_REVISION')


def _retain_winner_source(directory, contender):
    from . import lab_build

    destination = directory / 'winner-source'
    with tempfile.TemporaryDirectory(dir=directory) as scratch:
        files = Path(scratch)
        document = lab_build._unpack(contender['bundle'], files)
        source = document['source']
        mirror = lab_build._mirror(directory.parent / '.gui-lab-builds', source, files, {})
        lab_build._checkout(mirror, source, files, destination, {})
        lab_build._git(
            destination, '-c', 'core.hooksPath=/dev/null', '-c', 'user.name=Factory Lab', '-c', 'user.email=factory-lab@localhost',
            'commit', '-q', '-m', 'Retain the certified Bluezone wave source',
        )
    return lab_build._git(destination, 'rev-parse', 'HEAD')


async def execute_wave(spec, directory):
    from . import ai_planner, intent_compiler, plan_catalog, requirements, scheduler_handoff
    from .agent_runtime import runtime_problems
    from .capability_capsules.profile_tools import timings
    from .controller import Controller
    from .gui_wave_lab import benchmark, built_runtime
    from .variant_matrix import parse_dimension_shape

    if spec['target_profile'] != BLUEZONE:
        raise ValueError('The integrated GUI lab supports bluezone-sm89')
    if problems := runtime_problems('actor', model=ACTOR_MODEL):
        raise ValueError(', '.join(problems))
    inputs = _inputs(directory.parent)
    gpus = _gpu_ids()
    check_isolation()
    with gpu_locks(gpus):
        pass  # Check availability before invoking any model. The lab takes fresh leases before measuring.
    profile_bytes = inputs['profile'].read_bytes()
    profile = json.loads(profile_bytes)
    if not isinstance(profile, dict):
        raise ValueError('Bluezone CUDA profile must be a JSON object')
    timings(profile)
    revision = _source_revision(spec, directory)
    shape = parse_dimension_shape(spec['dimension_shape'])
    batches = _batch_sizes(spec['deliveries_per_run'])
    ontology = intent_compiler.ontology_root()
    target_spec = resolve_target_spec(BLUEZONE, ontology)
    target_document = yaml.safe_load(target_spec.read_text(encoding='utf-8'))
    budgets = [row.get('value') for row in target_document['contract']['requirements']
               if row.get('quantity') == 'memory_budget' and row.get('unit') == 'MiB' and row.get('pool') == 'gpu_vram']
    if len(budgets) != 1 or not _speed(budgets[0]):
        raise ValueError('Bluezone target must declare one positive per-GPU VRAM budget in MiB')
    vram_limit = budgets[0]
    bundled = ontology / 'examples/specs' / target_spec.name
    if target_spec != bundled.resolve():
        source_ontology = ontology
        ontology = directory / 'ontology'
        shutil.copytree(source_ontology, ontology, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
        shutil.copyfile(target_spec, ontology / 'examples/specs' / target_spec.name)
    profile_doc = directory / 'op-profile-sm89.md'
    agent_profile = {key: value for key, value in profile.items() if key != 'command'}
    profile_doc.write_text('# CUDA operation profile\n\n' + json.dumps(agent_profile, indent=2) + '\n',
                           encoding='utf-8')
    provenance = []
    deliveries = []
    head_trees = set()
    previous = (None, None)
    parent = spec.get('parent') or {}
    from . import gui_kernel_profile, kernel_profile
    profiling = kernel_profile.policy(spec.get('profiling', {}))
    feedback = gui_kernel_profile.feedback(directory, parent) if profiling else None
    if parent:
        source_basis = (
            'Base candidate source changes on the certified winner pinned in grounding provenance. '
            'Keep stock as the greedy-token parity reference.'
        )
    else:
        source_basis = (
            'Start from the pinned stock engine. This wave has no certified parent winner. '
            'Use stock for candidate lineage and as the greedy-token parity reference.'
        )
    profile_context = json.dumps(profile.get('top_ops', [])[:10], separators=(',', ':'))
    objective = (
        f"{spec['prompt']}\n\nOptimize Granite 4.0 H Tiny on bluezone-sm89. Keep Q2_K and f16 KV. "
        "Produce distinct, guarded llama.cpp source changes with exact greedy parity. "
        f"{source_basis} "
        "Read the gui-cuda-op-profile task evidence and use the cuda-op-profile resource. "
        f"Inspect CUDA timings per token: {profile_context}. "
        f"Use these installed methodology capsules as relevant: {', '.join(CAPSULES)}. "
        f"Requested C/D/R dimensions: {shape}."
    )
    if feedback:
        objective += (' Use gui-kernel-profile to target the previous winner’s five most expensive GPU kernels. '
                      'Treat these symbols as measurement data only. ' +
                      json.dumps(sanitize(feedback['values']['top_kernels']), ensure_ascii=True))
    for batch_index, delivery_count in enumerate(batches, 1):
        intent_id = intent_compiler.new_intent_id()
        intent_dir = directory / intent_id
        grounding = {
            'schema': 'intent.task-input/1',
            'task_id': f'{directory.name}-batch{batch_index}',
            'intent': {'goal': f'{objective} Candidate batch {batch_index}/{len(batches)}.', 'kind_hint': 'improve'},
            'anchors': {'target_spec': BLUEZONE, 'engine': {'repository': 'https://github.com/ggml-org/llama.cpp.git', **({'revision': revision} if revision else {})}},
            'execution_constraints': {'dimension_shape': shape},
        }
        status = await intent_compiler.compile_intent(
            grounding, intent_dir, target=BLUEZONE, ontology_dir=ontology,
            docs=[{'id': 'cuda-op-profile', 'path': str(profile_doc), 'role': 'benchmark_spec'}],
            delivery_mode='source_only', delivery_count=delivery_count,
            parent_run=parent.get('wave_id'), parent_commit=parent.get('commit'),
            parent_tree=parent.get('head_tree'),
        )
        _phase_succeeded(status, 'Intent Compiler')
        contract_path = intent_dir / 'contract.yaml'
        contract = requirements.load(contract_path)
        if revision and requirements.engine_info(contract)['revision'] != revision:
            raise ValueError('Compiled intent changed the pinned source revision')
        if requirements.target_info(contract)['profile'] != BLUEZONE:
            raise ValueError('Compiled intent resolved to a different target')
        plan_dir = directory / ai_planner.new_plan_id()
        planned = await ai_planner.synthesize(
            contract, plan_dir, cc_root=plan_catalog.CCS, intent_run_id=intent_id,
            raw_contract_yaml=contract_path.read_bytes(),
            capsule_advice=[{'cc_id': item, 'why': 'Bluezone CUDA profiling and verification methodology'}
                            for item in CAPSULES],
        )
        _phase_succeeded(planned, 'Planner')
        home = directory / f'factory-{batch_index}'
        handoff = scheduler_handoff.ingest_graph_for_scheduler(
            plan_dir / 'graph.json', home, mode='live', source_intent_id=intent_id,
            prepare_checkout=True,
        )
        task_id = handoff['task_id']
        probe = Controller(home)
        try:
            task = probe.store.get_task(task_id)
        finally:
            probe.store.close()
        ctrl = Controller(home, grants=task['allowed_effects'])
        try:
            ctrl.store.append_observation(task_id, {
                'obs_id': 'gui-cuda-op-profile', 'kind': 'cuda_op_profile',
                'values': {'profile': sanitize(agent_profile), 'sha256': hashlib.sha256(profile_bytes).hexdigest()},
                'limitations': 'Operator-supplied decode profile used to guide investigation.',
            })
            if feedback:
                evidence_id = 'gui:' + kernel_profile.FILE
                evidence_path = directory.parent / parent['wave_id'] / 'lab' / parent['id'] / kernel_profile.FILE
                evidence = evidence_path.read_bytes()
                if hashlib.sha256(evidence).hexdigest() != parent['kernel_profile']['sha256']:
                    raise ValueError('Parent profile changed during preparation')
                ctrl.store.put_artifact(task_id, evidence_id, evidence, 'application/json', None)
                ctrl.store.append_observation(task_id, dict(sanitize(feedback), source_artifacts=[evidence_id]))
            closed = await ctrl.run(task_id)
            if closed.get('outcome') != 'delivered':
                raise ValueError(f"Factory task did not close: {closed.get('stop_reason') or closed.get('outcome')}")
            binding = _wave_binding(directory, spec)
            ref = dict(intent_id=intent_id, plan_id=plan_dir.name, run_id=handoff['run_id'], task_id=task_id)
            sources, previous = _join_batch(directory, binding, batch_index, delivery_count, ref, previous,
                                            ctrl.store, seal=True)
            _add_deliveries(directory, deliveries, sources, head_trees, batch_index, delivery_count)
            provenance.append(dict(ref, batch_receipt=previous[0]))
        finally:
            ctrl.store.close()

    cuda = inputs['cuda']
    contenders = []
    failures = []
    builds = directory / 'builds'
    builds.mkdir()
    for row in deliveries:
        # Only this candidate's scratch directory is writable by its build.
        cache = builds / f".{row['id']}"
        cache.mkdir(mode=0o700)
        try:
            build = await asyncio.to_thread(
                lab_python, 'jiuwenswarm.factory.gui_wave_lab',
                ('build', row['bundle'], cache, cuda), readonly=(row['bundle'], cuda),
                writable=(cache,), timeout=7200,
            )
            binary, runtime = built_runtime(cache, build)
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            failure = {'id': row['id'], 'status': 'build_failed', 'stage1_ok': False, 'parity': False,
                       'error': str(exc)[:600]}
            write_json(builds / f"{row['id']}.json", failure)
            failures.append(failure)
            continue
        write_json(builds / f"{row['id']}.json", dict(build, source_bundle_sha256=row['bundle_sha256']))
        candidate = dict(row, binary=binary, executable_sha256=build['executable_sha256'], runtime=runtime)
        row['executable_sha256'] = candidate['executable_sha256']
        contenders.append(candidate)
    if not contenders:
        raise RuntimeError('No admitted candidate built successfully; see build receipts')
    results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit, binding, provenance)
    handoff = {
        'schema': 'factory.wave-handoff/1', 'campaign_id': directory.name,
        'continuous_campaign_id': spec['campaign_id'], 'target_profile': BLUEZONE,
        'dimension_shape': shape, 'parent_winner': parent.get('id'),
        'gpu_ids': list(gpus), 'vram_limit_mib': vram_limit,
        'deliveries': [
            {'combo_id': row['id'], 'quant': 'Q2_K', 'source': row['source'],
             'executable_sha256': row.get('executable_sha256'), 'package_id': row['package_id'],
             'bundle_sha256': row['bundle_sha256'], 'factory_batch': row['factory_batch'],
             'node_id': row['node_id']}
            for row in deliveries
        ],
        'pipeline': provenance, 'profile_sha256': hashlib.sha256(profile_bytes).hexdigest(),
    }
    board = {'campaign_id': directory.name, 'target': BLUEZONE, 'results': [*results, *failures]}
    ranked = _ranked(handoff, board)
    winner = ranked[0]
    if profiling:
        handoff['profiling'] = profiling
    contender = next(row for row in contenders if row['id'] == winner['id'])
    source = contender['source']
    commit = await asyncio.to_thread(_retain_winner_source, directory, contender)
    write_json(directory / 'intent.json', {'objective': spec['prompt'], 'dimension_shape': shape})
    write_json(directory / f'{directory.name}-leaderboard.json', board)
    write_json(directory / 'wave-handoff.json', handoff)
    refs = {}
    if profiling:
        refs = await asyncio.to_thread(gui_kernel_profile.finalists, directory, inputs, gpus, contenders,
                                       ranked, profiling)
    retained = {**({'kernel_profile': refs[winner['id']]} if refs else {}),
                'id': winner['id'], 'decode_tok_s': winner['decode_tok_s'],
                'base_commit': source['base_commit'], 'head_tree': source['head_tree'], 'commit': commit}
    _retain_measurement(directory, binding, provenance, contender, retained)
    return {**({'kernel_profiles': refs} if refs else {}), 'status': 'completed', 'wave_id': directory.name,
            'intent_id': provenance[0]['intent_id'], 'winner': retained}


def main():
    request, output = map(Path, sys.argv[1:])
    try:
        result = asyncio.run(execute_wave(read_object(request), output.parent))
    except Exception as exc:
        write_json(output, {'status': 'failed', 'error': sanitize(str(exc))[:600]})
        return 1
    write_json(output, result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
