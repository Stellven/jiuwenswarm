"""Managed execution of Cockpit waves through the Factory and Bluezone lab."""
from __future__ import annotations

import asyncio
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

from .contract import atomic_json
from .gui_wave_isolation import GPU_UUID, check_isolation, file_lease, gpu_locks, lab_python, measurement_lease
from .redact import sanitize

BLUEZONE = 'bluezone-sm89'
DEFAULT_ROOT = Path.home() / 'studio-runs' / 'run5-hillclimb'
WAVE_PATTERN = r'gui-wave-crun-[a-f0-9]{12}-iter[1-9][0-9]?'
WAVE_ID = re.compile(WAVE_PATTERN)
MANAGED_WINNER = re.compile(rf'({WAVE_PATTERN})-[1-9][0-9]*')
ACTOR_MODEL = 'gpt-6.2-sol'
WAVE_CONFLICT = 'Another Cockpit worker owns the wave lab'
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


def worker_environment():
    env = dict(os.environ, FACTORY_ACTOR_MODEL=ACTOR_MODEL, PYTHONDONTWRITEBYTECODE='1')
    env.pop('COCKPIT_OPERATOR_TOKEN', None)
    env.setdefault('FACTORY_PLANNER_MODEL', ACTOR_MODEL)
    env.setdefault('FACTORY_SCHEDULER_MODEL', ACTOR_MODEL)
    return env


def reviewer_configured():
    from .node_check import default_reviewer
    try:
        return default_reviewer() is not None
    except (OSError, ValueError):
        return False


def worker_preflight():
    from .agent_runtime import runtime_problems
    if problems := runtime_problems('actor', model=ACTOR_MODEL):
        raise ValueError(', '.join(problems))
    if not reviewer_configured():
        raise ValueError('Factory reviewer configuration is missing or invalid')


