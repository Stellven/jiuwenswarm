"""Managed execution of Cockpit waves through the Factory and Bluezone lab."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from xml.etree import ElementTree

import yaml

from . import fresh_bluezone, gui_wave_attempts as attempts, reviewer_preflight, tla_check
from . import lab_quality
from .contract import atomic_json
from .gui_wave_archives import stage_evidence
from .gui_wave_isolation import GPU_UUID, check_isolation, gpu_locks, lab_python
from .redact import sanitize
from . import bluezone_screen

BLUEZONE = 'bluezone-sm89'
DEFAULT_ROOT = Path.home() / 'studio-runs' / 'run5-hillclimb'
WAVE_PATTERN = r'gui-wave-crun-[a-f0-9]{12}-iter[1-9][0-9]?'
WAVE_ID = re.compile(WAVE_PATTERN)
MANAGED_WINNER = re.compile(rf'({WAVE_PATTERN})-[1-9][0-9]*')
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


def _inputs(root, *, release=False, spec=None):
    from . import model_catalog
    from .release_gate.deployment import release_model

    if release:
        model_path = release_model()
        resolved_model_meta = None
    elif isinstance(spec, dict) and any(spec.get(k) for k in ('model_id', 'pack_id', 'model_path', 'weight_quant')):
        model_path, resolved_model_meta = model_catalog.resolve_model_pack_path(
            model_id=spec.get('model_id'),
            pack_id=spec.get('pack_id'),
            model_path=spec.get('model_path'),
            weight_quant=spec.get('weight_quant'),
            target_profile=spec.get('target_profile') or BLUEZONE,
            registry_path=model_catalog.default_registry_path([Path(root)]),
        )
    else:
        model_path = _configured_path(
            'FACTORY_BLUEZONE_MODEL',
            Path.home() / 'models/granite-4.0-h-tiny/granite-4.0-h-tiny-Q2_K.gguf',
        )
        resolved_model_meta = None

    paths = {
        'profile': _configured_path('FACTORY_BLUEZONE_OP_PROFILE', root / 'op_profile_sm89.json'),
        'stock': _configured_path('FACTORY_BLUEZONE_STOCK_BINARY',
                                  root.parent / 'run4-granite-production/build-cuda-sm89/bin/llama-server'),
        'model': model_path,
        'cuda': _configured_path('FACTORY_BLUEZONE_CUDA_ROOT', Path.home() / 'cuda-13.2'),
    }
    if resolved_model_meta is not None:
        paths['model_meta'] = resolved_model_meta
    missing = [name for name in ('profile', 'model', 'stock') if not paths[name].is_file()]
    if not (paths['cuda'] / 'bin/nvcc').is_file():
        missing.append('CUDA toolkit')
    if missing:
        raise ValueError('Bluezone lab inputs unavailable: ' + ', '.join(missing))
    return paths


def resolve_target_spec(target, ontology, *, model_id=None, quant=None):
    if not re.fullmatch(r'[a-z0-9][a-z0-9-]*', target):
        raise ValueError('Invalid Factory target profile')
    configured = os.environ.get('FACTORY_TARGET_SPEC_ROOT')
    roots = [Path(configured).expanduser()] if configured else []
    roots.append(ontology / 'examples/specs')
    preferred_names = []
    low_mid = str(model_id or '').lower()
    upper_quant = str(quant or '').upper()
    if target == BLUEZONE:
        if low_mid == 'model/lfm2.5-24b-a2b':
            preferred_names.append(('lfm2.5-24b-a2b-on-bluezone-sm89.target.yaml', 'spec/lfm2.5-24b-a2b-on-bluezone-sm89/target'))
        elif not low_mid or low_mid == 'model/granite-4.0-h-tiny':
            preferred_names.append(('granite-4.0-h-tiny-on-bluezone-sm89.target.yaml', 'spec/granite-4.0-h-tiny-on-bluezone-sm89/target'))
    preferred_names.append((f'{target}.target.yaml', target))
    for filename, expected_id in preferred_names:
        for root in roots:
            candidate = root / filename
            if candidate.is_file():
                spec = yaml.safe_load(candidate.read_text(encoding='utf-8'))
                if (not isinstance(spec, dict) or spec.get('kind') != 'engine_spec'
                        or spec.get('spec_level') != 'target' or spec.get('id') != expected_id):
                    raise ValueError(f'Invalid target declaration in {candidate.name}')
                return candidate.resolve()
    raise ValueError(f'No ontology target declaration for {target}')


def _phase_succeeded(result, phase):
    if result.get('state') != 'succeeded':
        raise RuntimeError(f"{phase} {result.get('state', 'failed')}: {result.get('error') or 'see retained status'}")


def _planner_batch_failure(status, directory):
    """Recognize batch-local failures from the Planner's retained round verdict."""
    number = status.get('round')
    if status.get('state') != 'failed' or type(number) is not int or number < 1:
        return None
    receipt = directory / 'rounds' / str(number) / 'result.json'
    if not receipt.is_file():
        return None
    final = read_object(receipt)
    # Model invocation failures have only an error. Checking exceptions also
    # write a layer, so they cannot be treated as ordinary failed proposals.
    if final.keys() == {'error'}:
        return 'model_call_failed'
    if (number != status.get('rounds') or 'error' in final or final.get('layer') not in {'parse', 'ir', 'static', 'tla'}
            or not final.get('problems') or final['problems'] != status.get('last_problems')):
        return None
    proof = final.get('verification') or {}
    if final['layer'] == 'tla' and proof.get('passed') is False and any(
        run.get('passed') is False and run.get('error') == 'timeout' for run in proof.get('runs', [])
    ):
        return 'tlc_timeout'
    return 'rounds_exhausted'


def wave_id(campaign_id, iteration):
    value = f'gui-wave-{campaign_id}-iter{iteration}'
    if not WAVE_ID.fullmatch(value):
        raise ValueError('Invalid GUI wave identity')
    return value


def campaign_report(directory, campaign_id, digest):
    """Return only the Lab report pinned by this wave and campaign."""
    path = directory / 'lab-report.json'
    if path.is_symlink() or not path.is_file():
        raise ValueError('Campaign Lab report is missing')
    raw = path.read_bytes()
    report = json.loads(raw)
    if (not isinstance(report, dict) or hashlib.sha256(raw).hexdigest() != digest
            or report.get('campaign_id') != campaign_id or report.get('wave_id') != directory.name):
        raise ValueError('Lab report does not match the submitted campaign')
    return path


