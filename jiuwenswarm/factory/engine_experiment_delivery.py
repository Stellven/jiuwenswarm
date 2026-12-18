
"""Run a Manager-sealed engine experiment through the Bluezone Lab Agent."""
from __future__ import annotations

import json
import math
import os
from pathlib import Path
import shutil

from .lab_mailbox import REQUEST_ID
from .release import digest_of, safe_relative


EXTENSION = 'factory.engine-experiment'
PROFILE = 'bluezone-sm89'
WORKLOAD_CHECK = 'exact_greedy_tokens_text_stop'
SUMMARY = 'summary.json'
ATTACHMENTS = {
    'engine-experiment-response.json': 'response.json',
    'engine-experiment-measurement.json': 'measurement.json',
    'engine-experiment-samples.json': 'samples.json',
    'engine-experiment-build.json': 'build.json',
    'engine-experiment-vram.csv': 'vram.csv',
    'engine-experiment-log.txt': 'engine.log',
}
METRICS = {
    'tok_s': ('decode_tokens_per_second', 'tokens/s', 'mean'),
    'ttft_ms': ('client_ttft_ms', 'ms', 'mean'),
    'itl_p50_ms': ('inter_token_latency_p50_ms', 'ms', None),
    'itl_p95_ms': ('inter_token_latency_p95_ms', 'ms', None),
    'itl_p99_ms': ('inter_token_latency_p99_ms', 'ms', None),
    'peak_vram_mib': ('peak_vram_mib', 'MiB', 'max'),
}


def configure(package, profile):
    """Check the bounded job against operator policy and match its admitted release."""
    from . import engine_experiment as worker
    from .engine_experiment_lab import WORKLOAD_ID

    contract = package['contract']['document']
    extension = contract['extensions'][EXTENSION]
    config_name = os.environ.get('FACTORY_LAB_ENGINE_EXPERIMENT_CONFIG')
    if (profile != PROFILE or contract['target']['profile'] != PROFILE
            or os.environ.get('FACTORY_LAB_EXECUTION_MODE') != 'native_x86_64'
            or not config_name or not Path(config_name).is_absolute()):
        raise ValueError('Engine experiments require an explicitly configured native Bluezone worker')
    if (not isinstance(extension, dict) or set(extension) != {'request', 'executable_sha256'}
            or not isinstance(extension['request'], dict)
            or not worker.valid_digest(extension['executable_sha256'])):
        raise ValueError('Invalid engine experiment contract extension')
    request = extension['request']
    if worker.validate_request(request) is None:
        raise ValueError('Managed engine experiments require a pinned Scheduler wave')
    config_path = Path(config_name)
    if request['schema'] == worker.MATRIX_REQUEST_SCHEMA:
        from .managed_engine_experiment import worker_config
        manifest = worker.object_json(config_path.read_bytes())
        config_path = worker_config(manifest, request)
        if extension['executable_sha256'] != request['subject']['executable_sha256']:
            raise ValueError('Sealed executable differs from the reserved matrix subject')
    config = worker.load_config(config_path, request)
    worker.verify_matrix_reservation(config, request)
    lock_dir = os.environ.get('FACTORY_GPU_LOCK_DIR')
    cuda_library = os.environ.get('FACTORY_LAB_NATIVE_CUDA_LIBRARY_PATH')
    if (config['gpu_uuid'] != os.environ.get('FACTORY_LAB_NATIVE_GPU_DEVICE')
            or not lock_dir or Path(lock_dir).resolve() != Path(config['lock_dir'])
            or not cuda_library or Path(cuda_library).resolve() != (Path(config['cuda']) / 'lib64').resolve()):
        raise ValueError('Engine experiment GPU, CUDA runtime or shared lease differs from the worker enrollment')

    release = package.get('release') or {}
    document = release.get('document') or {}
    source = document.get('source') or {}
    bundle = source.get('bundle') or {}
    if (release.get('digest') != digest_of(document)
            or source.get('head_tree') != config['head_tree'] or bundle.get('sha256') != config['bundle_sha256']):
        raise ValueError('Engine experiment requires its pinned source release')
    assets = (document.get('workload') or {}).get('assets', [])
    by_digest = {row['sha256']: row['name'] for row in assets}
    if (len(assets) != 2 or by_digest.keys() != {config['workloads_sha256'], config['reference_sha256']}
            or len(set(by_digest.values())) != len(assets)):
        raise ValueError('Lab release must carry the exact pinned workloads and reference')
    paths = {
        'bundle': Path('source', safe_relative(bundle['name'])),
        'workloads': Path('workload', safe_relative(by_digest[config['workloads_sha256']])),
        'reference': Path('workload', safe_relative(by_digest[config['reference_sha256']])),
    }
    workloads = [row['id'] for row in contract['workload']['requests']]
    if (not workloads or len(workloads) != len(set(workloads))
            or any(not WORKLOAD_ID.fullmatch(name) for name in workloads)):
        raise ValueError('The Lab contract must name distinct, pinned workloads')
    return extension, config_path, config, workloads, paths


