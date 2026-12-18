"""Execute one queued RSI engine experiment on an operator-configured Factory Lab."""
import argparse
from contextlib import contextmanager, redirect_stdout
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from . import scheduler
from .bluezone_runtime import verify_libraries
from .engine_cuda_op_probe import validate_enrollment
from .execution_binding import file_digest
from .gui_wave_isolation import GPU_UUID, lab_python
from .lab_lifecycle import atomic_json
from .release import digest_of


REQUEST_SCHEMA = 'rsi.engine-experiment/1'
WAVE_REQUEST_SCHEMA = 'rsi.engine-experiment/2'
MATRIX_REQUEST_SCHEMA = 'rsi.engine-experiment/3'
MATRIX_SUBJECT_FIELDS = {'head_tree', 'build_key', 'executable_sha256', 'model_sha256'}
MATRIX_SELECTION_FIELDS = {'wave', 'decision_sha256', 'candidate_id', 'candidate_sha256', 'choices'}
RESPONSE_SCHEMA = 'factory.engine-experiment/1'
SHA256 = re.compile(r'[a-f0-9]{64}')
TREE = re.compile(r'[a-f0-9]{40}(?:[a-f0-9]{24})?')
SWITCH = re.compile(r'LLAMA_[A-Z0-9_]+')
REQUEST_FIELDS = {
    'schema', 'job_id', 'case_id', 'factory_id', 'proposal_sha256', 'parent_report_sha256',
    'config_sha256', 'recipe',
}
INPUTS = ('bundle', 'model', 'workloads', 'reference')
DIRECTORIES = ('root', 'cache', 'cuda', 'lock_dir')
BUILD_FIELDS = ('head_tree', 'executable_sha256', 'build_key')
REQUEST_LIMIT = 64 * 1024


def compact_json(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':'))


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON field {key}')
        result[key] = value
    return result


def object_json(raw):
    value = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
    if not isinstance(value, dict):
        raise ValueError('An engine experiment document must be a JSON object')
    return value


def valid_digest(value, pattern=SHA256):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def bounded_int(value, least, most=None):
    return type(value) is int and value >= least and (most is None or value <= most)


def validate_request(request):
    schema = request.get('schema')
    extra_fields = {
        REQUEST_SCHEMA: set(),
        WAVE_REQUEST_SCHEMA: {'cross_run_decision'},
        MATRIX_REQUEST_SCHEMA: {'subject', 'matrix'},
    }
    if schema not in extra_fields or request.keys() != REQUEST_FIELDS | extra_fields[schema]:
        raise ValueError('Invalid engine experiment request schema or fields')
    for key in ('job_id', 'case_id', 'proposal_sha256', 'parent_report_sha256', 'config_sha256'):
        if not valid_digest(request[key]):
            raise ValueError(f'Invalid request {key}')
    if not isinstance(request['factory_id'], str) or not request['factory_id'].strip():
        raise ValueError('Invalid request factory_id')
    if schema == REQUEST_SCHEMA:
        scheduler.engine_recipe_choices(request['recipe'])
        return None
    binding = (matrix_binding(request) if schema == MATRIX_REQUEST_SCHEMA
               else scheduler.engine_experiment_admission_binding(request))
    if digest_of({key: value for key, value in request.items() if key != 'job_id'}) != request['job_id']:
        raise ValueError('Engine experiment job ID must bind the exact request')
    return binding


def matrix_binding(request):
    subject, selection = request['subject'], request['matrix']
    if (not isinstance(subject, dict) or subject.keys() != MATRIX_SUBJECT_FIELDS
            or any(not valid_digest(value, TREE if key == 'head_tree' else SHA256)
                   for key, value in subject.items())):
        raise ValueError('Matrix subject must pin source tree, build, executable and weight pack')
    if (not isinstance(selection, dict) or selection.keys() != MATRIX_SELECTION_FIELDS
            or not bounded_int(selection['wave'], 1, 2**53 - 1)
            or any(not valid_digest(selection[key]) for key in ('decision_sha256', 'candidate_sha256'))
            or not isinstance(selection['candidate_id'], str) or not 1 <= len(selection['candidate_id']) <= 256
            or not isinstance(selection['choices'], dict) or not selection['choices']
            or any(not isinstance(name, str) or not name or not isinstance(option, str) or not option
                   for name, option in selection['choices'].items())):
        raise ValueError('Matrix request must identify the reserved Scheduler row')
    scheduler.engine_recipe_choices(request['recipe'])
    return {'job_id': request['job_id'], 'wave': selection['wave'], 'recipe': request['recipe'],
            'parent_report_sha256': request['parent_report_sha256'],
            'matrix': selection, 'subject': subject}