def completed_wave(directory, spec):
    wave = directory.name
    result = read_object(directory / 'wave-result.json')
    if result.get('wave_id') != wave or result.get('status') != 'completed' or result.get('error'):
        raise ValueError('Wave worker did not return matching completion evidence')
    handoff = read_object(directory / 'wave-handoff.json')
    board = read_object(directory / f'{wave}-leaderboard.json')
    if (handoff.get('schema') != 'factory.wave-handoff/1'
            or handoff.get('campaign_id') != wave or board.get('campaign_id') != wave
            or handoff.get('target_profile') != spec['target_profile']):
        raise ValueError('Wave artifacts do not match the active wave')
    winner = _winner(handoff, board)
    retained = result.get('winner') or {}
    if retained.get('id') != winner['id'] or retained.get('decode_tok_s') != winner['decode_tok_s']:
        raise ValueError('Worker winner does not match the certified leaderboard')
    return dict(result, best_candidate_id=winner['id'], best_decode_tok_s=winner['decode_tok_s'])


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
        with file_lease(self.root / '.gui-wave.lock', WAVE_CONFLICT, create=True) as lease:
            request = directory / 'wave-request.json'
            outcome = directory / 'wave-result.json'
            parent = self._parent(campaign, spec)
            envelope = sanitize(dict(spec, wave_id=wave, campaign_id=campaign['campaign_id'], parent=parent))
            if directory.exists():
                from .gui_wave_recovery import retained_path
                if read_object(retained_path(request)) != envelope:
                    raise ValueError('Retained wave request differs from the managed iteration')
                if not outcome.is_file():
                    raise ValueError('Retained wave needs explicit campaign recovery')
                if command == [sys.executable, '-m', 'jiuwenswarm.factory.gui_wave_executor']:
                    from .gui_wave_recovery import certify_completion
                    return certify_completion(directory, envelope)[0]
                for path in (outcome, directory / 'wave-handoff.json', directory / f'{wave}-leaderboard.json'):
                    retained_path(path)
                return completed_wave(directory, envelope)
            directory.mkdir(mode=0o700)
            write_json(request, envelope)
            env = worker_environment()
            env['FACTORY_GUI_WAVE_LEASE_FD'] = str(lease)
            timeout = int(os.environ.get('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '28800'))
            with tempfile.TemporaryFile() as log:
                with self._process_lock:
                    if self._closed:
                        raise RuntimeError('Cockpit is shutting down')
                    child = subprocess.Popen(
                        [*command, str(request), str(outcome)], env=env, start_new_session=True,
                        pass_fds=(lease,),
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
            return completed_wave(directory, spec)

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
            result = read_object(self.root / prior / 'wave-result.json')
            winner = result.get('winner')
            if (result.get('status') == 'completed' and result.get('wave_id') == prior
                    and isinstance(winner, dict) and winner.get('id') == candidate):
                return dict(winner, wave_id=prior)
            raise ValueError('Requested parent is missing matching winner evidence')
        return {'id': candidate}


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


def _delivery_sources(ctrl, task_id):
    from . import lab_build, lab_manager, taskgraph

    store = ctrl.store
    task = store.get_task(task_id)
    nodes = taskgraph.plan_get(store, task_id)['nodes']
    deliveries = []
    for node in nodes:
        if node.get('kind') != 'deliver' or node.get('state') != 'done':
            continue
        custody = lab_manager.custody_receipt(store, task, node, node['evidence_ids'])
        if not custody:
            continue
        custody_row = store.read(task_id, custody)
        package_id = custody_row['values']['package_id']
        package = json.loads(store.artifact_bytes(task_id, f'lab-package:{package_id}'))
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
            deliveries.append({'source': source, 'bundle': path, 'bundle_sha256': artifact['sha256'],
                               'package_id': package_id, 'node_id': node['node_id']})
    if not deliveries:
        raise ValueError('Scheduler produced no completed source deliveries with current Lab custody')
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


def wave_batch_sizes(count):
    from . import plan_ir, tla_check

    # Keep the wave on the Planner/proof bounds used for managed batches.
    bound = min((plan_ir.MAX_STEPS - 2) // 2, tla_check.MAX_PARALLEL)
    if bound < 1 or count < 0:
        raise ValueError('Invalid managed wave delivery budget')
    return [min(bound, count - offset) for offset in range(0, count, bound)]


async def _run_wave_batch(directory, batch_index, delivery_count, *, objective, revision, shape, ontology,
                          profile_doc, profile_bytes, agent_profile, parent, feedback):
    from . import ai_planner, intent_compiler, kernel_profile, plan_catalog, requirements, scheduler_handoff
    from .controller import Controller

    intent_id = intent_compiler.new_intent_id()
    intent_dir = directory / intent_id
    grounding = {
        'schema': 'intent.task-input/1',
        'task_id': f'{directory.name}-batch{batch_index}',
        'intent': {'goal': f'{objective} Candidate batch {batch_index}.', 'kind_hint': 'improve'},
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
    if read_object(plan_dir / 'task.json').get('task_id') != grounding['task_id']:
        raise ValueError('Planner task differs from the managed batch ID')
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
    if task_id != grounding['task_id'] or task['source']['pre_integration_commit'] != revision:
        raise ValueError('Scheduler task differs from the managed batch and source pin')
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
        scheduled = await ctrl.run(task_id)
        if (scheduled.get('outcome') != 'delivered' or scheduled.get('active_jobs')
                or scheduled.get('paused') or scheduled.get('scheduler_end_record')):
            raise RuntimeError('Factory batch has not settled with idle source custody')
        batch_deliveries = _delivery_sources(ctrl, task_id)
    finally:
        ctrl.store.close()
    return dict(intent_id=intent_id, plan_id=plan_dir.name, run_id=handoff['run_id']), batch_deliveries


async def execute_wave(spec, directory, *, retained_batches=(), physical_gpus=None, gpu_lease=None):
    from . import intent_compiler
    from .capability_capsules.profile_tools import timings
    from .variant_matrix import parse_dimension_shape

    if spec['target_profile'] != BLUEZONE:
        raise ValueError('The integrated GUI lab supports bluezone-sm89')
    worker_preflight()
    inputs = _inputs(directory.parent)
    gpus = physical_gpus if gpu_lease is not None else _gpu_ids()
    check_isolation()
    availability = gpu_locks(gpus) if gpu_lease is None else measurement_lease(gpus, gpu_lease)
    with availability:
        pass  # The ordinary worker takes a fresh Lab lease when measuring.
    profile_bytes = inputs['profile'].read_bytes()
    profile = json.loads(profile_bytes)
    if not isinstance(profile, dict):
        raise ValueError('Bluezone CUDA profile must be a JSON object')
    timings(profile)
    parent = spec.get('parent') or {}
    grounded_parent = parent
    if retained_batches:
        revision = retained_batches[0].revision
        grounded_parent = retained_batches[0].parent
        if any(batch.revision != revision or batch.parent != grounded_parent for batch in retained_batches):
            raise ValueError('Retained batches disagree on the pinned source lineage')
        if parent:
            if _source_revision(spec, directory) != revision:
                raise ValueError('The current parent differs from retained source lineage')
        elif retained_batches[0].source_mirror:
            os.environ['FACTORY_SOURCE_MIRROR_DIR'] = str(retained_batches[0].source_mirror)
        elif _source_revision(spec, directory) != revision:
            raise ValueError('The current source differs from retained source lineage')
    else:
        revision = _source_revision(spec, directory)
    shape = parse_dimension_shape(spec['dimension_shape'])
    count = spec['deliveries_per_run']
    batches = wave_batch_sizes(count - sum(batch.count for batch in retained_batches))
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
        pinned_target = ontology / 'examples/specs' / target_spec.name
        if ontology.exists():
            if gpu_lease is None or pinned_target.read_bytes() != target_spec.read_bytes():
                raise ValueError('Retained wave ontology differs from the selected target')
        else:
            shutil.copytree(source_ontology, ontology, ignore=shutil.ignore_patterns('__pycache__', '*.pyc', '.git'))
            shutil.copyfile(target_spec, pinned_target)
    profile_doc = directory / 'op-profile-sm89.md'
    agent_profile = {key: value for key, value in profile.items() if key != 'command'}
    profile_text = '# CUDA operation profile\n\n' + json.dumps(agent_profile, indent=2) + '\n'
    if profile_doc.exists():
        if gpu_lease is None or profile_doc.read_text(encoding='utf-8') != profile_text:
            raise ValueError('Retained wave operation profile differs from the selected profile')
    else:
        with profile_doc.open('x', encoding='utf-8') as stream:
            stream.write(profile_text)
    from . import gui_kernel_profile, kernel_profile
    profiling = kernel_profile.policy(spec.get('profiling', {}))
    feedback = gui_kernel_profile.feedback(directory, parent) if profiling else None
    if grounded_parent:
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
    provenance = []
    deliveries = []
    head_trees = set()

    def collect(batch, sources, budget):
        if not sources or len(sources) > budget:
            raise ValueError('Scheduler returned invalid source custody for the batch budget')
        provenance.append(batch)
        for source in sources:
            tree = source['source']['head_tree']
            if source['source']['base_commit'] != revision:
                raise ValueError('Lab source bundle changed the pinned source revision')
            if tree not in head_trees:
                head_trees.add(tree)
                deliveries.append(dict(source, id=f'{directory.name}-{len(deliveries) + 1}'))

    for batch in retained_batches:
        collect(batch.pipeline, batch.sources, batch.count)
    for index, count in enumerate(batches, len(retained_batches) + 1):
        batch, sources = await _run_wave_batch(
            directory, index, count, objective=objective, revision=revision, shape=shape,
            ontology=ontology, profile_doc=profile_doc, profile_bytes=profile_bytes,
            agent_profile=agent_profile, parent=grounded_parent, feedback=feedback,
        )
        collect(batch, sources, count)
    return await _finish_wave(spec, directory, inputs, gpus, vram_limit, shape, deliveries,
                              provenance, profile_bytes, profiling, lease=gpu_lease)


async def _finish_wave(spec, directory, inputs, gpus, vram_limit, shape, deliveries,
                       provenance, profile_bytes, profiling, *, lease):
    from . import gui_kernel_profile, lab_build
    from .gui_wave_lab import benchmark

    parent = spec.get('parent') or {}
    cuda = inputs['cuda']
    contenders = []
    failures = []
    builds = directory / 'builds'
    builds.mkdir()
    for row in deliveries:
        if lab_build.sha256_file(row['bundle']) != row['bundle_sha256']:
            raise ValueError('Lab source bundle changed after batch admission')
        # Only this candidate's scratch directory is writable by its build.
        cache = builds / f".{row['id']}"
        cache.mkdir(mode=0o700)
        try:
            build = await asyncio.to_thread(
                lab_python, 'jiuwenswarm.factory.gui_wave_lab',
                ('build', row['bundle'], cache, cuda), readonly=(row['bundle'], cuda),
                writable=(cache,), timeout=7200,
            )
            binary = (Path(build['app']) / 'llama-server').resolve(strict=True)
            if not binary.is_relative_to(cache) or not binary.is_file():
                raise ValueError('Isolated build returned an invalid executable path')
            if lab_build.sha256_file(binary) != build['executable_sha256']:
                raise ValueError('Isolated build executable differs from its receipt')
        except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
            failure = {'id': row['id'], 'status': 'build_failed', 'stage1_ok': False, 'parity': False,
                       'error': str(exc)[:600]}
            write_json(builds / f"{row['id']}.json", failure)
            failures.append(failure)
            continue
        write_json(builds / f"{row['id']}.json", build)
        candidate = dict(row, binary=binary, executable_sha256=build['executable_sha256'])
        row['executable_sha256'] = candidate['executable_sha256']
        contenders.append(candidate)
    if not contenders:
        raise RuntimeError('No admitted candidate built successfully; see build receipts')
    lease_options = {'lease': lease} if lease is not None else {}
    results = await asyncio.to_thread(benchmark, directory, inputs, gpus, contenders, vram_limit, **lease_options)
    handoff = {
        'schema': 'factory.wave-handoff/1', 'campaign_id': directory.name,
        'continuous_campaign_id': spec['campaign_id'], 'target_profile': BLUEZONE,
        'dimension_shape': shape, 'parent_winner': parent.get('id'),
        'gpu_ids': list(gpus), 'vram_limit_mib': vram_limit,
        'deliveries': [
            {'combo_id': row['id'], 'quant': 'Q2_K', 'source': row['source'],
             'bundle_sha256': row['bundle_sha256'], 'executable_sha256': row.get('executable_sha256'), 'package_id': row['package_id'],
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
                                       ranked, profiling, **lease_options)
    return {**({'kernel_profiles': refs} if refs else {}), 'status': 'completed', 'wave_id': directory.name, 'intent_id': provenance[0]['intent_id'],
            'winner': {**({'kernel_profile': refs[winner['id']]} if refs else {}),
                       'id': winner['id'], 'decode_tok_s': winner['decode_tok_s'],
                       'base_commit': source['base_commit'], 'head_tree': source['head_tree'], 'commit': commit}}


def main():
    if sys.argv[1:2] == ['recover']:
        from .gui_wave_recovery import main as recover
        return recover(sys.argv[2:])
    request, output = map(Path, sys.argv[1:])
    path = output.parent.parent / '.gui-wave.lock'
    inherited = os.environ.pop('FACTORY_GUI_WAVE_LEASE_FD', None)
    try:
        if inherited is None:
            with file_lease(path, WAVE_CONFLICT, create=True):
                return _run_worker(request, output)
        fd = int(inherited)
        if not os.path.samestat(os.fstat(fd), path.lstat()):
            raise ValueError('Invalid inherited wave lease')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        os.set_inheritable(fd, False)
        return _run_worker(request, output)
    except (OSError, RuntimeError, ValueError):
        print('Could not acquire the managed wave lease', file=sys.stderr)
        return 1


def _run_worker(request, output):
    directory = output.parent
    progress = ('factory-*', 'intent-*', 'plan-*', 'builds', 'lab', 'winner-source', 'wave-handoff.json')
    if output.exists() or output.is_symlink() or any(any(directory.glob(pattern)) for pattern in progress):
        print('Retained wave needs explicit campaign recovery', file=sys.stderr)
        return 1
    try:
        result = asyncio.run(execute_wave(read_object(request), directory))
        write_json(output, result)
        return 0
    except Exception as exc:
        write_json(output, {'status': 'failed', 'error': sanitize(str(exc))[:600]})
        return 1


if __name__ == '__main__':
    sys.exit(main())
