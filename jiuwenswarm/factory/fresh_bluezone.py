"""Admission inputs and original cells for the measured Bluezone Cockpit wave."""
from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import subprocess
from zipfile import BadZipFile, ZipFile

from . import bluezone_runtime, lab_build, plan_ir, tla_check
from .release_gate.contract import MODEL, SHAPE, SMOKE_SHAPE, TARGET, DIGEST, cells_for, matches
from .release_gate.deployment import verify_model
from .variant_matrix import parse_dimension_shape

MODE = 'fresh_bluezone_q4'
SOURCE_REPOSITORY = 'https://github.com/ggml-org/llama.cpp.git'
PUBLIC_FIELDS = {'prompt', 'requirement', 'target_profile', 'dimension_shape', 'iterations_k',
                 'deliveries_per_run', 'weight_quant', 'kv_cache', 'carry_over_best',
                 'initial_parent_winner', 'parent_winner'}
RUNTIME_FILE = 'factory-bluezone-runtime.json'
RUNTIME_SWITCHES = frozenset({
    'LLAMA_MAMBA_BLOCK_FUSE', 'LLAMA_GQA_ROPE_OPT', 'LLAMA_MOE_FUSE_V2',
    'LLAMA_M6_MAMBA_BATCH_MATH', 'LLAMA_BLUEZONE_CUDA_DECODE',
})


def request(payload):
    prompt = payload.get('prompt') or payload.get('requirement')
    shape = payload.get('dimension_shape', SHAPE)
    if isinstance(shape, str):
        shape = shape.replace('×', 'x')
    shape = parse_dimension_shape(shape)
    if shape not in (SHAPE, SMOKE_SHAPE):
        raise ValueError('Fresh Bluezone requires a 4x1x4 or 2x1x1 wave')
    count = len(cells_for(shape))
    if (payload.keys() - PUBLIC_FIELDS or not isinstance(prompt, str) or not prompt.strip()
            or payload.get('target_profile', TARGET) != TARGET
            or type(payload.get('iterations_k', 1)) is not int or payload.get('iterations_k', 1) != 1
            or type(payload.get('deliveries_per_run', count)) is not int or payload.get('deliveries_per_run', count) != count
            or payload.get('weight_quant', MODEL['quant']) != MODEL['quant']
            or payload.get('kv_cache', MODEL['kv']['k']) != MODEL['kv']['k']
            or payload.get('carry_over_best', False) is not False
            or payload.get('initial_parent_winner') not in (None, '')
            or payload.get('parent_winner') not in (None, '')):
        raise ValueError('Fresh Bluezone requires one 4x1x4 or 2x1x1 wave with the matching delivery count, Q4_K_M with f16 KV, and no carryover')
    return {'prompt': prompt.strip(), 'target_profile': TARGET, 'dimension_shape': shape,
            'iterations_k': 1, 'deliveries_per_run': count, 'carry_over_best': False,
            'weight_quant': MODEL['quant'], 'kv_cache': MODEL['kv']['k']}