def verify_matrix_reservation(config, request):
    if request['schema'] == MATRIX_REQUEST_SCHEMA:
        reservation = Path(config['root']) / 'matrix-reservations' / (request['job_id'] + '.json')
        if object_json(reservation.read_bytes()) != request:
            raise ValueError('Matrix request does not match the retained Scheduler reservation')


def load_config(path, request):
    raw = path.read_bytes()
    if sha256(raw) != request['config_sha256']:
        raise ValueError('Operator configuration does not match the queued request pin')
    config = object_json(raw)
    for key in ('factory_id', 'case_id'):
        if key in config and config[key] != request[key]:
            raise ValueError(f'Operator configuration does not authorize request {key}')
    for key in (*DIRECTORIES, *INPUTS):
        value = config.get(key)
        if not isinstance(value, str) or not Path(value).is_absolute():
            raise ValueError(f'Operator configuration {key} must be an absolute path')
        config[key] = str(Path(value).resolve())
    for key in INPUTS:
        if not valid_digest(config.get(f'{key}_sha256')):
            raise ValueError(f'Operator configuration must pin {key} by SHA-256')
    if not valid_digest(config.get('head_tree'), TREE):
        raise ValueError('Operator configuration must pin the Git source tree')
    if request.get('schema') == MATRIX_REQUEST_SCHEMA:
        for key in ('head_tree', 'model_sha256'):
            if config[key] != request['subject'][key]:
                raise ValueError(f'Worker enrollment differs from the Scheduler {key}')
        if not valid_digest(config.get('prebuilt_sha256')):
            raise ValueError('Matrix enrollment requires an immutable prebuilt receipt')
    source = request.get('cross_run_decision', {}).get('source')
    if source:
        receipt = object_json((path.parent / 'source-candidate.json').read_bytes())
        if (source['head_tree'] != config['head_tree'] or source['bundle_sha256'] != config['bundle_sha256']
                or receipt.get('config_sha256') != request['config_sha256']
                or receipt.get('schema') != 'factory.engine-source-candidate/1'
                or any(value != receipt.get(key) for key, value in source.items())):
            raise ValueError('Source decision does not match the sealed Factory candidate')
    uuid = config.get('gpu_uuid')
    if not valid_digest(uuid, GPU_UUID):
        raise ValueError('Operator configuration must name an NVIDIA GPU UUID')
    if not bounded_int(config.get('gpu_index'), 0) or not bounded_int(config.get('reference_index'), 0):
        raise ValueError('Operator configuration GPU and reference indexes must be nonnegative integers')
    if not bounded_int(config.get('repeats'), 2):
        raise ValueError('Operator configuration must request at least two measurement repeats')
    if 'first_seen' in config and (type(config['first_seen']) is not bool or config.get('timing') != 'client_stream'):
        raise ValueError('First-seen measurement requires client stream timing and a boolean setting')
    if 'instrumentation' in config:
        probe = config['instrumentation']
        if (not isinstance(probe, dict) or set(probe) != {'schema', 'sampler_sha256'}
                or probe['schema'] != 'ai4r-cpu-samples-v1' or not valid_digest(probe['sampler_sha256'])):
            raise ValueError('Instrumentation requires the pinned Factory CPU sampler')
    if 'cuda_op_probe' in config:
        validate_enrollment(config['cuda_op_probe'])
    switches = config.get('switches')
    if not isinstance(switches, dict) or any(
        not SWITCH.fullmatch(key) or not isinstance(value, str) or '\0' in value
        for key, value in switches.items()
    ):
        raise ValueError('Operator configuration switches must contain LLAMA_* string values')
    root, cache = (Path(config[key]) for key in ('root', 'cache'))
    jobs = root / 'jobs'
    if cache.is_relative_to(jobs) or jobs.is_relative_to(cache):
        raise ValueError('Build cache must be separate from the job receipt directory')
    for path in (Path(config[key]) for key in (*INPUTS, 'cuda', 'lock_dir')):
        if (path.is_relative_to(cache) or cache.is_relative_to(path)
                or path.is_relative_to(jobs) or jobs.is_relative_to(path)):
            raise ValueError('Build or receipt storage overlaps a Lab input or GPU lock directory')
    return config


