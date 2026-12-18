"""Submit an enrolled engine experiment through the native Lab Manager."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from . import engine_experiment as engine
from .engine_experiment_delivery import (
    ATTACHMENTS, EXTENSION, METRICS, PROFILE, SUMMARY, WORKLOAD_CHECK, measurement_summary, report_fields,
)
from .lab_build import MEDIA_TYPE
from .lab_manager import read_report_file
from .release import canonical
from .store import Store


RESPONSE = 'engine-experiment-response.json'
BUILD = 'engine-experiment-build.json'
MEASUREMENT = 'engine-experiment-measurement.json'
SAMPLES = 'engine-experiment-samples.json'
FILES = {
    name: {'json': 'application/json', 'csv': 'text/csv', 'txt': 'text/plain'}[name.rsplit('.', 1)[1]]
    for name in ATTACHMENTS
}
WORKLOAD_METRICS = [metric for key, (metric, _, _) in METRICS.items() if key != 'peak_vram_mib']
AGGREGATE_METRICS = ['decode_tokens_per_second', 'peak_vram_mib']
WORKLOAD_ID = re.compile(r'[a-z0-9][a-z0-9_-]{0,63}')
ATTACHMENT_LIMIT = 16 * 1024 * 1024


def enrollment(settings, request):
    """Resolve private operator inputs from trusted Manager configuration."""
    if not settings or request.get('schema') not in {engine.WAVE_REQUEST_SCHEMA, engine.MATRIX_REQUEST_SCHEMA}:
        raise ValueError('The Manager has no enrollment for this Scheduler experiment')
    engine.validate_request(request)
    matrix = request['schema'] == engine.MATRIX_REQUEST_SCHEMA
    executable = request['subject']['executable_sha256'] if matrix else settings.get('executable_sha256')
    if not engine.valid_digest(executable) or not settings.get('target_id'):
        raise ValueError('The Manager enrollment must pin the executable and target')
    path = worker_config(settings, request)
    config = engine.load_config(path, request)
    engine.verify_matrix_reservation(config, request)
    if not config.get('factory_id') or not config.get('case_id'):
        raise ValueError('The managed worker configuration must pin the Factory and case')
    return config, executable


def worker_config(settings, request):
    if request['schema'] == engine.MATRIX_REQUEST_SCHEMA:
        entries = settings.get('worker_configs')
        path = entries.get(request['config_sha256']) if isinstance(entries, dict) else None
    else:
        path = settings.get('worker_config')
    if not isinstance(path, str) or not Path(path).is_absolute():
        raise ValueError('No absolute worker configuration is enrolled for this request')
    return Path(path).resolve(strict=True)


def declared_workloads(config):
    engine.verify_inputs(config, ('workloads',))
    rows = json.loads(Path(config['workloads']).read_bytes())
    if not isinstance(rows, list) or not 1 <= len(rows) <= 30:
        raise ValueError('Managed experiments require 1–30 pinned workloads')
    names = [row['id'] for row in rows]
    if (any(not isinstance(name, str) or not WORKLOAD_ID.fullmatch(name) or len(name) + len(WORKLOAD_CHECK) + 1 > 128
            for name in names) or len(set(names)) != len(names)):
        raise ValueError('Invalid or duplicate managed workload id')
    return [{'id': row['id'], 'params': {'n_predict': row['n_predict']}} for row in rows]


def pin_contract(document, request, executable, config):
    workloads = declared_workloads(config)
    document['subject']['engine'] = {'name': 'llama.cpp', 'revision': config['head_tree']}
    document['workload'] = {'tool': EXTENSION, 'argv': ['--execute'], 'requests': workloads}
    document['measurement'] = {
        'primary': 'decode_tokens_per_second',
        'metrics': {metric: {'unit': unit, 'better': 'higher' if key == 'tok_s' else 'lower',
                             'how': metric.replace('_', ' ')}
                    for key, (metric, unit, _) in METRICS.items()},
        'protocol': {'repeats': config['repeats'], 'order': 'sequential'},
    }
    document['arms'].append({'id': 'reference', 'role': 'reference',
                             'summary': 'Previously measured archived greedy outputs.'})
    document['correctness'] = {
        'equivalence': 'bit_exact_tokens',
        'reference': {'arm': 'reference'},
        'checks': [
            {'id': WORKLOAD_CHECK, 'does': 'Greedy token IDs, generated text, stop reason, and prompt token count match the archived response.',
             'applies_to': ['candidate']},
            {'id': 'stable', 'does': 'Independent repetitions produce identical output.', 'applies_to': ['candidate']},
        ],
    }
    document['extensions'][EXTENSION] = {'request': request, 'executable_sha256': executable}


def pin_task(task, config, request):
    workload_ids = [item['id'] for item in declared_workloads(config)]
    task['tests'] = [
        {'id': 'aggregate', 'does': 'Measure mean workload throughput and sampled peak GPU memory.',
         'arms': ['candidate'], 'measure': AGGREGATE_METRICS},
        {'id': 'workloads', 'does': 'Measure throughput and streamed token latency per workload.',
         'arms': ['candidate'], 'requests': workload_ids, 'measure': WORKLOAD_METRICS},
        *[{'id': f'{WORKLOAD_CHECK}.{name}', 'does': f'Compare all measured outputs for {name} to the pinned reference.',
           'arms': ['candidate'], 'requests': [name], 'check': WORKLOAD_CHECK}
          for name in workload_ids],
        {'id': 'stable', 'does': 'Verify output stability across repetitions.', 'arms': ['candidate'], 'check': 'stable'},
    ]
    files = FILES | ({SUMMARY: 'application/json'} if request['schema'] == engine.MATRIX_REQUEST_SCHEMA else {})
    task['deliverables'].update(raw_samples=False, files=[
        {'name': name, 'media_type': media} for name, media in files.items()
    ])


def seal_subject(manager, task_id, config, executable, contract_id):
    bundle = Path(config['bundle'])
    source = manager.store.put_artifact(task_id, 'engine-experiment-source', bundle, MEDIA_TYPE, None,
                                       expected=(config['bundle_sha256'], bundle.stat().st_size))
    release = manager.release(task_id, source_artifact=source['artifact_id'], contract_id=contract_id,
                              workload=[Path(config[name]) for name in ('workloads', 'reference')])
    document = release['document']
    if (document['source']['head_tree'] != config['head_tree']
            or {asset['sha256'] for asset in document['workload']['assets']} !=
               {config[f'{name}_sha256'] for name in ('workloads', 'reference')}):
        raise ValueError('The sealed engine source or workloads differ from the enrollment')
    subject = {'kind': 'source', 'identity': {
        'artifact_id': source['artifact_id'], 'sha256': source['sha256'],
        'base_commit': document['source']['base_commit'], 'head_tree': document['source']['head_tree'],
        'engine_id': executable, 'executable_sha256': executable,
    }}
    return subject, release['release_digest']


def checked_response(body, package, read_attachment):
    """Corroborate every published measurement against the native worker evidence."""
    contract = package['contract']['document']
    pin = contract['extensions'][EXTENSION]
    request = pin['request']
    response = engine.object_json(read_attachment(RESPONSE, ATTACHMENT_LIMIT))
    build_bytes = read_attachment(BUILD, ATTACHMENT_LIMIT)
    build = engine.object_json(build_bytes)
    report_bytes = response['report_json'].encode('utf-8')
    report = engine.object_json(report_bytes)
    measure = engine.object_json(read_attachment(MEASUREMENT, ATTACHMENT_LIMIT))
    delivery = {'request_id': body['request_id'], 'package_id': package['package_id'],
                'release_digest': package['release']['digest']}
    if (response['schema'] != engine.RESPONSE_SCHEMA or response['delivery'] != delivery
            or canonical(response['request']) != canonical(request)
            or canonical(response['scheduler']) != canonical(engine.validate_request(request))
            or response['report_sha256'] != engine.sha256(report_bytes)
            or response['build_receipt_sha256'] != engine.sha256(build_bytes)
            or build.get('status') != 'succeeded' or build.get('image_built') is not False
            or response['build'] != {field: build[field] for field in engine.BUILD_FIELDS}
            or build['executable_sha256'] != pin['executable_sha256']
            or build['head_tree'] != package['release']['document']['source']['head_tree']
            or measure['executable_sha256'] != pin['executable_sha256']
            or any(canonical(measure[key]) != canonical(value) for key, value in report.items())):
        raise ValueError('Lab evidence does not bind the Scheduler request, build and measurement')
    files = {file['name']: file for file in body['files']}
    if request['schema'] == engine.MATRIX_REQUEST_SCHEMA:
        engine.verify_matrix_result(request, build, report)
        if engine.object_json(read_attachment(SUMMARY, ATTACHMENT_LIMIT)) != measurement_summary(response):
            raise ValueError('Lab summary differs from the digest-bound native measurement')
        release_assets = {item['sha256'] for item in package['release']['document']['workload']['assets']}
        if {report['workloads_sha256'], report['reference_sha256']} != release_assets:
            raise ValueError('Worker report used different workload and reference inputs than the sealed release')
    if files[SAMPLES]['sha256'] != report['samples_sha256']:
        raise ValueError('Lab samples do not match the measured report')
    workloads = [row['id'] for row in contract['workload']['requests']]
    projected = report_fields(response, workloads)
    for field in ('results', 'checks'):
        if canonical(body[field]) != canonical(projected[field]):
            raise ValueError(f'Official Lab {field} differ from native worker evidence')
    if json.loads(body['sections']['engine_experiment']) != json.loads(projected['sections']['engine_experiment']):
        raise ValueError('Official Lab report lineage differs from native worker evidence')
    return response


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # A Bearer credential must stay with the private Manager endpoint.
        return None


def submit(request, config_path, manager_path, base, timeout):
    parts = urlsplit(base)
    if (parts.scheme != 'http' or parts.hostname not in {'127.0.0.1', '::1'}
            or parts.username or parts.password or parts.path not in {'', '/'} or parts.query or parts.fragment):
        raise ValueError('The managed experiment requires a private loopback Manager URL')
    cfg = engine.object_json(manager_path.read_bytes())
    settings = cfg['engine_experiment']
    config, executable = enrollment(settings, request)
    if config_path is not None and worker_config(settings, request) != config_path.resolve(strict=True):
        raise ValueError('The Manager and client name different worker configurations')
    home = Path(cfg['factory_home']).expanduser().resolve(strict=True)
    if not home.is_relative_to(Path(config['root'])):
        raise ValueError('Managed Factory custody must live inside the private experiment root')
    token = Path(cfg['factory_token_file']).expanduser().read_text().strip()
    if not token:
        raise ValueError('Manager Factory token is empty')
    http = build_opener(ProxyHandler({}), NoRedirect())

    def call(path, payload=None):
        req = Request(base.rstrip('/') + path, headers={'Authorization': 'Bearer ' + token,
                      'Content-Type': 'application/json'},
                      data=json.dumps(payload).encode() if payload is not None else None)
        with http.open(req, timeout=30) as stream:
            return engine.object_json(stream.read(ATTACHMENT_LIMIT + 1))

    run = call('/v1/experiments', {'engine_experiment': request, 'wait': False})
    limit = time.monotonic() + timeout
    while run['state'] not in {'reported', 'failed', 'rejected', 'cancelled'}:
        if time.monotonic() >= limit:
            raise TimeoutError('Managed Lab request is still pending; retry with the same job')
        time.sleep(2)
        run = call('/v1/runs/' + run['run_id'])
    if run['state'] != 'reported' or run.get('report_valid') is not True or run['outcome'] != 'completed':
        raise ValueError('Managed Lab request did not return a valid completed report: ' +
                         str(run.get('error') or run.get('summary') or run['state']))
    task, request_id = run['task_id'], run['request_id']
    with Store(home) as store:
        observation = store.read(task, request_id + ':report')['values']
        record = store.artifact_bytes(task, request_id + ':report.json')
        package = engine.object_json(store.artifact_bytes(task, 'lab-package:' + run['package_id']))
        message = engine.object_json(record)
        if (hashlib.sha256(record).hexdigest() != run['report_sha256'] or observation['valid'] is not True
                or observation['release_digest'] != run['release_digest'] or message['request_id'] != request_id
                or package['contract']['document']['extensions'][EXTENSION] !=
                   {'request': request, 'executable_sha256': executable}):
            raise ValueError('The managed Manager record differs from the retained Factory custody')
        refs = {ref['name']: ref for ref in observation['files']}

        def attachment(name, limit):
            ref = refs[name]
            artifact = store.read_artifact(task, ref['artifact_id'])
            return read_report_file(home / artifact['location'], ref, limit)

        response = checked_response(message['body'], package, attachment)
    return {**response, 'managed': {
        'factory_home': str(home), 'manager_run_id': run['run_id'], 'run_id': run['factory_run_id'],
        'task_id': task, 'request_id': request_id, 'package_id': run['package_id'],
        'release_digest': run['release_digest'], 'report_sha256': run['report_sha256'],
        'engine_id': executable, 'job_id': request['job_id'],
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, help='optionally cross-check the enrolled worker configuration')
    parser.add_argument('--manager-config', required=True, type=Path)
    parser.add_argument('--manager-url', required=True)
    parser.add_argument('--timeout', type=float, default=900)
    args = parser.parse_args()
    try:
        raw = sys.stdin.buffer.read(engine.REQUEST_LIMIT + 1)
        if not 0 < len(raw) <= engine.REQUEST_LIMIT or not math.isfinite(args.timeout) or not 0 < args.timeout <= 7200:
            raise ValueError('Invalid engine request size or timeout')
        result = submit(engine.object_json(raw), args.config, args.manager_config, args.manager_url, args.timeout)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(engine.compact_json(result))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