def batches(shape=SHAPE):
    # One inspection and one portability preflight are shared. Each C lane
    # needs its own integration and source-only delivery within the proven cap.
    width = min(shape['C'], (plan_ir.MAX_STEPS - 2) // 2, tla_check.MAX_PARALLEL)
    if width < 1:
        raise ValueError('Planner graph and proof limits admit no Bluezone compute lanes')
    by_runtime = ([cell for cell in cells_for(shape) if cell[2] == r] for r in range(1, shape['R'] + 1))
    return [tuple(group[offset:offset + width]) for group in by_runtime for offset in range(0, len(group), width)]


def split(cells):
    half = len(cells) // 2
    return cells[:half], cells[half:]


def bind_cells(graph, cells):
    from .release_gate.ontology import verify_plan

    if len(graph['nodes']) > plan_ir.MAX_STEPS:
        raise ValueError('Bluezone planner graph exceeds the legal step budget')
    return dict(zip(sorted(verify_plan(graph, len(cells))), cells, strict=True))


def bind_deliveries(rows, planned):
    seen = set()
    for row in rows:
        node = row['node_id']
        if node in seen or node not in planned:
            raise ValueError('Factory returned duplicate or unplanned Bluezone source custody')
        seen.add(node)
        row['cell'] = planned[node]
    return seen


def original_cell(value):
    if not isinstance(value, (list, tuple)) or len(value) != 3 or any(type(axis) is not int for axis in value):
        raise ValueError('Invalid original Bluezone cell coordinate')
    return tuple(value)


def _path(key, *, directory=False, executable=False):
    path = Path(os.environ.get(key, '')).expanduser()
    if (not path.is_absolute() or not (path.is_dir() if directory else path.is_file())
            or not os.access(path, os.R_OK | (os.X_OK if directory or executable else 0))):
        raise ValueError(f'{key} must name an accessible {"directory" if directory else "staged file"}')
    return path.resolve(strict=True)


def _object(path):
    with path.open('rb') as stream:
        raw = stream.read(32 * 1024 + 1)
    if len(raw) > 32 * 1024:
        raise ValueError('Bluezone build evidence is too large')
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError('Bluezone build evidence must be a JSON object')
    return value


def runtime_launch(runtime):
    from .capability_capsules.speculative_decode_suite.run import configuration

    if not isinstance(runtime, dict) or runtime.keys() - {'switches', 'speculation'}:
        raise ValueError('Invalid Bluezone runtime settings')
    switches = runtime.get('switches', {})
    if (not isinstance(switches, dict) or switches.keys() - RUNTIME_SWITCHES
            or any(type(value) is not bool for value in switches.values())):
        raise ValueError('Bluezone runtime switches must be allowlisted booleans')
    env = {name: str(int(enabled)) for name, enabled in switches.items()}
    if 'speculation' not in runtime:
        return [], env
    spec = runtime['speculation']
    if (not isinstance(spec, dict) or spec.keys() - {'mode', 'batch', 'lookup', 'exact'}
            or 'batch' not in spec or spec.get('mode') not in ('ngram-mod', 'ngram-cache', 'ngram-simple', 'ngram-map-k')):
        raise ValueError('Bluezone allows bounded self-speculation through the ngram modes')
    selected = configuration(**spec)
    return selected['argv'], dict(env, **selected['env'])


def _build_pin(source, binary, evidence):
    required = {'commit', 'tree', 'executable_sha256'}
    if (not isinstance(evidence, dict) or not required <= evidence.keys() <= required | {'runtime_libraries'}
            or not all(matches(lab_build.COMMIT, evidence[key]) for key in ('commit', 'tree'))
            or not matches(DIGEST, evidence['executable_sha256'])):
        raise ValueError('Bluezone build evidence must pin source commit, tree and executable SHA-256')
    git = lab_build._git
    if (git(source, 'rev-parse', '--show-toplevel') != str(source)
            or git(source, 'rev-parse', 'HEAD') != evidence['commit']
            or git(source, 'rev-parse', 'HEAD^{tree}') != evidence['tree']
            or git(source, '--no-optional-locks', 'status', '--porcelain', '--untracked-files=no')
            or lab_build.sha256_file(binary) != evidence['executable_sha256']):
        raise ValueError('Configured Bluezone source or executable differs from its build evidence')
    libraries = bluezone_runtime.library_manifest(binary)
    if evidence.get('runtime_libraries', libraries) != libraries:
        raise ValueError('Configured Bluezone runtime libraries differ from the build evidence')
    return dict(evidence, runtime_libraries=libraries)


@dataclass(frozen=True)
class Inputs:
    files: dict
    seed_source: Path
    seed_binary: Path
    identity: dict

    @property
    def seed(self):
        return {'id': 'bluezone-seed-' + self.identity['seed']['commit'][:12],
                'binary': self.seed_binary, 'runtime': self.identity['seed_runtime'],
                'executable_sha256': self.identity['seed']['executable_sha256'],
                'runtime_libraries': self.identity['seed']['runtime_libraries']}


def inputs():
    files = {
        'model': _path('FACTORY_BLUEZONE_MODEL'),
        'stock': _path('FACTORY_BLUEZONE_STOCK_BINARY', executable=True),
        'cuda': _path('FACTORY_BLUEZONE_CUDA_ROOT', directory=True),
    }
    verify_model(files['model'])
    nvcc = files['cuda'] / 'bin/nvcc'
    if not nvcc.is_file() or not os.access(nvcc, os.X_OK):
        raise ValueError('FACTORY_BLUEZONE_CUDA_ROOT must contain executable bin/nvcc')
    stock_source = _path('FACTORY_SOURCE_MIRROR_DIR', directory=True)
    seed_source = _path('FACTORY_BLUEZONE_SEED_SOURCE', directory=True)
    seed_binary = _path('FACTORY_BLUEZONE_SEED_BINARY', executable=True)
    evidence = _object(_path('FACTORY_BLUEZONE_BUILD_EVIDENCE'))
    if (evidence.keys() != {'schema', 'stock', 'seed', 'seed_runtime'}
            or evidence['schema'] != 'factory.bluezone-build-evidence/1'):
        raise ValueError('Expected factory.bluezone-build-evidence/1 with stock, seed and seed_runtime')
    try:
        stock = _build_pin(stock_source, files['stock'], evidence['stock'])
        seed = _build_pin(seed_source, seed_binary, evidence['seed'])
        if os.environ.get('FACTORY_BLUEZONE_ENGINE_REVISION') != stock['commit']:
            raise ValueError('FACTORY_BLUEZONE_ENGINE_REVISION must pin the certified stock commit')
        result = subprocess.run(
            ['git', '-C', str(seed_source), 'merge-base', '--is-ancestor', stock['commit'], seed['commit']],
            capture_output=True, timeout=30, check=False,
        )
        if result.returncode or seed['commit'] == stock['commit'] or seed['tree'] == stock['tree']:
            raise ValueError('The certified seed must contain source changes descended from certified stock')
    except subprocess.SubprocessError:
        raise ValueError('Unable to validate the configured Bluezone source lineage') from None
    runtime = evidence['seed_runtime']
    runtime_launch(runtime)
    if os.environ.get('FACTORY_BLUEZONE_SEED_RUNTIME'):
        if _object(_path('FACTORY_BLUEZONE_SEED_RUNTIME')) != runtime:
            raise ValueError('Configured Bluezone seed runtime differs from its build evidence')
    return Inputs(files, seed_source, seed_binary,
                  {'model': MODEL, 'stock': stock, 'seed': seed, 'seed_runtime': runtime,
                   'cuda_runtime_libraries': bluezone_runtime.cuda_library_manifest(files['cuda'])})


def _writable_directory(path):
    nearest = next((parent for parent in (path, *path.parents) if parent.exists()), None)
    return nearest is not None and nearest.is_dir() and os.access(nearest, os.W_OK | os.X_OK)


def preflight(root):
    """Validate local worker inputs and configuration before allocating a campaign."""
    from .agent_runtime import read_api_key, runtime_problems
    from .gui_wave_isolation import check_isolation
    from .lab_http import RemoteMailbox
    from .lab_mailbox import open_mailbox
    from .reviewer_preflight import preflight as check_reviewer
    from .intent_compiler import ontology_root

    for role in ('actor', 'planner', 'scheduler'):
        if problems := runtime_problems(role):
            raise ValueError('; '.join(problems))
    read_api_key('FACTORY_AGENT_API_KEY')
    check_reviewer()
    try:
        java, jar = tla_check.tools()
    except tla_check.TlaUnavailable as exc:
        raise ValueError(str(exc)) from None
    if not shutil.which(str(java)) or not os.access(jar, os.R_OK):
        raise ValueError('The configured Planner proof tools are unavailable')
    try:
        with ZipFile(jar) as archive:
            archive.getinfo('tlc2/TLC.class')
    except (BadZipFile, KeyError, OSError):
        raise ValueError('FACTORY_TLA2TOOLS must contain a TLC executable archive') from None
    if not shutil.which('bwrap') or not shutil.which('nvidia-smi'):
        raise ValueError('Bluezone requires bubblewrap and NVIDIA management tooling')
    _path('FACTORY_GPU_LOCK_DIR', directory=True)
    configured = Path(os.environ.get('FACTORY_CONTINUOUS_RUN_ROOT', '')).expanduser()
    if not configured.is_absolute() or configured.resolve() != root or not _writable_directory(root):
        raise ValueError('FACTORY_CONTINUOUS_RUN_ROOT must name the configured writable wave directory')
    mailbox = open_mailbox(home=root / 'factory-1')
    route = os.environ.get('FACTORY_LAB_ROUTE', 'auto')
    if route not in {'auto', 'mailbox'} or (route == 'auto' and not isinstance(mailbox, RemoteMailbox)):
        raise ValueError('Bluezone source custody requires a remote auto route or explicit mailbox route')
    if not isinstance(mailbox, RemoteMailbox) and not _writable_directory(mailbox.root):
        raise ValueError('The configured Lab mailbox directory must be writable')
    ontology = ontology_root()
    for relative in ('compiler/intent_compile.py', 'compiler/references/spark-pack-catalog.json',
                     'examples/specs/bluezone-sm89.target.yaml', 'examples/given/bluezone-sm89.yaml'):
        if not (ontology / relative).is_file():
            raise ValueError('The configured Bluezone ontology is incomplete')
    timeout = int(os.environ.get('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '28800'))
    if timeout <= 0:
        raise ValueError('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S must be positive')
    batches()
    staged = inputs()
    try:
        check_isolation()
    except (OSError, RuntimeError, subprocess.SubprocessError):
        raise ValueError('Bluezone could not start its required isolation sandbox') from None
    return staged


def _verified_seed_kernel_profile(fresh):
    raw = os.environ.get('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE', '').strip()
    if not raw:
        return None, None
    path = Path(raw).expanduser().resolve(strict=True)
    data = json.loads(path.read_text(encoding='utf-8'))
    if data.get('schema') != 'factory.kernel-profile/1':
        raise ValueError('FACTORY_BLUEZONE_SEED_KERNEL_PROFILE must use schema factory.kernel-profile/1')
    expected_sha = fresh.identity['seed']['executable_sha256']
    actual_sha = (data.get('provenance') or {}).get('executable_sha256')
    if actual_sha != expected_sha:
        raise ValueError(
            f'FACTORY_BLUEZONE_SEED_KERNEL_PROFILE executable_sha256 mismatch: {actual_sha} != {expected_sha}'
        )
    return data, lab_build.sha256_file(path)


def qualify(directory, fresh, gpus, vram_limit):
    """Collect stock and seed measurements before exposing either as Planner evidence."""
    from .gui_wave_lab import benchmark

    source = directory / 'seed-source'
    subprocess.run(['git', '-c', 'protocol.file.allow=always', 'clone', '--no-local', '--quiet', '--',
                    str(fresh.seed_source), str(source)],
                   check=True, timeout=120, capture_output=True)
    _build_pin(source, fresh.seed_binary, fresh.identity['seed'])
    qualification = directory / 'qualification'
    qualification.mkdir()
    rows = benchmark(qualification, fresh.files, gpus, [fresh.seed], vram_limit, fresh=fresh.identity)
    baseline, = [row for row in rows if row.get('role') == 'baseline']
    seed, = [row for row in rows if row['id'] == fresh.seed['id']]
    if not seed['parity']:
        raise ValueError('The configured Bluezone seed failed paired stock parity')
    receipts = {file.name: lab_build.sha256_file(file) for file in sorted((qualification / 'lab').glob('*.json'))}
    kernel_profile, kp_sha = _verified_seed_kernel_profile(fresh)
    if kp_sha:
        receipts['seed-kernel-profile.json'] = kp_sha
    os.environ['FACTORY_SOURCE_MIRROR_DIR'] = str(source)
    profile = {'schema': 'factory.bluezone-measured-profile/1', 'inputs': fresh.identity,
               'gpu_ids': list(gpus), 'stock': baseline, 'seed': seed, 'receipts': receipts}
    if kernel_profile is not None:
        profile['kernel_profile'] = kernel_profile
    return profile


def intent_input(batch_id, goal, identity, shape=SHAPE):
    # The compiler's native request supports exact stock provenance without
    # extending the structured task-input schema.
    return {'requirements_id': batch_id, 'description': goal, 'kind_hint': 'improve',
            'target': {'model': MODEL['id'], 'hardware': TARGET},
            'source': {'repository': SOURCE_REPOSITORY, 'revision': identity['seed']['commit']},
            'provenance': {'stock_revision': identity['stock']['commit']},
            'constraints': {'dimension_shape': dict(shape)}}


def verify_lineage(contract, identity):
    from .requirements import engine_info, provenance_info

    engine = engine_info(contract)
    provenance = provenance_info(contract)
    parent = provenance['parent'] or {}
    if (engine['repository'].removesuffix('.git') != SOURCE_REPOSITORY.removesuffix('.git')
            or engine['revision'] != identity['seed']['commit']
            or provenance['stock_revision'] != identity['stock']['commit']
            or parent.get('commit') != identity['seed']['commit']
            or parent.get('tree') != identity['seed']['tree']):
        raise ValueError('Compiled Intent changed the certified stock or seed lineage')


def verify_matrix(handoff, board, expected_inputs):
    from collections import Counter

    shape = parse_dimension_shape(handoff['dimension_shape'])
    if shape not in (SHAPE, SMOKE_SHAPE):
        raise ValueError('Unsupported retained Bluezone shape')
    matrix = Counter(cells_for(shape))
    count = len(matrix)
    def cell(row):
        return original_cell(row.get('cell'))

    deliveries = handoff['deliveries']
    results = [row for row in board['results'] if row.get('role') != 'baseline']
    expected = {row['combo_id']: cell(row) for row in deliveries}
    if (handoff.get('fresh_inputs') != expected_inputs
            or Counter(original_cell(value) for value in handoff.get('requested_cells', [])) != matrix
            or Counter(cell(row) for row in deliveries) != matrix
            or Counter(cell(row) for row in results) != matrix
            or len(expected) != count or {row['id']: cell(row) for row in results} != expected
            or len({row['source']['head_tree'] for row in deliveries}) != count
            or any(row['source']['base_commit'] != expected_inputs['seed']['commit'] for row in deliveries)):
        raise ValueError('Fresh Bluezone evidence does not cover all originally requested source cells')
    gpu_ids = set(handoff['gpu_ids'])
    stock = [row for row in board['results'] if row.get('role') == 'baseline']
    measured = [row for row in results if _measured_tiers(row, gpu_ids)]
    if (len(gpu_ids) != 2 or len(stock) != 1
            or stock[0].get('parity') is not True or stock[0].get('stage1_ok') is not True
            or stock[0].get('quant') != MODEL['quant'] or not _measured_tiers(stock[0], gpu_ids)
            or not measured
            or any(row.get('quant') != MODEL['quant']
                   or (row.get('status') != 'build_failed' and not _measured_tiers(row, gpu_ids))
                   for row in results)):
        raise ValueError('Fresh Bluezone evidence lacks paired measurements for the requested cells')


def _measured_tiers(row, gpu_ids):
    tiers = row.get('gpu_results') or {}
    needed = ('tier1', 'tier2') if row.get('stage1_ok') else ('tier1',)
    return all(
        {sample.get('gpu') for sample in tiers.get(tier, []) if 'error' not in sample} == gpu_ids
        and len(tiers.get(tier, [])) == len(gpu_ids)
        for tier in needed
    )