def report_fields(response, workloads):
    """Project observed values into the official Lab contract result and check rows."""
    report = json.loads(response['report_json'])
    if (report['workloads'].keys() != set(workloads) or report['parity_by_workload'].keys() != set(workloads)
            or type(report['stable']) is not bool):
        raise ValueError('Native measurements do not cover the Lab contract workloads')
    results, checks = [], []

    def add(test_id, key, value, request=None):
        if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
            raise ValueError(f'Invalid native measurement {key}')
        metric, unit, statistic = METRICS[key]
        row = dict(test_id=test_id, arm='candidate', metric=metric, unit=unit, value=value)
        if request is not None:
            row['request'] = request
        if statistic is not None:
            row['statistic'] = statistic
        results.append(row)

    def check(test_id, name, verdict, detail):
        if type(verdict) is not bool:
            raise ValueError(f'Invalid native check {name}')
        checks.append(dict(test_id=test_id, arm='candidate', check=name,
                           verdict='pass' if verdict else 'fail', detail=detail))

    add('aggregate', 'tok_s', report['tok_s'])
    add('aggregate', 'peak_vram_mib', report['peak_vram_mib'])
    for workload in workloads:
        values = report['workloads'][workload]
        for key in ('tok_s', 'ttft_ms', 'itl_p50_ms', 'itl_p95_ms', 'itl_p99_ms'):
            add('workloads', key, values[key], request=workload)
        check(f'{WORKLOAD_CHECK}.{workload}', WORKLOAD_CHECK, report['parity_by_workload'][workload],
              f'Exact tokens, decoded text, stop reason and prompt token count against the pinned reference ({workload}).')
    check('stable', 'stable', report['stable'], 'Exact repeated candidate outputs across the pinned workload panel.')

    correct = report['stable'] and all(report['parity_by_workload'].values())
    verdict = 'passed' if correct else 'failed'
    summary = f"Native run completed at {report['tok_s']:.2f} tokens/s. Output checks {verdict}."
    setup = f"Native Bluezone CUDA worker used {report['gpu_uuid']} and the pinned reference and workload assets."
    link = dict(job_id=response['request']['job_id'], report_sha256=response['report_sha256'],
                executable_sha256=response['build']['executable_sha256'])
    if 'matrix' in response['request']:
        link.update(matrix=response['request']['matrix'], subject=response['request']['subject'])
    return dict(outcome='completed', summary=summary, results=results, checks=checks,
                setup=dict(profile=PROFILE, runner='engine_experiment_lab'),
                sections=dict(setup=setup, results=summary, deviations='No deviations from the sealed workload panel.',
                              engine_experiment=json.dumps(link, sort_keys=True, separators=(',', ':'))),
                limits=['Throughput and latency describe the pinned greedy workload panel.',
                        'Peak VRAM is device memory sampled during the exclusive GPU lease.'])


