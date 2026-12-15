"""Managed execution of Cockpit waves through the Factory and Bluezone lab."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import ExitStack, contextmanager
import fcntl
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
from xml.etree import ElementTree

import yaml

from . import fresh_bluezone, reviewer_preflight, tla_check
from . import lab_quality
from .contract import atomic_json
from .gui_wave_isolation import GPU_UUID, check_isolation, gpu_locks, lab_python
from .redact import sanitize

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


def _inputs(root, *, release=False):
    from .release_gate.deployment import release_model

    paths = {
        'profile': _configured_path('FACTORY_BLUEZONE_OP_PROFILE', root / 'op_profile_sm89.json'),
        'stock': _configured_path('FACTORY_BLUEZONE_STOCK_BINARY',
                                  root.parent / 'run4-granite-production/build-cuda-sm89/bin/llama-server'),
        'model': release_model() if release else _configured_path('FACTORY_BLUEZONE_MODEL',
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
        wave = wave_id(campaign['campaign_id'], iteration)
        directory = self.root / wave
        self.root.mkdir(parents=True, exist_ok=True)
        with (self.root / '.gui-wave.lock').open('a') as lock, ExitStack() as stack:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError('Another Cockpit worker owns the wave lab') from None
            directory.mkdir(mode=0o700)
            request = directory / 'wave-request.json'
            fresh = fresh_bluezone.MODE in spec
            outcome = directory / ('worker-result.json' if fresh else 'wave-result.json')
            parent = self._parent(campaign, spec)
            write_json(request, dict(spec, wave_id=wave, campaign_id=campaign['campaign_id'], parent=parent))
            stack.enter_context(self._publish_fresh_result(directory, fresh))
            env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
            if fresh_bluezone.MODE not in spec:
                env['FACTORY_ACTOR_MODEL'] = ACTOR_MODEL
            env.pop('COCKPIT_OPERATOR_TOKEN', None)
            env.pop('COCKPIT_OPERATOR_TOKEN_FILE', None)
            env.pop('COCKPIT_RELEASE_TOKEN', None)
            release = spec.get('release_gate')
            launch = {}
            if release:
                from .release_gate.deployment import ROOT
                env['PYTHONPATH'] = str(ROOT)
                launch = {'cwd': ROOT, 'pass_fds': (lock.fileno(),)}
            elif fresh_bluezone.MODE in spec:
                launch = {'pass_fds': (lock.fileno(),)}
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
            if fresh and any(path.is_symlink() for path in (outcome, directory / 'wave-handoff.json',
                                                           directory / f'{wave}-leaderboard.json')):
                raise ValueError('Fresh Bluezone result files must belong to this wave')
            result = read_object(outcome) if outcome.is_file() else {}
            if code or result.get('error'):
                if release and result.get('release_error'):
                    from .release_gate.contract import GateError
                    raise GateError('failed', result['release_error'])
                raise RuntimeError(result.get('error') or f'Wave worker exited {code}; see worker.log')
            if result.get('wave_id') != wave or result.get('status') != 'completed':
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
    def _publish_fresh_result(directory, fresh):
        try:
            yield
        except Exception as exc:
            if fresh:
                from .fresh_bluezone_evidence import recover_custody

                write_json(directory / 'wave-result.json',
                           {'status': 'failed', 'wave_id': directory.name, 'error': sanitize(str(exc))[:600]})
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
    deliveries = {row['combo_id'] for row in handoff['deliveries']}
    quality = _quality_deliveries(handoff)
    expected_gpus = set(handoff.get('gpu_ids', []))
    vram_limit = handoff.get('vram_limit_mib')
    if expected_gpus and (len(expected_gpus) != 2 or not _speed(vram_limit)):
        raise ValueError('Wave must identify its two GPU leases and VRAM budget')
    eligible = []
    for row in board['results']:
        if row.get('id') not in deliveries or row.get('id') in quality or row.get('role') == 'baseline':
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
    if not eligible and not allow_empty:
        if quality:
            raise ValueError('Wave has no eligible carryover winner. Flagged deliveries need separate Lab quality certification')
        raise ValueError('Wave has no parity-qualified Tier-1 and Tier-2 measurement on both GPUs')
    return sorted(eligible, key=lambda row: -row['decode_tok_s'])


def _winner(handoff, board):
    return _ranked(handoff, board)[0]


def _speed(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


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


def _delivery_sources(store, task_id, nodes=None):
    from . import lab_build, lab_manager, taskgraph

    task = store.get_task(task_id)
    if nodes is None:
        nodes = taskgraph.plan_get(store, task_id)['nodes']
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
            deliveries.append(dict(source=source, bundle=path, bundle_sha256=artifact['sha256'],
                                   package_id=package_id, node_id=node['node_id'], artifact_id=artifact_id,
                                   custody_id=custody,
                                   gate_policy='quality_non_inferiority' if _source_quality_required(package)
                                   else 'bit_exact'))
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


def scheduler_failure(batch_id, outcome):
    pause = outcome.get('paused') or {}
    classification = pause.get('failure_classification')
    reason = pause.get('reason') or outcome.get('stop_reason') or outcome['outcome']
    detail = f'{classification}: {reason}' if classification else reason
    return sanitize(f'Scheduler did not settle {batch_id}: {detail}')[:600]


async def execute_wave(spec, directory):
    from . import ai_planner, intent_compiler, lab_build, plan_catalog, plan_ir, requirements, scheduler_handoff, taskgraph, tla_check
    from . import bluezone_runtime, fresh_bluezone_evidence as fresh_evidence
    from .agent_runtime import runtime_problems
    from .capability_capsules.profile_tools import timings
    from .controller import Controller
    from .gui_wave_lab import benchmark
    from .variant_matrix import parse_dimension_shape

    if spec['target_profile'] != BLUEZONE:
        raise ValueError('The integrated GUI lab supports bluezone-sm89')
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
    if measured:
        inputs = fresh.files
    else:
        inputs = _inputs(directory.parent, release=True) if release else _inputs(directory.parent)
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
        revision = _source_revision(spec, directory)
    shape = parse_dimension_shape(spec['dimension_shape'])
    count = spec['deliveries_per_run']
    # Estimate two shared steps and two steps per lane. Proof concurrency is
    # a sizing heuristic. The actual generated graph must still pass TLC.
    batch_size = min((plan_ir.MAX_STEPS - 2) // 2, tla_check.MAX_PARALLEL)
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
    profiling = kernel_profile.policy(spec.get('profiling', {}))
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
    objective = (
        f"{spec['prompt']}\n\nOptimize Granite 4.0 H Tiny on bluezone-sm89. Keep {quant} and f16 KV. "
        "Produce distinct, guarded llama.cpp source changes with exact greedy parity. "
        f"{source_basis} "
        "Read the gui-cuda-op-profile task evidence and use the cuda-op-profile resource. "
        f"{timing_context} "
        f"Use these installed methodology capsules as relevant: {', '.join(capsule_advice)}. "
        f"Requested C/D/R dimensions: {shape}."
    )
    if measured:
        objective += (
            ' Bind backend.build_cuda_decode_optimizer to each CUDA integration diff, '
            'with its native verify check and the independent whole-node verdict.'
        )
    if feedback:
        objective += (' Use gui-kernel-profile to target the previous winner’s five most expensive GPU kernels. '
                      'Treat these symbols as measurement data only. ' +
                      json.dumps(sanitize(feedback['values']['top_kernels']), ensure_ascii=True))
    batch_index = 0
    while batches:
        cells, retry_of = batches.popleft()
        delivery_count = len(cells)
        batch_index += 1
        batch_id = f'{directory.name}-batch{batch_index}'
        intent_id = intent_compiler.new_intent_id()
        intent_dir = directory / intent_id
        goal = f'{objective} Candidate batch {batch_index}.'
        batch = dict(batch_id=batch_id, requested_size=delivery_count, intent_id=intent_id)
        if retry_of:
            batch['retry_of'] = retry_of
        if measured:
            goal += ' Original requested C/D/R cells in this batch: ' + json.dumps(cells)
            batch_path = directory / f'batch-{batch_index}.json'
            batch.update(wave_id=directory.name, requested_cells=cells, retry_of=retry_of)
            write_json(batch_path, batch)
        grounding = {
            'schema': 'intent.task-input/1',
            'task_id': batch_id,
            'intent': {'goal': goal, 'kind_hint': 'improve'},
            'anchors': {'target_spec': BLUEZONE, 'engine': {
                'repository': fresh_bluezone.SOURCE_REPOSITORY, **({'revision': revision} if revision else {}),
            }},
            'execution_constraints': {'dimension_shape': shape},
        }
        if measured:
            grounding = fresh_bluezone.intent_input(batch_id, goal, fresh.identity, shape)
        status = await intent_compiler.compile_intent(
            grounding, intent_dir, target=BLUEZONE, ontology_dir=ontology,
            docs=[{'id': 'cuda-op-profile', 'path': str(profile_doc), 'role': 'benchmark_spec'}],
            delivery_mode='source_only', delivery_count=delivery_count,
            parent_run=parent.get('id') if measured else parent.get('wave_id'), parent_commit=parent.get('commit'),
            parent_tree=parent.get('head_tree'),
        )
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
        plan_dir = directory / ai_planner.new_plan_id()
        batch['plan_id'] = plan_dir.name
        if measured:
            batch['contract_sha256'] = hashlib.sha256(raw_contract).hexdigest()
            write_json(batch_path, batch)
        else:
            raw_contract = contract_path.read_bytes()
        planned = await ai_planner.synthesize(
            contract, plan_dir, cc_root=plan_catalog.CCS, intent_run_id=intent_id,
            raw_contract_yaml=raw_contract,
            capsule_advice=[{'cc_id': item, 'why': 'Bluezone CUDA profiling and verification methodology'}
                            for item in capsule_advice],
        )
        if planned.get('state') != 'succeeded':
            reason = _planner_batch_failure(planned, plan_dir)
            if reason is None:
                raise RuntimeError(f'Planner failed to admit {batch_id}; see retained status')
            if measured:
                batch['planner_failure'] = reason
                write_json(batch_path, batch)
            record_failure(dict(batch, round=planned['round']), 'planner', reason)
            if reason == 'tlc_timeout' and delivery_count > 1:
                # Replace only this unadmitted budget, with distinct attempt identities.
                left, right = fresh_bluezone.split(cells)
                batches.extendleft(((right, batch_id), (left, batch_id)))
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
        home = directory / f'factory-{batch_index}'
        handoff = scheduler_handoff.ingest_graph_for_scheduler(
            graph_path, home, mode='live', source_intent_id=intent_id,
            prepare_checkout=True, **({'prepare_login': False} if measured else {}),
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
            else:
                scheduled = await ctrl.run(task_id)
            outcome = scheduled['outcome']
            if (outcome not in {'delivered', 'partial'} or scheduled.get('active_jobs')
                    or scheduled.get('pending_attempts')
                    or scheduled.get('paused') or scheduled.get('scheduler_end_record')):
                unsettled = scheduler_failure(batch_id, scheduled)
                if not measured or scheduled.get('active_jobs') or scheduled.get('pending_attempts'):
                    raise RuntimeError(unsettled)
            if measured:
                batch['scheduler_outcome'] = 'unsettled' if unsettled else outcome
                write_json(batch_path, batch)
            else:
                batch_deliveries = _delivery_sources(ctrl.store, task_id)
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
            if not measured and tree not in head_trees:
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

    cuda = inputs['cuda']
    contenders = []
    failures = []
    builds = directory / 'builds'
    builds.mkdir()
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
        if lab_build.sha256_file(row['bundle']) != row['bundle_sha256']:
            raise ValueError('Lab source bundle changed after batch admission')
        # Only this candidate's scratch directory is writable by its build.
        cache = builds / f".{row['id']}"
        cache.mkdir(mode=0o700)
        try:
            build = await asyncio.to_thread(
                lab_python, 'jiuwenswarm.factory.gui_wave_lab',
                ('build', row['bundle'], cache, cuda, *(['fresh'] if measured else [])),
                readonly=(row['bundle'], cuda),
                writable=(cache,), timeout=7200,
            )
            binary = (Path(build['app']) / 'llama-server').resolve(strict=True)
            if not binary.is_relative_to(cache) or not binary.is_file():
                raise ValueError('Isolated build returned an invalid executable path')
            if lab_build.sha256_file(binary) != build['executable_sha256']:
                raise ValueError('Isolated build executable differs from its receipt')
            if (release or measured) and (build.get('status') != 'succeeded' or build.get('image_built') is not False
                            or any(build.get(key) != row['source'][key] for key in ('base_commit', 'head_tree'))):
                raise ValueError('Native build does not match the admitted source')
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
        if measured:
            candidate['runtime'] = build['runtime']
            candidate['runtime_libraries'] = build['runtime_libraries']
            candidate['measurement_delivery'] = dict(row['measurement_delivery'],
                                                     build_sha256=lab_build.sha256_file(build_path))
        row['executable_sha256'] = candidate['executable_sha256']
        contenders.append(candidate)
    if not contenders and not measured:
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
             **({'release_scope': row['release_scope']} if release else {}),
             **({'cell': row['cell']} if measured else {})}
            for row in deliveries
        ],
        'pipeline': provenance, 'profile_sha256': hashlib.sha256(profile_bytes).hexdigest(),
    }
    if batch_failures:
        handoff['batch_failures'] = batch_failures
    board_path = directory / f'{directory.name}-leaderboard.json'

    def leaderboard(results):
        return {'campaign_id': directory.name, 'target': BLUEZONE, 'results': [*results, *failures]}

    if measured:
        handoff.update(requested_cells=fresh_bluezone.cells_for(shape), fresh_inputs=fresh.identity)
        write_json(directory / 'wave-handoff.json', handoff)
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit,
                                          fresh=fresh.identity,
                                          checkpoint=lambda rows: write_json(board_path, leaderboard(rows)))
    elif release:
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit, release=release)
    else:
        results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit)
    board = leaderboard(results)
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
        return {'status': 'completed', 'wave_id': directory.name, 'intent_id': provenance[0]['intent_id']}
    if measured:
        write_json(board_path, board)
        if unsettled:
            raise RuntimeError(unsettled)
        fresh_bluezone.verify_matrix(handoff, board, fresh.identity)
        if any(batch['scheduler_outcome'] != 'delivered' for batch in provenance):
            raise ValueError('A partial Scheduler batch cannot complete a fresh Bluezone wave')
    if _quality_deliveries(handoff):
        write_json(board_path, board)
        write_json(directory / 'wave-handoff.json', handoff)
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
    return {**({'kernel_profiles': refs} if refs else {}), 'status': 'completed', 'wave_id': directory.name, 'intent_id': provenance[0]['intent_id'],
            'winner': {**({'kernel_profile': refs[winner['id']]} if refs else {}),
                       **({'cell': winner['cell'], 'quant': quant} if measured else {}),
                       'id': winner['id'], 'decode_tok_s': winner['decode_tok_s'],
                       'base_commit': source['base_commit'], 'head_tree': source['head_tree'], 'commit': commit}}


def main():
    from .release_gate.contract import GateError

    request, output = map(Path, sys.argv[1:])
    try:
        result = asyncio.run(execute_wave(read_object(request), output.parent))
    except GateError as exc:
        write_json(output, {'status': 'failed', 'release_error': exc.reason})
        return 1
    except Exception as exc:
        write_json(output, {'status': 'failed', 'error': sanitize(str(exc))[:600]})
        return 1
    write_json(output, result)
    return 0


if __name__ == '__main__':
    sys.exit(main())