def _worker_environment():
    env = dict(os.environ, FACTORY_ACTOR_MODEL=ACTOR_MODEL, PYTHONDONTWRITEBYTECODE='1')
    env.pop('COCKPIT_OPERATOR_TOKEN', None)
    env.pop('COCKPIT_OPERATOR_TOKEN_FILE', None)
    env.setdefault('FACTORY_PLANNER_MODEL', ACTOR_MODEL)
    env.setdefault('FACTORY_SCHEDULER_MODEL', ACTOR_MODEL)
    return env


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

    def reviewer_blocker(self):
        configured = os.environ.get('FACTORY_CONTINUOUS_RUN_EXECUTOR', '').strip().lower()
        if configured in {'off', 'mock', '0'}:
            return None
        if os.environ.get('FACTORY_CONTINUOUS_RUN_MOCK', '').lower() in {'1', 'true', 'yes'}:
            return None
        try:
            reviewer_preflight.preflight()
        except reviewer_preflight.ReviewerPreflightError as exc:
            return exc.detail
        return None

    def command_for(self, target):
        configured = os.environ.get('FACTORY_CONTINUOUS_RUN_EXECUTOR', '').strip()
        if os.environ.get('FACTORY_CONTINUOUS_RUN_MOCK', '').lower() in {'1', 'true', 'yes'}:
            return None
        if configured.lower() in {'off', 'mock', '0'}:
            return None
        if configured and configured.lower() not in {'auto', 'builtin', '1', 'true'}:
            command = shlex.split(configured)
            if command and shutil.which(command[0]):
                reviewer_preflight.preflight()
                return command
            raise ValueError('Configured Cockpit wave executor is unavailable')
        if target != BLUEZONE:
            raise ValueError('The integrated Cockpit wave executor supports bluezone-sm89')
        tla_check.preflight(_worker_environment())
        reviewer_preflight.preflight()
        return [sys.executable, '-m', 'jiuwenswarm.factory.gui_wave_executor']

    def run(self, campaign, iteration, spec, command):
        if os.name == 'nt':
            raise RuntimeError('Local Cockpit wave execution requires a POSIX lab host')
        import fcntl

        wave = wave_id(campaign['campaign_id'], iteration)
        directory = self.root / wave
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / '.gui-wave.lock').open('a') as lock, ExitStack() as stack:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another Cockpit worker owns the wave lab') from None
            request = directory / 'wave-request.json'
            fresh = fresh_bluezone.MODE in spec
            outcome = directory / ('worker-result.json' if fresh else 'wave-result.json')
            parent = self._parent(campaign, spec)
            identity = dict(wave_id=wave, campaign_id=campaign['campaign_id'], iteration=iteration)
            if 'attempt_id' in spec:
                identity['attempt_id'] = spec['attempt_id']
            packet = dict(spec, **identity, parent=parent)
            if directory.exists():
                if any(path.is_symlink() for path in (directory, request, outcome)):
                    raise ValueError('Parked wave files must belong to this wave')
                previous = read_object(outcome)
                if (previous.get('status') != 'awaiting_lifecycle' or previous.get('wave_id') != wave
                        or read_object(request) != packet):
                    raise ValueError('Only the same parked managed wave can be resumed')
            else:
                directory.mkdir(mode=0o700)
                write_json(request, packet)
            # A separate reader can observe this attempt without taking the lab's dispatch lock.
            owner = stack.enter_context(request.open('rb'))
            fcntl.flock(owner, fcntl.LOCK_EX)
            original = owner.read()
            stack.enter_context(self._publish_fresh_result(directory, fresh, identity))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
            if fresh_bluezone.MODE not in spec:
                env['FACTORY_ACTOR_MODEL'] = ACTOR_MODEL
            env.pop('COCKPIT_OPERATOR_TOKEN', None)
            env.pop('COCKPIT_OPERATOR_TOKEN_FILE', None)
            env.pop('COCKPIT_RELEASE_TOKEN', None)
            release = spec.get('release_gate')
            # A worker in its own session may outlive Cockpit. Keep both the lab and
            # the specific attempt leased until the last owner exits.
            launch = {'pass_fds': (lock.fileno(), owner.fileno())}
            if release:
                from .release_gate.deployment import ROOT
                env['PYTHONPATH'] = str(ROOT)
                launch['cwd'] = ROOT
            env.setdefault('FACTORY_PLANNER_MODEL', ACTOR_MODEL)
            env.setdefault('FACTORY_SCHEDULER_MODEL', ACTOR_MODEL)
            timeout = int(os.environ.get('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '28800'))
            with tempfile.TemporaryFile() as log:
                with self._process_lock:
                    if self._closed:
                        raise RuntimeError('Cockpit is shutting down')
                    child = subprocess.Popen(
                        [*command, str(request), str(outcome)], env=env, start_new_session=True,
                        stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT, **launch,
                    )
                    self._process = child
                timed_out = False
                try:
                    code = child.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    self._terminate(child)
                    code = child.wait()
                finally:
                    self._terminate(child)
                    with self._process_lock:
                        self._process = None
                    log.seek(0, os.SEEK_END)
                    log.seek(max(0, log.tell() - 65536))
                    (directory / 'worker.log').write_text(
                        sanitize(log.read().decode(errors='replace')), encoding='utf-8',
                    )
            if (request.is_symlink() or not os.path.samestat(os.fstat(owner.fileno()), request.stat())
                    or request.read_bytes() != original):
                raise attempts.WaveAttemptError(attempts.diagnostic('superseded', 'worker'), 'superseded')
            if any(path.is_symlink() for path in (outcome, directory / 'wave-handoff.json',
                                                  directory / f'{wave}-leaderboard.json')):
                raise attempts.WaveAttemptError(attempts.diagnostic('invalid_result', 'worker'), 'incomplete')
            result = read_object(outcome) if outcome.is_file() else {}
            # Legacy custom workers may omit scope in a newly created exclusive directory.
            if any(key in result and (type(result[key]) is not type(value) or result[key] != value)
                   for key, value in identity.items()):
                raise attempts.WaveAttemptError(attempts.diagnostic('invalid_result', 'worker'), 'incomplete')
            if timed_out and result.get('status') != 'failed':
                stage = stage_evidence(directory)['stage']
                raise attempts.WaveAttemptError(attempts.diagnostic('worker_timeout', stage), 'abandoned')
            if code or not result or result.get('status') == 'failed' or result.get('error'):
                failure = attempts.worker_failure(result, directory, code)
                if release and result.get('release_error'):
                    from .release_gate.contract import GateError
                    raise GateError('failed', result['release_error']) from failure
                raise failure
            if result.get('wave_id') == wave and result.get('status') == 'awaiting_lifecycle':
                return result
            if (result.get('wave_id') != wave or result.get('status') != 'completed'
                    or result.get('terminal', True) is not True):
                raise ValueError('Wave worker did not return matching completion evidence')
            handoff = read_object(directory / 'wave-handoff.json')
            board = read_object(directory / f'{wave}-leaderboard.json')
            if (handoff.get('schema') != 'factory.wave-handoff/1'
                    or handoff.get('campaign_id') != wave or board.get('campaign_id') != wave
                    or handoff.get('target_profile') != spec['target_profile']):
                raise ValueError('Wave artifacts do not match the active wave')
            if release:
                from .release_gate.evidence import wave_evidence
                return dict(result, release_evidence=wave_evidence(directory, release, campaign['campaign_id']))
            if fresh:
                from .fresh_bluezone_evidence import certify

                if handoff.get('continuous_campaign_id') != campaign['campaign_id']:
                    raise ValueError('Fresh Bluezone evidence belongs to a different campaign')
                winner = certify(directory, handoff, board, spec[fresh_bluezone.MODE], result)
                report_path = directory / 'lab-report.json'
                write_json(report_path, {
                    'schema': 'factory.bluezone-lab-report/1',
                    'campaign_id': campaign['campaign_id'],
                    'wave_id': wave,
                    'target_profile': spec['target_profile'],
                    'model': spec[fresh_bluezone.MODE]['model'],
                    'leaderboard_sha256': hashlib.sha256((directory / f'{wave}-leaderboard.json').read_bytes()).hexdigest(),
                    'results': board['results'],
                })
                result['report_sha256'] = hashlib.sha256(report_path.read_bytes()).hexdigest()
                write_json(directory / 'wave-result.json', result)
            else:
                winner = _winner(handoff, board)
                retained = result.get('winner') or {}
                if retained.get('id') != winner['id'] or retained.get('decode_tok_s') != winner['decode_tok_s']:
                    raise ValueError('Worker winner does not match the certified leaderboard')
            if digest := result.get('report_sha256'):
                campaign_report(directory, campaign['campaign_id'], digest)
            return dict(result, best_candidate_id=winner['id'], best_decode_tok_s=winner['decode_tok_s'])

    @staticmethod
    @contextmanager
    def _publish_fresh_result(directory, fresh, identity):
        try:
            yield
        except Exception as exc:
            if fresh:
                from .fresh_bluezone_evidence import recover_custody

                details = attempts.exception_details(exc)
                if details['status'] != 'superseded':
                    # Keep the Fresh Bluezone failure contract. Only a worker verdict proves a terminal attempt.
                    result = dict(identity, **details)
                    result.update(status='failed', error=result.pop('reason'))
                    write_json(directory / 'wave-result.json', result)
                    recover_custody(directory)
            raise

    def _parent(self, campaign, spec):
        candidate = spec.get('resolved_parent_winner')
        if not candidate:
            return None
        if candidate == 'latest':
            raise ValueError('No certified parent is available for latest')
        prior = next((run['wave_id'] for run in reversed(campaign['iterations'][:spec['iteration'] - 1])
                      if run.get('best_candidate_id') == candidate and WAVE_ID.fullmatch(run.get('wave_id') or '')), None)
        if prior is None and (matched := MANAGED_WINNER.fullmatch(candidate)):
            prior = matched[1]
        if prior is not None:
            directory = self.root / prior
            result = read_object(directory / 'wave-result.json')
            winner = result.get('winner')
            if (result.get('status') == 'completed' and result.get('wave_id') == prior
                    and isinstance(winner, dict) and winner.get('id') == candidate):
                handoff = directory / 'wave-handoff.json'
                if handoff.is_file() and candidate in _quality_deliveries(read_object(handoff)):
                    raise ValueError('Requested parent requires separate Lab quality certification')
                return dict(winner, wave_id=prior)
            raise ValueError('Requested parent is missing matching winner evidence')
        return {'id': candidate}


def _quality_deliveries(handoff):
    return {row['combo_id'] for row in handoff['deliveries']
            if lab_quality.requires_quality(row.get('cdr_traits', ()), row.get('gate_policy'))}


def _ranked(handoff, board, *, allow_empty=False):
    deliveries = {row['combo_id']: row for row in handoff['deliveries']}
    quality = _quality_deliveries(handoff)
    expected_gpus = set(handoff.get('gpu_ids', []))
    vram_limit = handoff.get('vram_limit_mib')
    if expected_gpus and (len(expected_gpus) != 2 or not _speed(vram_limit)):
        raise ValueError('Wave must identify its two GPU leases and VRAM budget')
    eligible = []
    for row in board['results']:
        if row.get('id') not in deliveries or row.get('id') in quality or row.get('role') == 'baseline':
            continue
        if row.get('status') in bluezone_screen.UNRANKED:
            continue
        if handoff.get('fast_screen') and not bluezone_screen.verified_finalist(row, expected_gpus):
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
            if handoff.get('resident'):
                from .bluezone_resident import verified_residency
                if not verified_residency(deliveries[row['id']], row, screened=handoff.get('fast_screen')):
                    continue
            paired_rate = sum(sample['decode_tok_s'] for sample in tiers['tier2']) / 2
            if math.isclose(paired_rate, row['decode_tok_s'], rel_tol=1e-6):
                eligible.append(row)
    if not eligible and not allow_empty:
        if quality:
            raise ValueError('Wave has no eligible carryover winner. Flagged deliveries need separate Lab quality certification')
        raise ValueError('Wave has no parity-qualified Tier-1 and Tier-2 measurement on both GPUs')
    return sorted(eligible, key=lambda row: -row['decode_tok_s'])


def _winner(handoff, board):
    return _ranked(handoff, board)[0]


def _speed(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _ensure_wave_cdr_report(directory, spec, shape, deliveries, board):
    from . import cdr_pipeline

    try:
        report = read_object(directory / 'cdr-filter-report.json')
    except (FileNotFoundError, ValueError):
        report = {}
    rows = report.get('matrix')
    funnel = report.get('funnel')
    matching_report = (
        report.get('schema') == cdr_pipeline.CDR_REPORT_SCHEMA
        and report.get('wave_id') == directory.name
        and isinstance(funnel, dict)
        and all(type(funnel.get(key)) is int for key in cdr_pipeline.FUNNEL_COUNTS)
        and isinstance(rows, list)
        and len(rows) == len(deliveries)
        and all(isinstance(row, dict) and isinstance(row.get('combo_id'), str)
                and isinstance(row.get('choices'), dict) for row in rows)
        and {row['combo_id'] for row in rows} == {row['id'] for row in deliveries}
    )
    if not matching_report or any(not _speed(row.get('predicted_tok_s')) for row in rows):
        fallback = cdr_pipeline.run_cdr_filter_pipeline(
            deliveries, wave_id=directory.name, target_profile=spec['target_profile'],
            deliveries_budget=spec['deliveries_per_run'], dimension_shape=shape,
            pack=spec.get('prediction_pack') or {'quant_family': spec.get('weight_quant')},
        )
        if matching_report:
            predictions = {row['combo_id']: row['predicted_tok_s'] for row in fallback['matrix']}
            for row in rows:
                if not _speed(row.get('predicted_tok_s')):
                    row['predicted_tok_s'] = predictions[row['combo_id']]
        else:
            report = fallback
    report = cdr_pipeline.attach_lab_effectiveness(report, board['results'])
    cdr_pipeline.write_cdr_artifacts(directory, report)
    return report


def _source_quality_required(package):
    from .lab_manager import PAIRED_VERIFICATION_EXTENSION
    from .lab_packaging import WAVE_COMPARISON_EXTENSION
    from .lab_screening import gate_policy

    comparison = (package['lab_task'].get('extensions') or {}).get(WAVE_COMPARISON_EXTENSION) or {}
    if lab_quality.requires_quality(comparison.get('cdr_traits', ()), comparison.get('gate_policy')):
        return True
    contract = package['contract']['document']
    fixture = (contract.get('extensions') or {}).get(PAIRED_VERIFICATION_EXTENSION)
    return fixture is not None and lab_quality.requires_quality(fixture.get('cdr_traits', ()), gate_policy(fixture))


def _scorecard_owner(store, task, nodes, delivery):
    """Attribute only deliveries with a single frozen owner of accepted source diffs."""
    from .final_binding import frozen_binding
    from .node_check import CheckError, accepted_groups, effective_spec

    task_id = task['task_id']
    pending = list(delivery.get('depends_on', []))
    seen, owners = set(), set()
    by_id = {node['node_id']: node for node in nodes}
    try:
        while pending:
            node_id = pending.pop()
            if node_id in seen:
                continue
            seen.add(node_id)
            node = by_id[node_id]
            pending.extend(node['depends_on'])
            diffs = {name for name, _ in accepted_groups(store, task_id, node, kind='diff')}
            if not diffs:
                continue
            spec = effective_spec(task, node) or {}
            binding = frozen_binding(store, task_id, node_id)
            if not binding:
                return None
            cc_by_diff = {name: set() for name in diffs}
            for cc in spec.get('ccs', []):
                for name in diffs.intersection(cc['outputs']):
                    cc_by_diff[name].add(cc['cc'])
            if any(len(ccs) != 1 for ccs in cc_by_diff.values()):
                return None
            for cc in set.union(*cc_by_diff.values()):
                pin = binding['releases'].get(cc)
                if not pin:
                    return None
                owners.add((cc, pin['release'], node_id))
    except (CheckError, ValueError):
        return None
    identities = {(cc, release) for cc, release, _ in owners}
    if len(identities) == 1:
        cc, release, node_id = min(owners)
        return dict(cc_id=cc, release=release, node_id=node_id, task_id=task_id, home=store.home)
    return None


def _campaign_home(directory, spec):
    wave_id(spec['campaign_id'], spec['iteration'])
    return directory.parent / spec['campaign_id'] / 'factory'


def _ensure_campaign_task(store, spec):
    from .store import NotFound

    try:
        store.get_task(spec['campaign_id'])
    except NotFound:
        store.create_task(dict(task_id=spec['campaign_id'], objective='Managed campaign evidence'))


def _campaign_record(store, spec, kind, key, values):
    from .cc_scorecard import PROVENANCE
    from .store import NotFound

    task = spec['campaign_id']
    if not store._db.in_transaction:
        _ensure_campaign_task(store, spec)
    transaction = nullcontext() if store._db.in_transaction else store._transaction()
    with transaction:
        try:
            row = store.read(task, key)
        except NotFound:
            return store._insert('observations', dict(task_id=task, obs_id=key, kind=kind, values=values,
                                 host_run=PROVENANCE, source_artifacts=[], error={}, confidence=None,
                                 limitations='Managed campaign provenance.', created=time.time()))
        if (row['kind'], row['host_run'], row['values']) != (kind, PROVENANCE, values):
            raise ValueError(f'Campaign record changed: {key}')
        return row


def _lane_offer_history(directory, spec):
    from .cc_scorecard import PROVENANCE
    from .store import Store, encoded

    offers = {}
    with Store(_campaign_home(directory, spec)) as store:
        for (raw,) in store._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? AND host_run=?',
                                        (spec['campaign_id'], 'cc_lane_offer', encoded(PROVENANCE))):
            packet = json.loads(raw)
            if packet['target_profile'] == spec['target_profile']:
                for release in packet['releases']:
                    offers[release] = offers.get(release, 0) + 1
    return offers


def _campaign_batch_size(store, spec, directory, current, legacy, *, planning_width=1):
    from .cc_scorecard import PROVENANCE
    from .store import NotFound

    key = f'cc-wave-batches:{directory.name}'
    task_id = spec['campaign_id']
    try:
        record = store.read(task_id, key)
    except NotFound:
        try:
            first_plan = store.read(task_id, f'cc-wave-plan:{directory.name}:1')
        except NotFound:
            width = current
        else:
            if first_plan['kind'] != 'cc_wave_plan' or first_plan['host_run'] != PROVENANCE:
                raise ValueError('Invalid retained wave plan provenance')
            width = legacy
            planning_width = 1
        # Attempt numbers after a TLC split depend on how many siblings were
        # already planned. Keep that ordering when resuming an older wave.
        record = _campaign_record(store, spec, 'cc_wave_batches', key,
                                  dict(width=width, planning_width=planning_width))
    width = record['values']['width']
    if (record['kind'] != 'cc_wave_batches' or record['host_run'] != PROVENANCE
            or type(width) is not int or width < 1):
        raise ValueError('Invalid retained batch width')
    return width


def _record_lane_offers(directory, spec, plan_dir):
    from .store import Store

    selection = read_object(plan_dir / 'selection.json')
    releases = selection.get('lifecycle_offers', {})
    if releases:
        with Store(_campaign_home(directory, spec)) as store:
            _campaign_record(store, spec, 'cc_lane_offer', f'cc-lane-offer:{plan_dir.name}',
                             dict(target_profile=spec['target_profile'], releases=sorted(releases.values())))


def _wave_receipt_history(directory, spec):
    from .cc_scorecard import certified_receipts
    from .store import Store

    home = _campaign_home(directory, spec)
    if not home.is_dir():
        return []
    with Store(home) as store:
        return certified_receipts(store, spec['target_profile'], campaign_id=spec['campaign_id'],
                                  before=spec['iteration'])


def _retained_wave_plan(store, spec, directory, key, request_sha):
    from . import ai_planner, intent_compiler
    from .cc_scorecard import PROVENANCE
    from .store import NotFound

    try:
        row = store.read(spec['campaign_id'], key)
    except NotFound:
        return None
    values = row['values']
    if (row['kind'] != 'cc_wave_plan' or row['host_run'] != PROVENANCE
            or values['request_sha256'] != request_sha
            or not ai_planner.PLAN_ID.fullmatch(values['plan_id'])
            or not intent_compiler.INTENT_ID.fullmatch(values['intent_id'])):
        raise ValueError('Retained Planner run differs from the managed wave request')
    plan_dir = directory / values['plan_id']
    intent_dir = directory / values['intent_id']
    if any(path.resolve() != path for path in (plan_dir, intent_dir)):
        raise ValueError('Retained Planner run must stay within the managed wave')
    raw = (intent_dir / 'contract.yaml').read_bytes()
    if (hashlib.sha256(raw).hexdigest() != values['task_input_sha256']
            or raw != (plan_dir / 'task_input.yaml').read_bytes()):
        raise ValueError('Retained Planner TaskInput differs from the managed wave contract')
    status = ai_planner.PlanningRun.load(plan_dir).status
    if status.get('intent_run_id') != values['intent_id']:
        raise ValueError('Retained Planner intent differs from the managed wave')
    return intent_dir, plan_dir, status


def _update_cc_scorecard(directory, spec, deliveries, results, *,
                         certified=False, diagnostic=False, handoff=None, board=None):
    from . import cc_scorecard
    from .store import NotFound, Store, encoded

    receipts, owners = [], {}
    by_id = {row['id']: row for row in results}
    control = next((row for row in results if row.get('role') == 'baseline' and row.get('parity') is True), {})
    control_pair = control.get('gpu_results', {}).get('tier2', [])
    qualified = set()
    if certified:
        _winner(handoff, board)
        for row in results:
            try:
                _winner(handoff, {'results': [row]})
            except ValueError:
                continue
            qualified.add(row['id'])
        if (spec.get('parent') or len(control_pair) != 2
                or set(handoff.get('gpu_ids', ())) != {r.get('gpu') for r in control_pair}
                or not all(row.get('parity') is True and _speed(row.get('decode_tok_s')) for row in control_pair)
                or not _speed(control.get('decode_tok_s'))
                or not math.isclose(math.fsum(row['decode_tok_s'] for row in control_pair) / 2,
                                    control['decode_tok_s'], rel_tol=1e-6)):
            control_pair = []
        elif any(not all(_speed(row.get(key)) for key in ('ttft_p95_ms', 'itl_p95_ms', 'vram_peak_mib'))
                 or row['vram_peak_mib'] > handoff['vram_limit_mib'] for row in control_pair):
            control_pair = []
    for delivery in deliveries:
        owner = delivery.get('cc_scorecard_owner')
        result = by_id.get(delivery['id'])
        if not owner or result is None:
            continue
        build = bool(delivery.get('executable_sha256'))
        tier1 = result.get('gpu_results', {}).get('tier1', [])
        tier2 = result.get('gpu_results', {}).get('tier2', [])
        samples = [*tier1, *tier2]
        spent = [*result.get('gpu_results', {}).get('screen', []), *samples]
        if build and (not spent or any('gpu_seconds' not in row for row in spent)):
            continue
        # Even an exception with an empty message leaves metered work but no parity verdict.
        usage_only = (result.get('status') in bluezone_screen.UNRANKED
                      or any('error' in row for row in samples))
        parity = None
        pairs = []
        if not usage_only and build and samples:
            parity = all(row.get('parity') is True for row in samples)
            if parity and delivery['id'] in qualified and result.get('quant') == control.get('quant'):
                pairs = cc_scorecard.device_pairs(control_pair, tier2)
                if cc_scorecard.paired_effect(pairs) is None:
                    pairs = []
        if diagnostic and build and parity is not False and not usage_only:
            continue
        finding_id = 'cc-wave-finding:' + delivery['id']
        receipt = dict(dispatch_id=delivery['id'], wave_id=directory.name, wave_number=spec['iteration'],
                       target_profile=spec['target_profile'], cc_id=owner['cc_id'], release=owner['release'],
                       build_passed=build, parity_passed=parity,
                       control_tok_s=math.fsum(p['control'] for p in pairs) / 2 if pairs else None,
                       candidate_tok_s=math.fsum(p['candidate'] for p in pairs) / 2 if pairs else None,
                       gpu_minutes=math.fsum(sample['gpu_seconds'] for sample in spent) / 60,
                       finding_id=finding_id)
        if pairs:
            receipt['device_pairs'] = pairs
        with Store(owner['home']) as store:
            task_id = owner['task_id']
            values = dict(receipt, node_id=owner['node_id'])
            try:
                finding = store.read(task_id, finding_id)
            except NotFound:
                store.append_observation(task_id, dict(
                    obs_id=finding_id, kind='cc_wave_finding', values=values, host_run=cc_scorecard.PROVENANCE,
                    limitations='Single pinned CC owner of a managed wave delivery.'))
            else:
                if finding['host_run'] != cc_scorecard.PROVENANCE or finding['values'] != values:
                    raise ValueError('Conflicting CC wave finding')
            cc_scorecard.record_wave_receipts(store, task_id, [receipt])
        receipts.append(receipt)
        owners[finding_id] = owner
    target = spec['target_profile']
    with Store(_campaign_home(directory, spec)) as store:
        _ensure_campaign_task(store, spec)
        with store._transaction():
            if certified or diagnostic:
                evidence = cc_scorecard.verified_receipts(store, spec['target_profile'], directory.name)
                if evidence != sorted(receipts, key=lambda row: row['dispatch_id']):
                    raise ValueError('Wave evidence does not reconcile with the campaign ledger')

                def digest(value):
                    return hashlib.sha256(encoded(value).encode()).hexdigest()

                _campaign_record(store, spec, 'cc_campaign_wave_commit', f'cc-wave-commit:{directory.name}',
                                 dict(wave_id=directory.name, wave_number=spec['iteration'],
                                      target_profile=spec['target_profile'], dispatch_sha256=digest(evidence),
                                      performance_certified=certified, handoff_sha256=digest(handoff),
                                      leaderboard_sha256=digest(board)))
            history = cc_scorecard.certified_receipts(store, target, campaign_id=spec['campaign_id'],
                                                     before=spec['iteration'] + 1)
            committed = [row for row in history if row['wave_id'] == directory.name]
            if certified or diagnostic:
                if committed != evidence:
                    raise ValueError('Committed wave evidence does not reconcile with its dispatch ledger')
                prior = [row for row in history if row['wave_id'] != directory.name]
                previous = cc_scorecard.compute_scorecard(prior, target_profile=target)
                existing = {row['parent_release'] for row in previous['rsi_nominations']}
                current = cc_scorecard.compute_scorecard(history, target_profile=target)
                for nomination in current['rsi_nominations']:
                    owner = owners.get(nomination['finding_id'])
                    if owner and nomination['parent_release'] not in existing:
                        cc_scorecard.publish_repair_nomination(store, owner['task_id'], nomination)
    write_json(directory / 'cc-wave-receipts.json',
               dict(wave_id=directory.name, target_profile=target, dispatches=committed))
    return cc_scorecard.write_scorecard(directory, history, target_profile=target)


def _record_managed_profile(store, directory, contender, ref, model):
    from . import gui_kernel_profile, kernel_profile, profile_gaps, profile_measurements

    task_id = contender['task_id']
    config = profile_gaps.controls(store.get_task(task_id))
    if not config or ref.get('outcome') == 'failed':
        return None
    source = contender['source']
    digest = profile_gaps.source_in_tree(store, task_id, config, source.get('repository'), source['head_tree'])
    if not digest:
        return None
    verified = gui_kernel_profile.verified_evidence(directory, contender['id'], ref)
    if verified is None:
        return None
    data, profile, job = verified
    context = profile['context']
    if (context['target_profile'] != config['target_profile']
            or context['executable_sha256'] != contender['executable_sha256']
            or context['model_sha256'] != kernel_profile.file_digest(model)):
        return None
    quant = profile_measurements.model_quant(model)
    declared_quant = job['quant']
    if ((declared_quant and quant != declared_quant.lower())
            or (quant is None and config.get('quant_scope') != 'any')):
        return None
    arm = contender['arm']
    measured = profile_measurements.project_native(profile, quant=quant, arm=arm)
    if measured is None:
        return None
    aid = f"{contender['id']}:{kernel_profile.FILE}"
    report_id = f"{contender['id']}:managed-profile"
    values = dict(valid=True, package_id=contender['package_id'], executable_sha256=context['executable_sha256'],
                  profile_measurements={aid: dict(source_sha256=digest, source_tree=source['head_tree'],
                                                 arm=arm, quant=quant, context=context,
                                                 workload_request_id=context['workload_sha256'])})
    from .store import NotFound

    with store.stage_artifact(task_id, aid, data, 'application/json', None,
                              expected=(ref['sha256'], len(data))) as register:
        with store._transaction():
            register()
            try:
                receipt = store._get('observations', task_id, report_id)
            except NotFound:
                return store._insert('observations', dict(
                    task_id=task_id, obs_id=report_id, kind=profile_gaps.MANAGED_KIND,
                    host_run=profile_gaps.MANAGED_ORIGIN, source_artifacts=[aid], values=values,
                    error={}, confidence=None, limitations='Certified finalist diagnostic; excluded from scores.',
                    created=time.time()))
            if (receipt['kind'] != profile_gaps.MANAGED_KIND or receipt['host_run'] != profile_gaps.MANAGED_ORIGIN
                    or receipt['source_artifacts'] != [aid] or receipt['values'] != values):
                raise ValueError('Managed profile receipt changed')
            return receipt


def _record_managed_profile_at_home(home, directory, contender, ref, model):
    from .store import Store

    with Store(home) as store:
        return _record_managed_profile(store, directory, contender, ref, model)


async def _qualify_managed_profile(store, spec, source_task, report_id):
    """Give the normal Scheduler queue one bounded turn before the next wave plans."""
    from . import profile_gaps, scheduler, scheduler_actions, scheduler_agent, taskgraph
    from .store import NotFound

    task_id = f"{wave_id(spec['campaign_id'], spec['iteration'])}-profile"
    node_id = 'qualify_gap'
    try:
        task = store.get_task(task_id)
    except NotFound:
        source = store.get_task(source_task)
        controls = {key: source['constraints'][key] for key in ('target_profile', 'profile_gaps', 'cc_factory')}
        task = store.create_task(dict(task_id=task_id, objective='Consider native fixture qualification for a measured gap',
            constraints=controls, target=spec['target_profile'],
            allowed_effects=sorted(set(source['allowed_effects']) & {'process.exec', 'workspace.read'}),
            budget={'max_turns': 1, 'wall_clock_s': 300}))
    if not taskgraph.plan_get(store, task_id)['rev']:
        node = dict(node_id=node_id, kind='inspect', inputs=[task_id],
                    title='Inspect the verified profile and submit a justified enrolled capsule request')
        with store._transaction():
            taskgraph._apply_patch(store, task_id, {'add': [node]}, 0, 0, seed=True,
                                   planner='measured-profile-qualification')
    profile_gaps.route_report(store, source_task, report_id, task_id)
    config = profile_gaps.controls(task)
    if ('process.exec' in task['allowed_effects'] and not scheduler_actions.open_cc_requests(store, task_id)
            and not scheduler.turn_outcomes(store, task_id, node_id)
            and next(profile_gaps.available_nominations(store, task_id, config), None)):
        turn_seconds, _ = scheduler_agent.turn_seconds(90)
        turn = scheduler.issue_turn(store, task_id, node_id, 1, deadline_s=turn_seconds)
        code = await scheduler_agent.async_subprocess(store.home, task_id, node_id, turn=turn['token'], timeout=90)
        scheduler.close_turn(store, task_id, turn['turn_id'], code)
    while scheduler_actions.open_cc_requests(store, task_id):
        scheduler_actions.poll_cc_requests(store, task_id)
        wait = scheduler_actions.pending_cc_wait(store, task_id)
        if not wait:
            break
        await asyncio.sleep(max(0.05, min(0.5, wait[1] - time.time())))


def _delivery_sources(store, task_id, nodes=None, *, scorecard=False, fast_screen=False):
    from . import lab_build, lab_manager, taskgraph

    task = store.get_task(task_id)
    all_nodes = taskgraph.plan_get(store, task_id)['nodes'] if nodes is None or scorecard else nodes
    if nodes is None:
        nodes = all_nodes
    deliveries = []
    for node in nodes:
        if node.get('kind') != 'deliver' or node.get('state') != 'done':
            continue
        custody = lab_manager.custody_receipt(store, task, node, node['evidence_ids'])
        if not custody:
            raise ValueError('Completed Scheduler delivery is missing current Lab custody evidence')
        custody_row = store.read(task_id, custody)
        package_id = custody_row['values']['package_id']
        package = json.loads(store.artifact_bytes(task_id, f'lab-package:{package_id}'))
        selected = package['lab_task']['arms']
        candidate_arms = [arm['id'] for arm in package['contract']['document']['arms']
                          if arm['role'] in {'candidate', 'combined'} and arm['id'] in selected]
        if not candidate_arms:
            raise ValueError('Lab custody package has no candidate source delivery')
        for arm in candidate_arms:
            subject = package['subjects'][selected[arm]['subject']]
            identity = subject.get('identity') or {}
            artifact_id = identity.get('artifact_id')
            if not artifact_id or subject.get('kind') != 'source':
                raise ValueError('Lab custody does not identify a candidate source bundle')
            artifact = store.read_artifact(task_id, artifact_id)
            path = (store.home / artifact['location']).resolve(strict=True)
            if not path.is_relative_to(store.home.resolve()) or not path.is_file():
                raise ValueError('Lab source bundle escapes the Factory store')
            if lab_build.sha256_file(path) != artifact['sha256']:
                raise ValueError('Lab source bundle differs from its stored digest')
            document = lab_build.read_bundle(path)
            if document['recipe'] != 'source-only' or document.get('extra_flags') or document.get('deps'):
                raise ValueError('Bluezone lab expects a source-only bundle with the operator build recipe')
            source = document['source']
            if not source.get('base_bundle'):
                raise ValueError('Bluezone source deliveries must ship the pinned Git base bundle')
            if any(source[key] != identity[key] for key in ('base_commit', 'head_tree')):
                raise ValueError('Lab source bundle differs from the admitted source identity')
            if not all(lab_build.COMMIT.fullmatch(source[key]) for key in ('base_commit', 'head_tree')):
                raise ValueError('Lab source bundle must identify exact Git objects')
            row = dict(
                source=source, bundle=path, bundle_sha256=artifact['sha256'],
                package_id=package_id, node_id=node['node_id'], artifact_id=artifact_id,
                custody_id=custody,
                gate_policy='quality_non_inferiority' if _source_quality_required(package) else 'bit_exact',
            )
            if fast_screen:
                row['runtime'] = bluezone_screen.arm_runtime(selected[arm])
            if scorecard:
                row.update(arm=arm, task_id=task_id,
                           cc_scorecard_owner=_scorecard_owner(store, task, all_nodes, node))
            deliveries.append(row)
    return deliveries


def _source_revision(spec, directory):
    from . import lab_build

    parent = spec.get('parent') or {}
    if parent and not parent.get('commit'):
        raise ValueError('Requested parent has no certified source commit')
    if parent.get('commit'):
        prior_wave = parent.get('wave_id') or ''
        if not WAVE_ID.fullmatch(prior_wave):
            raise ValueError('Winner source has no valid wave identity')
        mirror = directory.parent / prior_wave / 'winner-source'
        if mirror.resolve(strict=True) != mirror:
            raise ValueError('Winner source escaped its managed wave')
        revision = lab_build._git(mirror, 'rev-parse', 'HEAD')
        tree = lab_build._git(mirror, 'rev-parse', 'HEAD^{tree}')
        if revision != parent['commit'] or tree != parent['head_tree']:
            raise ValueError('Winner source differs from the certified commit and tree')
        os.environ['FACTORY_SOURCE_MIRROR_DIR'] = str(mirror)
        return revision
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


def _verify_delivery_bundle(row, bundle):
    from . import lab_build

    if lab_build.sha256_file(bundle) != row['bundle_sha256']:
        raise ValueError('Lab source bundle changed after batch admission')


def _stage_build(row, builds, warm_cache, cuda, mode, compiled, *, release=None, resident=False,
                 shared_ccache=None, jobs=None):
    """Only an admitted, identical source can share a staged read-only application."""
    from . import lab_build

    key = row['source']['base_commit'], row['source']['head_tree']
    if mode == 'managed' and key in compiled:
        owner, original = compiled[key]
        build = dict(original)
        if owner != row['id']:
            build['reused_from'] = owner
    else:
        owner = row['id']
        cache = builds / f'.{owner}'
        cache.mkdir(mode=0o700)
        parallel_args = [shared_ccache, jobs] if shared_ccache else []
        snapshot = tempfile.TemporaryDirectory(dir=cache) if mode == 'managed' else nullcontext()
        with snapshot as scratch:
            bundle = row['bundle']
            if scratch is not None:
                bundle = Path(scratch) / 'source.bundle'
                shutil.copyfile(row['bundle'], bundle)
                _verify_delivery_bundle(row, bundle)
            build = lab_python(
                'jiuwenswarm.factory.gui_wave_lab',
                ('build', bundle, warm_cache, cuda, *([mode] if mode else []), *parallel_args),
                readonly=(bundle, cuda),
                writable=(warm_cache, shared_ccache) if shared_ccache else (warm_cache,), timeout=7200,
            )
        built_app = Path(build['app']).resolve(strict=True)
        if not built_app.is_relative_to(warm_cache.resolve()):
            raise ValueError('Isolated build returned an invalid app directory')
        staged_app = cache / 'app'
        shutil.copytree(built_app, staged_app)
        build['app'] = str(staged_app)
        if resident and mode == 'managed':
            from .bluezone_resident import stage_driver
            if not re.fullmatch('[a-f0-9]{20}', build.get('slot', '')):
                raise ValueError('Invalid resident build slot')
            slot = (warm_cache / 'slots' / build['slot']).resolve(strict=True)
            if slot != warm_cache.resolve() / 'slots' / build['slot']:
                raise ValueError('Resident build slot outside isolated cache')
            build['resident'] = stage_driver(slot, staged_app, cache / 'driver')
    binary = (Path(build['app']) / 'llama-server').resolve(strict=True)
    if not binary.is_relative_to(builds / f'.{owner}') or not binary.is_file():
        raise ValueError('Isolated build returned an invalid executable path')
    if lab_build.sha256_file(binary) != build['executable_sha256']:
        raise ValueError('Isolated build executable differs from its receipt')
    if (release or mode) and (build.get('status') != 'succeeded' or build.get('image_built') is not False
                              or (build.get('base_commit'), build.get('head_tree')) != key):
        raise ValueError('Native build does not match the admitted source')
    if mode == 'managed':
        compiled.setdefault(key, (owner, dict(build)))
    return build, binary


_MAX_CDR_CACHE_ENTRIES = 16


def _prune_cdr_build_cache(cache_root, keep_names, *, max_entries=_MAX_CDR_CACHE_ENTRIES):
    """Bound cross-wave .cdr-build-cache entries by evicting oldest inactive directories."""
    if not cache_root.is_dir():
        return
    entries = []
    for child in cache_root.iterdir():
        if child.name in keep_names or child.name == 'ccache' or child.suffix == '.lock':
            continue
        if not child.is_dir():
            continue
        try:
            entries.append((child.stat().st_mtime, child))
        except OSError:
            continue
    overflow = len(entries) + len(keep_names) - max_entries
    if overflow <= 0:
        return
    entries.sort(key=lambda item: item[0])
    for _, stale in entries[:overflow]:
        shutil.rmtree(stale, ignore_errors=True)
        stale.with_suffix('.lock').unlink(missing_ok=True)


def _prebuild_shared_sources(deliveries, builds, warm_cache, cuda, compiled, *, resident=False):
    """Reuse Lab build receipts across waves and stage one app per source in this wave."""
    from functools import partial
    from . import cdr_fast_build, lab_build

    owners = {}
    for row in deliveries:
        key = row['source']['base_commit'], row['source']['head_tree']
        owners.setdefault(key, row)
    if not owners:
        return {}

    cuda_signature = hashlib.sha256(
        f"{cuda.resolve()}\0{lab_build.sha256_file(cuda / 'bin/nvcc')}".encode()
    ).hexdigest()
    cache_root = builds.parent.parent / '.cdr-build-cache' / cuda_signature
    cache_root.mkdir(parents=True, mode=0o700, exist_ok=True)
    ccache = cache_root / 'ccache'
    ccache.mkdir(mode=0o700, exist_ok=True)
    workers = min(2, len(owners), os.cpu_count() or 1)
    jobs = min(14, (os.cpu_count() or 1) // workers)

    def stage(row, cache):
        # Hold the lock across receipt lookup, compilation, and the copy into this wave.
        # The builder can write its own cache entry, while the lock lives outside that mount.
        with lab_build._locked(cache.with_suffix('.lock')):
            cache.mkdir(mode=0o700, exist_ok=True)
            receipt, _ = _stage_build(row, builds, cache, cuda, 'managed', {},
                                      resident=resident, shared_ccache=ccache, jobs=jobs)
        return {'receipt': receipt}

    sources = {}
    keep_names = set()
    for (base, tree), row in owners.items():
        name = f'{tree}-{base}'
        keep_names.add(name)
        cache = cache_root / name
        sources[row['id']] = partial(stage, row, cache)
    results = cdr_fast_build.build_unique_sources_parallel(
        sources, cache_root=cache_root, max_workers=workers,
    )['builds']
    errors = {}
    for key, row in owners.items():
        result = results[row['id']]
        if result['ok']:
            compiled[key] = row['id'], result['receipt']
        else:
            errors[key] = result['error']
    _prune_cdr_build_cache(cache_root, keep_names)
    return errors


def _unique_launches(contenders):
    """Keep the first equivalent launch and retain the other delivery IDs for audit."""
    owners, unique, duplicates = {}, [], []
    for candidate in contenders:
        key = bluezone_screen.delivery_key(candidate)
        if key in owners:
            duplicates.append(dict(id=candidate['id'], status='duplicate_runtime', duplicate_of=owners[key],
                                   stage1_ok=None, parity=None, gpu_results={}))
        else:
            owners[key] = candidate['id']
            unique.append(candidate)
    return unique, duplicates


def scheduler_failure(batch_id, outcome):
    pause = outcome.get('paused') or {}
    classification = pause.get('failure_classification')
    reason = pause.get('reason') or outcome.get('stop_reason') or outcome['outcome']
    detail = f'{classification}: {reason}' if classification else reason
    return sanitize(f'Scheduler did not settle {batch_id}: {detail}')[:600]


def _objective_model_display(spec, inputs, target_document=None) -> str:
    """Derive a target-consistent model identifier for the compiled wave objective."""
    subject_model = ''
    if isinstance(target_document, dict):
        subject = target_document.get('subject')
        if isinstance(subject, dict):
            subject_model = str(subject.get('model') or '').strip()
        if not subject_model:
            given = target_document.get('given')
            if isinstance(given, dict):
                subject_model = str(given.get('model') or '').strip()
    model_meta = inputs.get('model_meta') if isinstance(inputs, dict) else None
    meta_label = str(model_meta.get('label') or '').strip() if isinstance(model_meta, dict) else ''
    meta_id = str(model_meta.get('model_id') or '').strip() if isinstance(model_meta, dict) else ''
    spec_id = str(spec.get('model_id') or '').strip() if isinstance(spec, dict) else ''
    raw = subject_model or meta_label or meta_id or spec_id
    if not raw:
        return 'Granite 4.0 H Tiny'
    return raw.removeprefix('model/')


def _planning_concurrency():
    try:
        value = int(os.environ.get('FACTORY_BRIDGE_CONCURRENCY', '4'))
    except ValueError:
        return 4
    return value if value > 0 else 4


async def _plan_group(plan, attempts, slots):
    """Plan independent contracts concurrently. Publish only in request order."""
    from .intent_compiler import drain_cancelled_workers

    async def bounded(item):
        async with slots:
            try:
                return await plan(*item)
            except Exception as exc:
                exc.add_note(f'Planning batch {item[0]}')
                raise

    if len(attempts) == 1:
        return [await bounded(attempts[0])]
    jobs = [asyncio.create_task(bounded(item), name=f'plan-batch-{item[0]}') for item in attempts]
    try:
        return await asyncio.gather(*jobs)
    except BaseException:
        for job in jobs:
            if not job.done() and not job.cancelling():
                job.cancel()
        await drain_cancelled_workers(jobs)
        raise


async def execute_wave(spec, directory, *, on_stage=lambda stage, run_id=None: None):
    from copy import deepcopy
    from . import ai_planner, cc_scorecard, intent_compiler, lab_build, plan_catalog, plan_ir, profile_measurements, requirements, scheduler_handoff, taskgraph
    from . import bluezone_runtime, fresh_bluezone_evidence as fresh_evidence
    from .agent_runtime import runtime_problems
    from .capability_capsules.profile_tools import timings
    from .controller import Controller
    from .profile_gaps import offer_releases, qualified_releases, route_campaign_profiles, source_in_tree
    from .store import Store, encoded
    from .gui_wave_lab import benchmark
    from .scheduler_direct import WaveInspections
    from .variant_matrix import parse_dimension_shape

    directory = Path(directory).resolve()
    if spec['target_profile'] != BLUEZONE:
        raise ValueError('The integrated GUI lab supports bluezone-sm89')
    if not WAVE_ID.fullmatch(directory.name):
        raise ValueError('Invalid GUI wave directory')
    iteration = int(directory.name.rsplit('-iter', 1)[1])
    if spec.get('iteration', iteration) != iteration or wave_id(spec['campaign_id'], iteration) != directory.name:
        raise ValueError('Wave request differs from the managed directory identity')
    spec = dict(spec, iteration=iteration)
    release = spec.get('release_gate')
    quant = 'Q2_K'
    if release:
        from . import telemetry
        from .release_gate.contract import MODEL, validate_wave_request, wave_scope, workload
        from .release_gate.deployment import ROOT, check_window, deployment
        from .release_gate.evidence import delivery_scope
        sha = release['m2_sha']
        scope = wave_scope(release, spec['campaign_id'])
        validate_wave_request(spec, scope)
        if release != {**deployment(), **workload(), 'm2_sha': sha} or directory.name != scope['wave_id']:
            raise ValueError('Release wave differs from its pinned deployment or workload')
        check_window(sha)
        quant = MODEL['quant']
    fresh_pin = spec.get(fresh_bluezone.MODE)
    measured = fresh_pin is not None
    if measured:
        if release or spec.get('parent') or spec.get('iteration') != 1 or spec.get('wave_id') != directory.name:
            raise ValueError('Fresh Bluezone wave identity is invalid')
        fresh_bluezone.request({key: spec[key] for key in fresh_bluezone.PUBLIC_FIELDS if key in spec})
        fresh = fresh_bluezone.preflight(directory.parent)
        if fresh.identity != fresh_pin:
            raise ValueError('Bluezone inputs changed between Cockpit admission and worker launch')
        quant = fresh.identity['model']['quant']
    if problems := runtime_problems('actor', model=None if measured else ACTOR_MODEL):
        raise ValueError(', '.join(problems))
    # A later wave may run long after Cockpit admitted the campaign.
    tla_check.preflight(os.environ)
    reviewer_preflight.preflight()
    model_meta = None
    if measured:
        inputs = fresh.files
    else:
        inputs = _inputs(directory.parent, release=True) if release else _inputs(directory.parent, spec=spec)
        model_meta = inputs.get('model_meta') if isinstance(inputs, dict) else None
        meta_quant = str(model_meta.get('quant') or '').strip() if isinstance(model_meta, dict) else ''
        spec_quant = str(spec.get('weight_quant') or '').strip()
        if meta_quant and meta_quant.lower() not in {'unspecified', 'auto'}:
            quant = meta_quant
        elif spec_quant and spec_quant.lower() not in {'unspecified', 'auto'}:
            quant = spec_quant
        elif not release and isinstance(inputs, dict) and inputs.get('model'):
            try:
                header_quant = profile_measurements.model_quant(inputs['model'])
            except (OSError, TypeError, ValueError):
                header_quant = None
            if header_quant:
                quant = header_quant.upper()
    gpus = _gpu_ids()
    check_isolation()
    with gpu_locks(gpus):
        pass  # Check availability before invoking any model. The lab takes fresh leases before measuring.
    if measured:
        revision = fresh.identity['seed']['commit']
    else:
        profile_bytes = inputs['profile'].read_bytes()
        profile = json.loads(profile_bytes)
        if not isinstance(profile, dict):
            raise ValueError('Bluezone CUDA profile must be a JSON object')
        timings(profile)
        on_stage('source')
        revision = _source_revision(spec, directory)
        on_stage('setup')
    from .variant_matrix import infer_dimension_shape, parse_dimension_spec
    count = spec['deliveries_per_run']
    dim_spec = parse_dimension_spec(spec.get('dimension_shape'))
    shape = infer_dimension_shape(count, fixed_axes=spec.get('fixed_axes')) if dim_spec.is_auto else dict(dim_spec.axes)
    managed = not (release or measured)
    fast_screen = managed and os.environ.get('FACTORY_BLUEZONE_FAST_SCREEN') == '1'
    resident = managed and os.environ.get('FACTORY_BLUEZONE_RESIDENT') == '1'
    managed_runtime = fast_screen or resident
    if managed_runtime:
        from .release_gate.contract import MODEL
        if lab_build.sha256_file(inputs['model']) == MODEL['sha256']:
            quant = MODEL['quant']
    # Estimate two shared steps and two steps per lane. Proof concurrency is
    # a sizing heuristic. The actual generated graph must still pass TLC.
    batch_size = min((plan_ir.MAX_STEPS - 2) // 2, tla_check.MAX_PARALLEL)
    campaign_home = _campaign_home(directory, spec) if managed else None
    # Release and fresh waves interleave scheduling with numbered custody receipts.
    concurrency = _planning_concurrency() if managed else 1
    slots = asyncio.Semaphore(concurrency)
    planning_width = 1
    if managed:
        legacy_width = min(cc_scorecard.DEFAULT_CAP, (plan_ir.MAX_STEPS - 1) // 2)
        if batch_size > 0:
            with Store(campaign_home) as campaign_store:
                batch_size = _campaign_batch_size(campaign_store, spec, directory,
                                                  min(batch_size, legacy_width), legacy_width,
                                                  planning_width=concurrency)
                receipt = campaign_store.read(spec['campaign_id'], f'cc-wave-batches:{directory.name}')
                planning_width = receipt['values'].get('planning_width')
                # Legacy or malformed widths must still advance the queue on every iteration.
                if type(planning_width) is not int or planning_width < 1:
                    planning_width = 1
    if batch_size < 1:
        raise ValueError('Planner step and Scheduler proof limits must allow at least one Bluezone source lane')
    batches = deque((range(offset + 1, min(offset + batch_size, count) + 1), None)
                    for offset in range(0, count, batch_size))
    if measured:
        batches = deque((cells, None) for cells in fresh_bluezone.batches(shape))
        write_json(directory / 'requested-cells.json', {'cells': fresh_bluezone.cells_for(shape)})
        write_json(directory / 'intent.json', {'objective': spec['prompt'], 'dimension_shape': shape})
    if release or measured:
        from .release_gate.ontology import prepare_ontology, verify_contract, verify_plan

        ontology = directory / 'ontology'
        if measured:
            target_spec = prepare_ontology(intent_compiler.ontology_root(), ontology, provenance='M2 Cockpit #333')
        else:
            target_spec = prepare_ontology(ROOT / 'system-ontology', ontology)
    else:
        ontology = intent_compiler.ontology_root()
        resolved_mid = (model_meta.get('model_id') if isinstance(model_meta, dict) else None) or spec.get('model_id')
        target_spec = resolve_target_spec(BLUEZONE, ontology, model_id=resolved_mid, quant=quant)
    enrollment_path = os.environ.get('FACTORY_CAMPAIGN_PROFILE_GAPS') if managed else None
    enrollment = read_object(Path(enrollment_path)) if enrollment_path else None
    if managed:
        if enrollment is not None:
            with Store(campaign_home) as campaign_store:
                _campaign_record(campaign_store, spec, 'cc_profile_gap_enrollment', 'cc-profile-gap-enrollment', enrollment)
        prior_receipts = _wave_receipt_history(directory, spec)
        lifecycle = cc_scorecard.compute_scorecard(prior_receipts, target_profile=BLUEZONE)
        lifecycle['lane_offers'] = _lane_offer_history(directory, spec)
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
        retained_target = ontology / 'examples/specs' / target_spec.name
        if ontology.is_dir():
            if retained_target.read_bytes() != target_spec.read_bytes():
                raise ValueError('Managed wave target changed while awaiting lifecycle eligibility')
        else:
            shutil.copytree(source_ontology, ontology, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
            shutil.copyfile(target_spec, retained_target)
    profile_doc = directory / 'op-profile-sm89.md'
    if measured:
        agent_profile = await asyncio.to_thread(fresh_bluezone.qualify, directory, fresh, gpus, vram_limit)
        profile_bytes = (json.dumps(agent_profile, indent=2, allow_nan=False) + '\n').encode()
        profile_doc.write_bytes(b'# Paired Bluezone decode profile\n\n' + profile_bytes)
        profile_bytes = profile_doc.read_bytes()
    else:
        agent_profile = {key: value for key, value in profile.items() if key != 'command'}
        profile_doc.write_text('# CUDA operation profile\n\n' + json.dumps(agent_profile, indent=2) + '\n',
                               encoding='utf-8')
    provenance = []
    batch_failures = []
    unsettled = None

    def record_failure(batch, phase, reason):
        batch_failures.append(dict(batch, phase=phase, reason=reason))
        write_json(directory / 'batch-failures.json', {'failures': batch_failures})

    deliveries = []
    planned_count = admitted_count = 0
    observed_tokens = []
    head_trees = set()
    parent = spec.get('parent') or {}
    from . import gui_kernel_profile, kernel_profile
    profiling = kernel_profile.policy(spec.get('profiling', {'profile_tier': 'tier3a'} if enrollment else {}))
    feedback = gui_kernel_profile.feedback(directory, parent) if profiling else None
    if measured:
        seed = fresh.identity['seed']
        parent = {'id': fresh.seed['id'], 'wave_id': directory.name,
                  'commit': seed['commit'], 'head_tree': seed['tree']}
        source_basis = 'Build on the qualified seed. Compare all greedy results with paired stock.'
    elif parent:
        source_basis = (
            'Base candidate source changes on the certified winner pinned in grounding provenance. '
            'Keep stock as the greedy-token parity reference.'
        )
    else:
        source_basis = (
            'Start from the pinned stock engine. This wave has no certified parent winner. '
            'Use stock for candidate lineage and as the greedy-token parity reference.'
        )
    capsule_advice = (('backend.build_cuda_decode_optimizer', *CAPSULES) if measured else CAPSULES)
    timing_context = (
        'Use the measured paired stock and seed decode rates and latency in the task resource.' if measured
        else 'Inspect CUDA timings per token: ' + json.dumps(profile.get('top_ops', [])[:10], separators=(',', ':'))
    )
    model_display = _objective_model_display(spec, inputs, target_document)
    target_profile = spec['target_profile']
    objective = (
        f"{spec['prompt']}\n\nOptimize {model_display} on {target_profile}. Keep {quant} and f16 KV. "
        "Produce distinct, guarded llama.cpp source changes with exact greedy parity. "
        f"{source_basis} "
        "Read the gui-cuda-op-profile task evidence and use the cuda-op-profile resource. "
        f"{timing_context} "
        f"Use these installed methodology capsules as relevant: {', '.join(capsule_advice)}. "
        "Paired stock baseline measurements and repeatability checks are performed by the Bluezone Lab harness "
        "after source custody; do not request an N-baseline replan on inspect_engine. "
        f"Requested C/D/R dimensions: {shape}."
    )
    if measured:
        objective += (
            ' Bind backend.build_cuda_decode_optimizer to each CUDA integration diff, '
            'with its native verify check and the independent whole-node verdict. '
            'Paired stock and seed qualification is already recorded in gui-cuda-op-profile '
            '(and full paired Lab repeatability runs after delivery); do not replan inspect_engine for an upstream baseline step. '
            'Opt-in env-guarded shape/layout predicates (e.g. ncols == 1) that preserve exact greedy parity are explicitly allowed; '
            'do not block CUDA integration on lacking a separate prefill-vs-decode execution-phase flag.'
        )
    if feedback:
        objective += (' Use gui-kernel-profile to target the previous winner’s five most expensive GPU kernels. '
                      'Treat these symbols as measurement data only. ' +
                      json.dumps(sanitize(feedback['values']['top_kernels']), ensure_ascii=True))
    if managed:
        request_sha = hashlib.sha256(encoded(dict(
            request=spec, profile_sha256=hashlib.sha256(profile_bytes).hexdigest(), enrollment=enrollment,
        )).encode()).hexdigest()
    inspections = WaveInspections() if managed else None
    target_id = str(target_document.get('id') or BLUEZONE)
    reserved = set()

    def allocate(make_id):
        # Both APIs create their own directories. Reserve the names before
        # yielding so simultaneous starts cannot share a not-yet-created path.
        while True:
            name = make_id()
            if name not in reserved and not (directory / name).exists():
                reserved.add(name)
                return name

    async def plan_batch(batch_index, cells, retry_of):
        delivery_count = len(cells)
        batch_id = f'{directory.name}-batch{batch_index}'
        retained = None
        if managed:
            key = f'cc-wave-plan:{directory.name}:{batch_index}'
            with Store(campaign_home) as campaign_store:
                retained = _retained_wave_plan(campaign_store, spec, directory, key, request_sha)
        if retained is None:
            intent_id = allocate(intent_compiler.new_intent_id)
            intent_dir = directory / intent_id
            plan_dir = directory / allocate(ai_planner.new_plan_id)
        else:
            intent_dir, plan_dir, planned = retained
            intent_id = intent_dir.name
        goal = f'{objective} Candidate batch {batch_index}.'
        batch = dict(batch_id=batch_id, requested_size=delivery_count, intent_id=intent_id)
        if retry_of:
            batch['retry_of'] = retry_of
        if measured:
            goal += ' Original requested C/D/R cells in this batch: ' + json.dumps(cells)
            batch_path = directory / f'batch-{batch_index}.json'
            batch.update(wave_id=directory.name, requested_cells=cells, retry_of=retry_of)
            write_json(batch_path, batch)
        if retained is None:
            on_stage('intent', intent_id)
            grounding = {
                'schema': 'intent.task-input/1',
                'task_id': batch_id,
                'intent': {'goal': goal, 'kind_hint': 'improve'},
                'anchors': {'target_spec': target_id, 'engine': {
                    'repository': fresh_bluezone.SOURCE_REPOSITORY, **({'revision': revision} if revision else {}),
                }},
                'execution_constraints': {'dimension_shape': dict(shape)},
            }
            if measured:
                grounding = fresh_bluezone.intent_input(batch_id, goal, fresh.identity, shape)
            cancelled = threading.Event()
            workers = []
            try:
                status = await intent_compiler.compile_intent(
                    grounding, intent_dir, target=target_id, ontology_dir=ontology,
                    docs=[{'id': 'cuda-op-profile', 'path': str(profile_doc), 'role': 'benchmark_spec'}],
                    delivery_mode='source_only', delivery_count=delivery_count,
                    parent_run=parent.get('id') if measured else parent.get('wave_id'), parent_commit=parent.get('commit'),
                    cancel_event=cancelled, _on_worker_future=workers.append,
                    parent_tree=parent.get('head_tree'),
                )
            except asyncio.CancelledError:
                cancelled.set()
                await intent_compiler.drain_cancelled_workers(workers)
                raise
            _phase_succeeded(status, 'Intent Compiler')
        contract_path = intent_dir / 'contract.yaml'
        if measured:
            raw_contract = contract_path.read_bytes()
            contract = requirements.parse_text(raw_contract.decode('utf-8'))
        else:
            contract = requirements.load(contract_path)
        if release or measured:
            verify_contract(contract, delivery_count)
        if measured:
            fresh_bluezone.verify_lineage(contract, fresh.identity)
        if revision and requirements.engine_info(contract)['revision'] != revision:
            raise ValueError('Compiled intent changed the pinned source revision')
        if requirements.target_info(contract)['profile'] != BLUEZONE:
            raise ValueError('Compiled intent resolved to a different target')
        on_stage('planner', plan_dir.name)
        batch['plan_id'] = plan_dir.name
        if measured:
            batch['contract_sha256'] = hashlib.sha256(raw_contract).hexdigest()
            write_json(batch_path, batch)
        else:
            raw_contract = contract_path.read_bytes()
        qualified = {}
        if managed:
            with Store(campaign_home) as campaign_store:
                qualified = qualified_releases(campaign_store, BLUEZONE, revision=revision) if revision else {}
                if enrollment and revision:
                    config = {'parent_source_digest': enrollment['profile_gaps']['parent_source_digest'],
                              'targets': enrollment['profile_gaps']['targets']}
                    for cc, pin in qualified_releases(campaign_store, BLUEZONE, config['parent_source_digest']).items():
                        # A retained parent may advance the commit while preserving the measured source file.
                        if source_in_tree(campaign_store, pin['origin_task'], config,
                                          requirements.engine_info(contract)['repository'], revision,
                                          mirror=os.environ.get('FACTORY_SOURCE_MIRROR_DIR')):
                            qualified[cc] = pin
        if retained is None:
            planning_options = dict(cc_lifecycle=deepcopy(lifecycle), qualified_capsules=qualified) if managed else {}
            planned = await ai_planner.synthesize(
                contract, plan_dir, cc_root=plan_catalog.CCS, intent_run_id=intent_id,
                raw_contract_yaml=raw_contract, **planning_options,
                capsule_advice=[{'cc_id': item, 'why': 'Bluezone CUDA profiling and verification methodology'}
                                for item in capsule_advice],
            )
        elif planned['state'] == 'awaiting_lifecycle':
            planned = await ai_planner.resume(
                plan_dir, cc_root=plan_catalog.CCS, cc_lifecycle=deepcopy(lifecycle), qualified_capsules=qualified,
            )
        elif planned['state'] == 'succeeded':
            qualified = read_object(plan_dir / 'plan-record.json').get('qualified_capsules', {})

        return batch, plan_dir, qualified, planned, raw_contract, retained is None

    ready = deque()
    batch_index = 0
    while batches or ready:
        if batches:
            attempts = []
            for _ in range(min(planning_width, len(batches))):
                batch_index += 1
                attempts.append((batch_index, *batches.popleft()))
            results = await _plan_group(plan_batch, attempts, slots)
            # Only this coordinator writes shared campaign state, failures and
            # lane offers. Every plan in a group saw the same lifecycle snapshot.
            retries = []
            parked = None
            for (index, cells, _), result in zip(attempts, results, strict=True):
                batch, plan_dir, qualified, planned, raw_contract, is_new = result
                batch_id, delivery_count = batch['batch_id'], batch['requested_size']
                intent_id = batch['intent_id']
                if measured:
                    batch_path = directory / f'batch-{index}.json'
                state = planned.get('state')
                reason = _planner_batch_failure(planned, plan_dir) if state == 'failed' else None
                if managed and is_new and (state in ('succeeded', 'awaiting_lifecycle') or reason):
                    key = f'cc-wave-plan:{directory.name}:{index}'
                    with Store(campaign_home) as campaign_store:
                        _campaign_record(campaign_store, spec, 'cc_wave_plan', key, dict(
                            request_sha256=request_sha, intent_id=intent_id, plan_id=plan_dir.name,
                            task_input_sha256=hashlib.sha256(raw_contract).hexdigest()))
                if state == 'awaiting_lifecycle':
                    parked = parked or dict(status=state, wave_id=directory.name, plan_id=plan_dir.name,
                                            lifecycle_blockers=planned['lifecycle_blockers'],
                                            note='All eligible experimental releases are archived or awaiting repair')
                    continue
                if state != 'succeeded':
                    if reason is None:
                        raise RuntimeError(f'Planner failed to admit {batch_id}; see retained status')
                    if measured:
                        batch['planner_failure'] = reason
                        write_json(batch_path, batch)
                    record_failure(dict(batch, round=planned['round']), 'planner', reason)
                    if reason == 'tlc_timeout' and delivery_count > 1:
                        retries.extend((half, batch_id) for half in fresh_bluezone.split(cells))
                    continue
                graph_path = plan_dir / 'graph.json'
                if measured:
                    graph_bytes = graph_path.read_bytes()
                    graph = json.loads(graph_bytes)
                    fresh_evidence.verify_planned_intent(graph, read_object(plan_dir / 'plan-record.json'),
                                                         intent_id, batch['contract_sha256'])
                    batch['cells'] = fresh_bluezone.bind_cells(graph, cells)
                    leaves = set(batch['cells'])
                    batch['graph_sha256'] = hashlib.sha256(graph_bytes).hexdigest()
                    write_json(batch_path, batch)
                if release:
                    leaves = verify_plan(read_object(graph_path), delivery_count)
                    batch['cells'] = dict(zip(sorted(leaves), cells, strict=True))
                    planned_count += len(leaves)
                    release_pins = {
                        'contract_sha256': hashlib.sha256(raw_contract).hexdigest(),
                        'graph_sha256': lab_build.sha256_file(graph_path),
                    }
                if managed:
                    _record_lane_offers(directory, spec, plan_dir)
                    ready.append((cells.start, batch, graph_path, qualified))
            if parked:
                return parked
            batches.extendleft(reversed(retries))
            if managed:
                lifecycle['lane_offers'] = _lane_offer_history(directory, spec)
                if not batches:
                    # Split attempts can finish after later ranges in their group.
                    ready = deque(sorted(ready, key=lambda row: row[0]))
                continue
            if planned.get('state') != 'succeeded':
                continue
        else:
            # Every managed plan is retained before dispatch so a parked wave can resume.
            _, batch, graph_path, qualified = ready.popleft()
            intent_id, delivery_count = batch['intent_id'], batch['requested_size']
            batch_id = batch['batch_id']

        on_stage('factory')
        home = campaign_home if managed else directory / f'factory-{batch_index}'
        admission = {}
        if managed:
            admission.update(task_id=f"{batch_id}-{batch['plan_id']}", isolate_task=True,
                             profile_gap_enrollment=enrollment)
        elif measured:
            admission['prepare_login'] = False
        handoff = scheduler_handoff.ingest_graph_for_scheduler(
            graph_path, home, mode='live', source_intent_id=intent_id, prepare_checkout=True, **admission,
        )
        task_id = handoff['task_id']
        if measured:
            if handoff['source_contract_digest'] != batch['contract_sha256']:
                raise ValueError('Bluezone Scheduler admitted a different Intent contract')
            batch.update(task_id=task_id, run_id=handoff['run_id'], admitted=[], source_custody=[])
            write_json(batch_path, batch)
        probe = Controller(home)
        try:
            task = probe.store.get_task(task_id)
        finally:
            probe.store.close()
        if revision and task['source']['pre_integration_commit'] != revision:
            raise ValueError('Scheduler task changed the pinned source revision')
        ctrl = Controller(home, grants=task['allowed_effects'])
        try:
            if managed:
                offer_releases(ctrl.store, task_id, qualified)
                route_campaign_profiles(ctrl.store, task_id)
            if release or measured:
                nodes = taskgraph.plan_get(ctrl.store, task_id)['nodes']
                if {node['node_id'] for node in nodes if node.get('kind') == 'deliver'} != leaves:
                    raise ValueError('Scheduler changed the bounded delivery graph')
            if measured:
                ctrl.store.put_artifact(task_id, 'wave-kernel-profile', profile_bytes, 'text/markdown', None)
            ctrl.store.append_observation(task_id, {
                **({'source_artifacts': ['wave-kernel-profile']} if measured else {}),
                'obs_id': 'gui-cuda-op-profile', 'kind': 'cuda_op_profile',
                'values': {'profile': sanitize(agent_profile), 'sha256': hashlib.sha256(profile_bytes).hexdigest()},
                'limitations': ('Paired decode measurements on the configured stock and seed.' if measured
                                else 'Operator-supplied decode profile used to guide investigation.'),
            })
            if feedback:
                evidence_id = 'gui:' + kernel_profile.FILE
                evidence_path = directory.parent / parent['wave_id'] / 'lab' / parent['id'] / kernel_profile.FILE
                evidence = evidence_path.read_bytes()
                if hashlib.sha256(evidence).hexdigest() != parent['kernel_profile']['sha256']:
                    raise ValueError('Parent profile changed during preparation')
                ctrl.store.put_artifact(task_id, evidence_id, evidence, 'application/json', None)
                ctrl.store.append_observation(task_id, dict(sanitize(feedback), source_artifacts=[evidence_id]))
            if measured:
                last_closed = []

                def checkpoint(task_id):
                    closed = [node for node in taskgraph.plan_get(ctrl.store, task_id)['nodes']
                              if node['kind'] == 'deliver' and node['state'] == 'done']
                    if closed != last_closed:
                        fresh_evidence.retain_custody(ctrl.store, batch, batch_path, nodes=closed)
                        last_closed[:] = closed

                ctrl.store.plan_committed = checkpoint
                try:
                    scheduled = await ctrl.run(task_id)
                finally:
                    ctrl.store.plan_committed = None
                    batch_deliveries = fresh_evidence.retain_custody(ctrl.store, batch, batch_path)
            elif managed:
                scheduled = await inspections.run(ctrl, task_id)
            else:
                scheduled = await ctrl.run(task_id)
            outcome = scheduled['outcome']
            if (outcome not in {'delivered', 'partial'} or scheduled.get('active_jobs')
                    or scheduled.get('pending_attempts')
                    or scheduled.get('paused') or scheduled.get('scheduler_end_record')):
                unsettled = scheduler_failure(batch_id, scheduled)
                if (scheduled.get('active_jobs') or scheduled.get('pending_attempts')
                        or (not measured and not deliveries)):
                    raise RuntimeError(unsettled)
            if measured:
                batch['scheduler_outcome'] = 'unsettled' if unsettled else outcome
                write_json(batch_path, batch)
            else:
                batch_deliveries = _delivery_sources(ctrl.store, task_id, scorecard=managed,
                                                      fast_screen=managed_runtime)
        finally:
            ctrl.store.close()
        if len(batch_deliveries) > delivery_count:
            raise ValueError('Scheduler exceeded the requested batch delivery budget')
        if outcome == 'delivered' and not batch_deliveries:
            raise ValueError('Scheduler reported delivery without current Lab source custody')
        batch['run_id'] = handoff['run_id']
        if release:
            admitted = [row['node_id'] for row in batch_deliveries]
            if len(admitted) != len(set(admitted)) or not set(admitted) <= leaves:
                raise ValueError('Factory delivered duplicate or unplanned release cells')
            batch.update(task_id=task_id, admitted=admitted, **release_pins)
        if unsettled or outcome == 'partial':
            record_failure(batch, 'scheduler', 'unsettled' if unsettled else 'partial')
        for row in batch_deliveries:
            if measured:
                row['measurement_delivery'] = fresh_evidence.measurement_delivery(batch, row)
                deliveries.append(row)
            if revision and row['source']['base_commit'] != revision:
                raise ValueError('Lab source bundle changed the pinned source revision')
            tree = row['source']['head_tree']
            # Managed arms cannot be compared until the staged source defaults are known.
            if not measured and (managed_runtime or tree not in head_trees):
                head_trees.add(tree)
                row.update(id=f"{directory.name}-{len(deliveries) + 1}", batch_id=batch_id)
                if release:
                    row['release_scope'] = delivery_scope(scope, batch, row)
                deliveries.append(row)
        if release:
            admitted_count += len(batch_deliveries)
            events = telemetry.read_events(home, task_id)
            if any(event.get('tokens') for event in events):
                observed_tokens.append(telemetry.summary(events)['metrics']['model_turns']['total_tokens'])
        if release or measured or batch_deliveries:
            provenance.append(batch)
        if unsettled:
            break
    if not deliveries and not measured:
        raise RuntimeError('No usable candidates survived batch admission; see retained batch and stage receipts')
    if len(deliveries) > count:
        raise ValueError('Scheduler exceeded the requested wave delivery budget')

    on_stage('lab')
    cuda = inputs['cuda']
    contenders = []
    failures = []
    builds = directory / 'builds'
    builds.mkdir()
    warm_cache = builds / '.warm-cache'
    warm_cache.mkdir(mode=0o700)
    compiled = {}
    prebuild_errors = {}
    if managed_runtime:
        for row in deliveries:
            _verify_delivery_bundle(row, row['bundle'])
        prebuild_errors = await asyncio.to_thread(
            _prebuild_shared_sources, deliveries, builds, warm_cache, cuda, compiled, resident=resident,
        )
    for row in deliveries:
        if measured:
            tree = row['source']['head_tree']
            if tree in head_trees:
                failure = {'id': row['id'], 'cell': row['cell'], 'quant': quant,
                           'status': 'duplicate_source', 'stage1_ok': False, 'parity': False}
                write_json(builds / f"{row['id']}.json", failure)
                failures.append(failure)
                continue
            head_trees.add(tree)
        _verify_delivery_bundle(row, row['bundle'])
        # A managed screen can share an immutable app, never a measurement receipt.
        try:
            source_key = (row['source']['base_commit'], row['source']['head_tree'])
            if source_key in prebuild_errors:
                raise RuntimeError(prebuild_errors[source_key])
            mode = 'fresh' if measured else 'managed' if managed_runtime else None
            build, binary = await asyncio.to_thread(
                _stage_build, row, builds, warm_cache, cuda, mode, compiled, release=release, resident=resident)
            if managed_runtime:
                build['runtime'] = bluezone_screen.merged_runtime(build.get('runtime', {}), row['runtime'])
                row['runtime'] = build['runtime']
                bluezone_runtime.verify_libraries(binary, build['runtime_libraries'])
            if measured:
                build.setdefault('runtime', fresh.identity['seed_runtime'])
                fresh_bluezone.runtime_launch(build['runtime'])
                build['cell'] = row['cell']
                build['delivery'] = row['measurement_delivery']
                bluezone_runtime.verify_libraries(binary, build['runtime_libraries'])
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            failure = {'id': row['id'], 'status': 'build_failed', 'stage1_ok': False, 'parity': False,
                       'error': str(exc)[:600]}
            if measured:
                failure.update(cell=row['cell'], quant=quant)
            write_json(builds / f"{row['id']}.json",
                       {**failure, 'release_scope': row['release_scope']} if release else failure)
            failures.append(failure)
            continue
        if release:
            build['release_scope'] = row['release_scope']
        build_path = builds / f"{row['id']}.json"
        write_json(build_path, build)
        candidate = dict(row, binary=binary, executable_sha256=build['executable_sha256'])
        if managed_runtime:
            candidate['runtime_libraries'] = build['runtime_libraries']
            if resident:
                candidate['resident'] = row['resident'] = build['resident']
        if measured:
            candidate['runtime'] = row['runtime'] = build['runtime']
            candidate['runtime_libraries'] = build['runtime_libraries']
            candidate['measurement_delivery'] = dict(row['measurement_delivery'],
                                                     build_sha256=lab_build.sha256_file(build_path))
        row['executable_sha256'] = candidate['executable_sha256']
        contenders.append(candidate)
    duplicates = []
    if managed_runtime:
        contenders, duplicates = _unique_launches(contenders)
    if not contenders and not measured:
        if managed:
            _update_cc_scorecard(directory, spec, deliveries, failures,
                                 diagnostic=True, board={'results': failures})
        raise RuntimeError('No admitted candidate built successfully; see build receipts')
    handoff = {
        'schema': 'factory.wave-handoff/1', 'campaign_id': directory.name,
        'continuous_campaign_id': spec['campaign_id'], 'target_profile': BLUEZONE,
        'dimension_shape': shape, 'parent_winner': parent.get('id'),
        'model': inputs['model'].name, 'gpu_ids': list(gpus), 'vram_limit_mib': vram_limit,
        'deliveries': [
            {'combo_id': row['id'], 'quant': quant, 'source': row['source'],
             'batch_id': row['batch_id'], 'bundle_sha256': row['bundle_sha256'],
             'executable_sha256': row.get('executable_sha256'), 'package_id': row['package_id'],
             'node_id': row['node_id'], 'gate_policy': row.get('gate_policy', 'bit_exact'),
             **({'runtime': row['runtime'], 'arm': row['arm']} if managed_runtime else {}),
             **({'resident': row['resident']} if resident and 'resident' in row else {}),
             **({'release_scope': row['release_scope']} if release else {}),
             **({'cell': row['cell']} if measured else {})}
            for row in deliveries
        ],
        'pipeline': provenance, 'profile_sha256': hashlib.sha256(profile_bytes).hexdigest(),
    }
    if batch_failures:
        handoff['batch_failures'] = batch_failures
    if fast_screen:
        handoff['fast_screen'] = True
    if resident:
        handoff['resident'] = True
    board_path = directory / f'{directory.name}-leaderboard.json'

    def leaderboard(results):
        return {'campaign_id': directory.name, 'target': BLUEZONE, 'results': [*results, *duplicates, *failures]}

    if measured:
        handoff.update(requested_cells=fresh_bluezone.cells_for(shape), fresh_inputs=fresh.identity)
        write_json(directory / 'wave-handoff.json', handoff)
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit,
                                          fresh=fresh.identity,
                                          checkpoint=lambda rows: write_json(board_path, leaderboard(rows)))
    elif release:
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit, release=release)
    elif managed_runtime:
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit,
                                          fast_screen=fast_screen, resident=resident)
    else:
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit)
    board = leaderboard(results)
    pack = dict(inputs.get('model_meta') or {}, quant_family=quant)
    pack['size_gb'] = pack.get('size_gb') or inputs['model'].stat().st_size / (1024 ** 3)
    prediction_spec = dict(spec, prediction_pack=pack)
    if release:
        handoff['release_gate'] = release
        handoff['scope'] = board['scope'] = scope
        handoff['counts'] = {'planned': planned_count, 'admitted': admitted_count, 'distinct': len(deliveries)}
        handoff['engine_revision'] = revision
        handoff['accounting'] = {
            'scheduler_observed_tokens': sum(observed_tokens) if observed_tokens else None,
            'cost_usd': None,
        }
        write_json(directory / f'{directory.name}-leaderboard.json', board)
        write_json(directory / 'wave-handoff.json', handoff)
        _ensure_wave_cdr_report(directory, prediction_spec, shape, deliveries, board)
        return {'status': 'completed', 'wave_id': directory.name, 'intent_id': provenance[0]['intent_id']}
    if measured:
        write_json(board_path, board)
        if unsettled:
            raise RuntimeError(unsettled)
        fresh_bluezone.verify_matrix(handoff, board, fresh.identity)
        if any(batch['scheduler_outcome'] != 'delivered' for batch in provenance):
            raise ValueError('A partial Scheduler batch cannot complete a fresh Bluezone wave')
    if managed_runtime or _quality_deliveries(handoff):
        write_json(board_path, board)
        write_json(directory / 'wave-handoff.json', handoff)
    try:
        ranked = _ranked(handoff, board)
    except ValueError:
        if managed:
            _update_cc_scorecard(directory, spec, deliveries, board['results'],
                                 diagnostic=True, handoff=handoff, board=board)
        raise
    winner = ranked[0]
    if profiling:
        handoff['profiling'] = profiling
    contender = next(row for row in contenders if row['id'] == winner['id'])
    source = contender['source']
    commit = await asyncio.to_thread(_retain_winner_source, directory, contender)
    write_json(directory / 'intent.json', {'objective': spec['prompt'], 'dimension_shape': shape})
    write_json(directory / f'{directory.name}-leaderboard.json', board)
    write_json(directory / 'wave-handoff.json', handoff)
    _ensure_wave_cdr_report(directory, prediction_spec, shape, deliveries, board)
    if managed:
        _update_cc_scorecard(directory, spec, deliveries, board['results'],
                             certified=True, handoff=handoff, board=board)
    refs = {}
    if profiling:
        refs = await asyncio.to_thread(gui_kernel_profile.finalists, directory, inputs, gpus, contenders,
                                       ranked, profiling)
    winner_ref = refs.get(winner['id'])
    if enrollment is not None and winner_ref:
        try:
            receipt = await asyncio.to_thread(
                _record_managed_profile_at_home, campaign_home, directory, contender, winner_ref, inputs['model'])
            if receipt:
                with Store(campaign_home) as campaign_store:
                    await _qualify_managed_profile(campaign_store, spec, contender['task_id'], receipt['obs_id'])
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            write_json(directory / 'kernel-profile-unavailable.json', {'reason': sanitize(str(exc))[:300]})
    return {**({'kernel_profiles': refs} if refs else {}), 'status': 'completed', 'wave_id': directory.name,
            'intent_id': provenance[0]['intent_id'],
            'winner': {**({'kernel_profile': winner_ref} if winner_ref else {}),
                       **({'cell': winner['cell'], 'quant': quant} if measured else {}),
                       **({'runtime': contender['runtime'], 'quant': quant} if managed_runtime else {}),
                       'id': winner['id'], 'decode_tok_s': winner['decode_tok_s'],
                       'base_commit': source['base_commit'], 'head_tree': source['head_tree'], 'commit': commit}}


def main():
    from .release_gate.contract import GateError

    request, output = map(Path, sys.argv[1:])
    stage = 'setup'
    identity = {}

    def on_stage(name, run_id=None):
        nonlocal stage
        stage = name
        if 'attempt_id' in identity:
            # A later batch can be planning while earlier Factory directories still exist.
            write_json(output.parent / 'wave-stage.json', dict(identity, stage=stage, run_id=run_id))

    try:
        spec = read_object(request)
        identity = {key: spec[key] for key in ('wave_id', 'campaign_id', 'iteration', 'attempt_id') if key in spec}
        result = asyncio.run(execute_wave(spec, output.parent, on_stage=on_stage))
    except GateError as exc:
        write_json(output, dict(identity, status='failed', finished_at=time.time(), release_error=exc.reason))
        return 1
    except Exception as exc:
        import traceback
        traceback.print_exc(file=sys.stderr)
        failure = attempts.failure_details(str(exc), stage=stage, exit_code=getattr(exc, 'returncode', None))
        if stage in ('planner', 'intent') and stage == failure['stage']:
            evidence = stage_evidence(output.parent)
            if evidence.get('stage') == stage and 'stage_status' in evidence:
                failure.update(evidence)
        failure['error'] = failure.pop('reason')
        write_json(output, dict(identity, status='failed', finished_at=time.time(), **failure))
        return 1
    write_json(output, dict(result, **identity))
    return 0


if __name__ == '__main__':
    sys.exit(main())