def measurement_summary(response):
    report = json.loads(response['report_json'])
    stream = report.get('timing') == 'client_stream'
    def semantics(term, unit, source, boundary, memory_pool=None):
        return dict(unified_term=term, unit=unit, timing_source=source, boundary=boundary,
                    memory_pool=memory_pool)
    metric_sources = {
        'decode_tokens_per_second': semantics('decode_rate', 'tokens/s',
            'client_stream_token_arrival' if stream else 'server_timings.predicted_per_second',
            'client_first_to_last_output_token' if stream else 'server_decode_after_first_token'),
        'client_ttft_ms': semantics('ttft', 'ms', 'client_stream_first_token',
                                    'client_request_to_first_token'),
        'peak_vram_mib': semantics('peak_memory', 'MiB',
                                  'nvidia-smi.memory.used', 'exclusive_gpu_measurement_lease', 'gpu'),
    }
    for p in (50, 95, 99):
        metric_sources[f'inter_token_latency_p{p}_ms'] = semantics(
            'inter_token_latency', 'ms', 'client_stream_token_arrival', 'consecutive_output_token_deliveries')
    return {
        'measurement_semantics': metric_sources,
        'execution': {
            **response['delivery'], 'execution_mode': 'native_x86_64',
            'job_id': response['request']['job_id'], 'subject': response['request']['subject'],
            'matrix': response['request']['matrix'], 'measurement_sha256': response['report_sha256'],
            'samples_sha256': report['samples_sha256'], 'workloads_sha256': report['workloads_sha256'],
            'reference_sha256': report['reference_sha256'], 'gpu_uuid': report['gpu_uuid'],
        },
        'live': {'decode_tokens_per_second': report['tok_s'], 'parity': report['parity'], 'stable': report['stable']},
    }


def run(package, request_id, output, profile):
    """Execute from admitted inputs and stage the original, digest-bound evidence."""
    from . import engine_experiment as worker
    from .engine_experiment_lab import measure
    from .contract import atomic_json

    extension, config_path, config, workloads, paths = configure(package, profile)
    if not REQUEST_ID.fullmatch(request_id):
        raise ValueError('Invalid native Lab request ID')
    delivery = dict(request_id=request_id, package_id=package['package_id'],
                    release_digest=package['release']['digest'])
    receipt = worker.object_json(Path(os.environ['FACTORY_LAB_ADMISSION']).read_bytes())
    sealed = worker.object_json(Path(os.environ['FACTORY_LAB_RELEASE']).read_bytes())
    if (any(receipt.get(key) != value for key, value in delivery.items()) or receipt.get('decision') != 'admitted'
            or receipt.get('profile') != PROFILE or receipt.get('contract_sha256') != package['contract']['sha256']
            or sealed != package['release']):
        raise ValueError('The native Lab experiment lacks its exact release admission')

    inputs = Path(os.environ['FACTORY_LAB_INPUTS']).resolve(strict=True)
    admitted_paths = {key: (inputs / path).resolve(strict=True) for key, path in paths.items()}
    if any(not path.is_relative_to(inputs) for path in admitted_paths.values()):
        raise ValueError('An admitted engine input escaped the Lab release directory')
    worker.verify_inputs({**config, **admitted_paths}, ('workloads',))
    panel = json.loads(admitted_paths['workloads'].read_bytes())
    if not isinstance(panel, list) or {row['id'] for row in panel} != set(workloads):
        raise ValueError('Pinned workload bytes differ from the Lab contract workload IDs')
    request = extension['request']
    response = worker.execute(request, config_path, measure, delivery=delivery, admitted_inputs=admitted_paths,
                              executable_sha256=extension['executable_sha256'])
    report = report_fields(response, workloads)
    original = Path(config['root']) / 'jobs' / 'managed' / request['job_id']
    files = output / 'files'
    files.mkdir(parents=True, exist_ok=True)
    for name, filename in ATTACHMENTS.items():
        shutil.copyfile(original / filename, files / name)
    report['files'] = [{'name': 'engine-experiment-vram.csv', 'media_type': 'text/csv'}]
    if 'matrix' in request:
        atomic_json(files / SUMMARY, measurement_summary(response))
    atomic_json(output / 'report.json', report)