def private_directory(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Engine experiment storage requires an owner-only directory')


@contextmanager
def lock(path):
    fd = os.open(path, os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_RDWR, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError('Engine experiment lock requires an owner-only regular file')
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def verify_inputs(config, names):
    for name in names:
        path = Path(config[name])
        if not path.is_file() or file_digest(path) != config[f'{name}_sha256']:
            raise ValueError(f'Configured {name} does not match its SHA-256 pin')


def verify_build(build, config, cache):
    if (not isinstance(build, dict) or build.get('status') != 'succeeded' or build.get('image_built') is not False
            or build.get('head_tree') != config['head_tree']
            or any(not valid_digest(build.get(key)) for key in ('executable_sha256', 'build_key'))
            or not isinstance(build.get('app'), str) or not isinstance(build.get('runtime_libraries'), dict)):
        raise ValueError('Native Factory build did not produce a pinned local executable receipt')
    app = Path(build['app'])
    binary = (app / 'llama-server').resolve(strict=True)
    if app != app.resolve(strict=True) or not app.is_relative_to(cache) or binary.parent != app:
        raise ValueError('Native Factory build executable escaped the private cache')
    if not binary.is_file() or not os.access(binary, os.X_OK) or file_digest(binary) != build['executable_sha256']:
        raise ValueError('Native Factory build executable differs from its receipt')
    verify_libraries(binary, build['runtime_libraries'])


def pinned_build(config, cache):
    path = cache / 'pinned-build.json'
    raw = path.read_bytes()
    if sha256(raw) != config['prebuilt_sha256']:
        raise ValueError('Changed pinned runtime build receipt')
    build = object_json(raw)
    verify_build(build, config, cache)
    return build


def build_once(config, directory, cache):
    path = directory / 'build.json'
    with lock(cache / '.engine-experiment-build.lock'):
        if 'prebuilt_sha256' in config:
            build = pinned_build(config, cache)
            if path.exists() and file_digest(path) != config['prebuilt_sha256']:
                raise ValueError('Job build receipt differs from the enrolled runtime')
            if not path.exists():
                atomic_json(path, build)
            return build, file_digest(path)
        if path.exists():
            build = object_json(path.read_bytes())
            verify_build(build, config, cache)
            return build, file_digest(path)
        bundle, cuda = (Path(config[key]) for key in ('bundle', 'cuda'))
        build = lab_python(
            'jiuwenswarm.factory.gui_wave_lab', ('build', bundle, cache, cuda, 'fresh'),
            readonly=(bundle, cuda), writable=(cache,), timeout=5400,
        )
        verify_inputs(config, ('bundle',))
        verify_build(build, config, cache)
        atomic_json(path, build)
        return build, file_digest(path)


def scheduler_admission(jobs, request, binding):
    # Keep one immutable admission per case wave, even when two different jobs race.
    admissions = jobs / '.scheduler'
    private_directory(admissions)
    key = digest_of([request['factory_id'], request['case_id'], binding['wave']])
    path = admissions / f'{key}.json'
    with lock(admissions / f'{key}.lock'):
        if path.exists():
            ack = object_json(path.read_bytes())
            if ack != binding:
                raise ValueError('Engine experiment wave is already bound to a different Scheduler admission')
        else:
            ack = (binding if request['schema'] == MATRIX_REQUEST_SCHEMA
                   else scheduler.admit_engine_experiment(request))
            atomic_json(path, ack)
    return ack


def read_response(path, directory, request, ack, gpu_uuid, *, delivery=None, executable_sha256=None):
    response = object_json(path.read_bytes())
    report = response.get('report_json')
    receipt = directory / 'build.json'
    build = object_json(receipt.read_bytes())
    if (response.get('schema') != RESPONSE_SCHEMA or response.get('request') != request
            or response.get('scheduler') != ack or response.get('delivery') != delivery
            or response.get('build') != {key: build.get(key) for key in BUILD_FIELDS}
            or response.get('build_receipt_sha256') != file_digest(receipt)
            or not isinstance(report, str) or sha256(report.encode('utf-8')) != response.get('report_sha256')):
        raise ValueError('Persisted experiment response does not match its request, build, and report')
    if object_json(report.encode('utf-8')).get('gpu_uuid') != gpu_uuid and ack is not None:
        raise ValueError('Persisted experiment report does not match the pinned GPU')
    if executable_sha256 is not None and build['executable_sha256'] != executable_sha256:
        raise ValueError('Persisted experiment executable differs from the Lab contract')
    if request['schema'] == MATRIX_REQUEST_SCHEMA:
        verify_matrix_result(request, build, object_json(report.encode('utf-8')))
    return response


def verify_matrix_result(request, build, report=None):
    subject = request['subject']
    if any(build.get(key) != subject[key] for key in BUILD_FIELDS):
        raise ValueError('Worker build differs from the reserved matrix subject')
    if report is not None and report.get('model_sha256') != subject['model_sha256']:
        raise ValueError('Worker measured a different pack than the reserved matrix subject')


def execute(request, config_path, measure, *, delivery=None, admitted_inputs=None, executable_sha256=None):
    binding = validate_request(request)
    if request['schema'] == MATRIX_REQUEST_SCHEMA and delivery is None:
        raise ValueError('Matrix jobs require the reservations and reports of a native Lab delivery')
    config = load_config(config_path, request)
    verify_matrix_reservation(config, request)
    if delivery is not None:
        if binding is None or set(admitted_inputs or ()) != {'bundle', 'workloads', 'reference'}:
            raise ValueError('Managed experiments require Scheduler admission and sealed release inputs')
        config.update({key: str(path) for key, path in admitted_inputs.items()})
    root, cache = (Path(config[key]) for key in ('root', 'cache'))
    jobs = root / 'jobs'
    storage = jobs / 'managed' if delivery is not None else jobs
    directory = storage / request['job_id']
    for path in (root, jobs, directory) if storage == jobs else (root, jobs, storage, directory):
        private_directory(path)
    with lock(directory / 'lock'):
        admitted = directory / 'request.json'
        if admitted.exists():
            if object_json(admitted.read_bytes()) != request:
                raise ValueError('Experiment job ID is already bound to a different request')
        else:
            atomic_json(admitted, request)
        if delivery is not None:
            path = directory / 'delivery.json'
            if path.exists():
                if object_json(path.read_bytes()) != delivery:
                    raise ValueError('Experiment job ID is already bound to another Lab delivery')
            else:
                atomic_json(path, delivery)
        ack = scheduler_admission(jobs, request, binding) if binding is not None else None
        completed = directory / 'response.json'
        if completed.exists():
            return read_response(completed, directory, request, ack, config['gpu_uuid'],
                                 delivery=delivery, executable_sha256=executable_sha256)
        private_directory(cache)
        verify_inputs(config, INPUTS)
        build, receipt_sha256 = build_once(config, directory, cache)
        if executable_sha256 is not None and build['executable_sha256'] != executable_sha256:
            raise ValueError('Native Factory build executable differs from the Lab contract')
        if request['schema'] == MATRIX_REQUEST_SCHEMA:
            verify_matrix_result(request, build)
        recipe = request['recipe'] if ack is None else ack['recipe']
        report = measure(build, config, recipe, directory)
        if not isinstance(report, dict):
            raise ValueError('Factory Lab did not produce a measurement report object')
        if ack is not None and report.get('gpu_uuid') != config['gpu_uuid']:
            raise ValueError('Factory Lab measurement does not match the pinned GPU')
        if request['schema'] == MATRIX_REQUEST_SCHEMA:
            verify_matrix_result(request, build, report)
        verify_inputs(config, ('model', 'workloads', 'reference'))
        verify_build(build, config, cache)
        report_json = compact_json(report)
        result = {
            'schema': RESPONSE_SCHEMA,
            'request': request,
            'build': {key: build[key] for key in BUILD_FIELDS},
            'build_receipt_sha256': receipt_sha256,
            'report_json': report_json,
            'report_sha256': sha256(report_json.encode('utf-8')),
        }
        if ack is not None:
            result['scheduler'] = ack
        if delivery is not None:
            result['delivery'] = delivery
        atomic_json(completed, result)
        return result


def main(argv=None):
    from .engine_experiment_lab import GpuBusyError, measure

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', required=True, type=Path, help='operator configuration pinned by the request')
    args = parser.parse_args(argv)
    try:
        raw = sys.stdin.buffer.read(REQUEST_LIMIT + 1)
        if len(raw) > REQUEST_LIMIT:
            raise ValueError('Engine experiment request exceeds the maximum size')
        with redirect_stdout(sys.stderr):
            result = execute(object_json(raw), args.config, measure)
        sys.stdout.buffer.write(compact_json(result).encode('utf-8') + b'\n')
    except GpuBusyError as error:
        print(f'Engine experiment deferred: {error}', file=sys.stderr)
        return os.EX_TEMPFAIL
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        print(f'Engine experiment failed: {error}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
