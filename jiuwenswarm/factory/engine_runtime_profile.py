"""Summarize verified native timing and engine counters for source discovery."""

from collections import Counter, defaultdict
from itertools import chain
import json
import math
from pathlib import Path
import re
import stat
from statistics import mean

from . import engine_bottlenecks, engine_cuda_op_probe, engine_experiment as worker
from .engine_experiment_lab import MAX_LOG_BYTES, WORKLOAD_ID
from .lab_mailbox import REQUEST_ID
from .managed_engine_experiment import ATTACHMENT_LIMIT, MEASUREMENT, SAMPLES, checked_response, read_report_file
from .release import digest_of
from .store import Store

SCHEMA = 'factory.engine-profile/1'
LOG = 'engine-experiment-log.txt'
MAX_PROFILE_BYTES = 3500
MAX_INSTRUMENTED_PROFILE_BYTES = 6800
MAX_SIGNALS = 8
_LAUNCH = re.compile(r'\blaunch_slot_?:\s*id\s+\d+\s+\|\s+task\s+(\d+)\s+\|\s+processing task\b(.*)')
_TIMING = re.compile(r'\btask\s+(\d+)\s+\|\s+(prompt )?eval time\s*=\s*(\d+(?:\.\d+)?)\s+ms\s*/\s*(\d+)\s+tokens?\b')
_COUNTER = re.compile(r'#([a-z][a-z0-9_]{0,47})\s*=\s*(\d{1,12})(?![\w.])')
_SYMBOL = re.compile(r'\b([a-z][a-z0-9]{1,30}(?:_[a-z0-9]+)+):\s')
_PRIVATE = re.compile(r'(^|_)(api_key|auth|authorization|credential|password|secret|tenant|token_file)(_|$)')
_PINS = ('model_sha256', 'workloads_sha256', 'reference_sha256')


def _bounded_read(path, limit):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        raise ValueError('Engine profile input is not a bounded regular file')
    with path.open('rb') as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise ValueError('Engine profile input exceeds its byte limit')
    return raw


def _native_receipt(managed, log_pin):
    home = Path(managed['factory_home'])
    task, request_id = managed['task_id'], managed['request_id']
    if (not home.is_absolute() or home.resolve(strict=True) != home or not REQUEST_ID.fullmatch(request_id)
            or not worker.valid_digest(managed['report_sha256'])):
        raise ValueError('Invalid Factory custody enrollment for engine profile')
    with Store.open_readonly(home) as store:
        observation = store.read(task, request_id + ':report')
        values = observation['values']
        envelope_id = request_id + ':report.json'
        raw = store.artifact_bytes(task, envelope_id)
        envelope = worker.object_json(raw)
        body = envelope['body']
        if (observation['kind'] != 'lab_report' or envelope_id not in observation['source_artifacts']
                or values['valid'] is not True or worker.sha256(raw) != managed['report_sha256']
                or envelope['request_id'] != request_id or envelope['type'] != 'report' or envelope['sender'] != 'lab'
                or any(body[key] != managed[key] for key in ('request_id', 'package_id'))):
            raise ValueError('Engine profile requires its verified Manager envelope')
        package = worker.object_json(store.artifact_bytes(task, 'lab-package:' + body['package_id']))
        release = package['release']
        if not (values['release_digest'] == managed['release_digest'] == release['digest'] == digest_of(release['document'])):
            raise ValueError('Engine profile requires the enrolled Manager release')
        refs = {ref['name']: ref for ref in values['files']}
        envelope_pins = {ref['name']: (ref['sha256'], ref['size']) for ref in envelope['files']}
        if any(envelope_pins[ref['name']] != (ref['sha256'], ref['size'])
               or ref['artifact_id'] not in observation['source_artifacts'] for ref in refs.values()):
            raise ValueError('Engine profile attachments differ from the verified Manager envelope')

        def attachment(name, limit):
            ref = refs[name]
            artifact = store.read_artifact(task, ref['artifact_id'])
            path = (home / artifact['location']).resolve(strict=True)
            if not path.is_relative_to(home):
                raise ValueError('Engine profile attachment escaped its Factory custody')
            return read_report_file(path, ref, limit)

        response = checked_response(body, package, attachment)
        native_log_pin = refs[LOG]['sha256']
        if log_pin is not None and log_pin != native_log_pin:
            raise ValueError('Engine profile log pin differs from the Manager attachment')
        report = worker.object_json(response['report_json'].encode())
        measurement = attachment(MEASUREMENT, ATTACHMENT_LIMIT) if 'cuda_op_probe' in report else None
        return response, attachment(SAMPLES, ATTACHMENT_LIMIT), attachment(LOG, MAX_LOG_BYTES), native_log_pin, measurement


def _local_receipt(config, evidence):
    root = Path(evidence.get('trace_root', config['root']))
    if not root.is_absolute() or root.resolve() != root:
        raise ValueError('Engine profile requires a canonical private worker root')
    job_id = evidence['job_id']
    for directory in (root / 'jobs' / 'managed' / job_id, root / 'jobs' / job_id):
        path = directory / 'response.json'
        if not path.exists():
            continue
        if directory.resolve() != directory:
            raise ValueError('Engine profile path escaped its private worker root')
        response = worker.object_json(_bounded_read(path, worker.REQUEST_LIMIT))
        request = response['request']
        worker.read_response(path, directory, request, worker.validate_request(request), config['gpu_uuid'],
                             delivery=response.get('delivery'))
        samples = _bounded_read(directory / 'samples.json', ATTACHMENT_LIMIT)
        pin = evidence.get('engine_log_sha256')
        raw_log = _bounded_read(directory / 'engine.log', MAX_LOG_BYTES) if pin is not None else None
        report = worker.object_json(response['report_json'].encode())
        measurement = _bounded_read(directory / 'measurement.json', ATTACHMENT_LIMIT) if 'cuda_op_probe' in report else None
        return response, samples, raw_log, pin, measurement
    return None


def _ordered_samples(config, report, raw_samples):
    if worker.sha256(raw_samples) != report['samples_sha256']:
        raise ValueError('Engine profile samples differ from the verified measurement')
    samples = worker.object_json(raw_samples)
    workload_bytes = _bounded_read(Path(config['workloads']), ATTACHMENT_LIMIT)
    if worker.sha256(workload_bytes) != config['workloads_sha256']:
        raise ValueError('Engine profile workload order differs from the pinned panel')
    panel = [row['id'] for row in json.loads(workload_bytes)]
    if (len(panel) != len(set(panel)) or any(not WORKLOAD_ID.fullmatch(name) for name in panel)
            or samples.keys() != set(panel) or samples.keys() != report['workloads'].keys()
            or any(not isinstance(values, list) or len(values) < 2 for values in samples.values())):
        raise ValueError('Engine profile requires complete repeated samples for the pinned workload panel')
    return {name: samples[name] for name in panel}


def _number(value):
    if type(value) in (int, float) and 0 <= value < 1e12 and math.isfinite(value):
        return value
    return None


def _log_requests(raw_log):
    """Read serial request logs and keep native timings for alignment."""
    requests = []
    for line in raw_log.decode('utf-8', errors='replace').splitlines():
        launch = _LAUNCH.search(line)
        if launch and 'is_child = 1' not in launch[2]:
            requests.append(dict(task=int(launch[1]), timings={}, counts=defaultdict(list)))
        if not requests:
            continue
        current = requests[-1]
        timing = _TIMING.search(line)
        if timing and int(timing[1]) == current['task']:
            stage = 'prompt' if timing[2] else 'predicted'
            current['timings'][stage] = (float(timing[3]), int(timing[4]))
        symbol = _SYMBOL.search(line)
        if symbol and not _PRIVATE.search(symbol[1]):
            for name, value in _COUNTER.findall(line):
                if not _PRIVATE.search(name):
                    current['counts'][symbol[1], name].append(int(value))
    return requests


def _aligned(requests, samples):
    flattened = list(chain.from_iterable(samples.values()))
    if len(requests) != len(flattened) or len({row['task'] for row in requests}) != len(requests):
        return False
    for trace, sample in zip(requests, flattened):
        native = sample['server_timings']
        for stage in ('prompt', 'predicted'):
            timing = trace['timings'].get(stage)
            duration = _number(native.get(stage + '_ms'))
            if (timing is None or duration is None or timing[1] != native.get(stage + '_n')
                    or abs(timing[0] - duration) > 0.011):
                return False
    return True


def _signals(requests):
    readings = defaultdict(list)
    for row in requests:
        for key, values in row['counts'].items():
            readings[key].extend(values)

    def ordering(item):
        (symbol, name), values = item
        return (-len(values), symbol, name)

    ranked = sorted(readings.items(), key=ordering)
    top = ranked[:MAX_SIGNALS]
    # Keep one zero-only counter when the display limit would hide all of them.
    # Zero evidence can disfavor an edit that optimizes an unexercised mechanism.
    if top and not any(not any(values) for _, values in top):
        zero = next((item for item in ranked if not any(item[1])), None)
        if zero is not None:
            top[-1:] = [zero]
    output = {}
    for (symbol, name), values in top:
        key = name if name not in output else f'{symbol}.{name}'
        output[key] = dict(symbol=symbol, events=len(values), sum=sum(values), min=min(values), max=max(values))
    return output


def _draft_counts(samples):
    counts = []
    for sample in samples:
        timing = sample['server_timings']
        drafted, accepted = timing.get('draft_n'), timing.get('draft_n_accepted')
        if type(drafted) is int and type(accepted) is int and 0 <= accepted <= drafted <= 1_000_000:
            counts.append((drafted, accepted))
    return counts if len(counts) == len(samples) else []


def _workloads(samples, report, requests, signals):
    output = {}
    offset = 0
    for name, values in samples.items():
        row = {'n': len(values)}
        for source_key, key in (('prompt_ms', 'prompt_ms'), ('predicted_ms', 'decode_ms')):
            measurements = [_number(value['server_timings'].get(source_key)) for value in values]
            if all(value is not None for value in measurements):
                row[key] = round(mean(measurements), 3)
        for key in ('tok_s', 'ttft_ms', 'itl_p95_ms'):
            value = _number(report['workloads'][name].get(key))
            if value is not None:
                row[key] = round(value, 3)
        counts = Counter()
        for request in requests[offset:offset + len(values)]:
            for (symbol, counter), entries in request['counts'].items():
                counts[symbol, counter] += sum(entries)
        selected = {}
        for key, value in signals.items():
            ident = (value['symbol'], key.rsplit('.', 1)[-1])
            if ident in counts:
                selected[key] = counts[ident]
        drafts = _draft_counts(values)
        if drafts:
            selected.update(drafted=sum(drafted for drafted, _ in drafts),
                            accepted=sum(accepted for _, accepted in drafts))
        if selected:
            row['counter_sums'] = selected
        output[name] = row
        offset += len(values)
    return output


def _bound(result):
    while len(worker.compact_json(result).encode('utf-8')) > MAX_PROFILE_BYTES:
        if result['workloads']:
            result['workloads'].popitem()
        else:
            result['signals'].popitem()
    return result


def profile(config, route, evidence, *, source_query=None):
    """Profile parent attachments, retaining enough identity to replay the read."""
    job_id = evidence.get('job_id')
    if not worker.valid_digest(job_id):
        raise ValueError('Engine profile requires a verified parent job ID')
    result = dict(schema=SCHEMA, job_id=job_id, status='unavailable', workloads={}, signals={}, limits=[])
    managed = evidence.get('managed')
    if source_query is not None and not isinstance(managed, dict):
        raise ValueError('Targeted CUDA inspection requires an authenticated native Lab report')
    pin = evidence.get('engine_log_sha256')
    native = _native_receipt(managed, pin) if managed else _local_receipt(config, evidence)
    if native is None:
        result['limits'].append('Verified parent attachments are unavailable in the enrolled worker root.')
        return result
    response, raw_samples, raw_log, log_pin, measurement = native
    report = evidence['report']
    request, build = response['request'], response['build']
    raw_report = response['report_json'].encode()
    report_pin = worker.sha256(raw_report)
    if (response['schema'] != worker.RESPONSE_SCHEMA or report_pin != response['report_sha256']
            or (evidence.get('report_sha256') is not None and report_pin != evidence['report_sha256'])
            or request['job_id'] != job_id or request['recipe'] != evidence['recipe']
            or worker.object_json(raw_report) != report or report.get('stable') is not True
            or report.get('parity') is not True or any(request[key] != route[key] for key in ('case_id', 'factory_id'))
            or any(build[key] != route[key] for key in ('head_tree', 'executable_sha256'))
            or report.get('gpu_uuid') != config['gpu_uuid'] or any(report.get(key) != config[key] for key in _PINS)
            or (managed and (managed['job_id'] != job_id or managed['engine_id'] != build['executable_sha256']))
            or (source_query is not None and request['config_sha256'] != route['config_sha256'])):
        raise ValueError('Engine profile attachments do not bind the enrolled passing parent')
    result.update(status='timings-only', report_sha256=report_pin, samples_sha256=report['samples_sha256'])
    samples = _ordered_samples(config, report, raw_samples)
    requests = []
    if raw_log is not None:
        if worker.sha256(raw_log) != log_pin:
            raise ValueError('Engine profile log differs from the verified attachment')
        result['engine_log_sha256'] = log_pin
        requests = _log_requests(raw_log)
        result['signals'] = _signals(requests)
        if _aligned(requests, samples):
            result['status'] = 'workload-counters' if result['signals'] else 'timings-only'
        else:
            requests = []
            result['status'] = 'run-counters' if result['signals'] else 'timings-only'
            result['limits'].append('Log task boundaries did not align to the ordered samples. Counters are run-wide.')
    else:
        result['limits'].append('No digest-pinned engine log is available for counters.')
    result['workloads'] = _workloads(samples, report, requests, result['signals'])
    drafts = _draft_counts(list(chain.from_iterable(samples.values())))
    if drafts:
        for name, values in zip(('drafted', 'accepted'), zip(*drafts)):
            result['signals'][name] = dict(symbol='server_timings', events=len(values),
                                           sum=sum(values), min=min(values), max=max(values))
    result['limits'].append('Counter sums describe logged readings. Draft totals come from final server responses. Whole-request timings cannot attribute function time.')
    result['workload_count'] = len(samples)
    _bound(result)
    if 'cuda_op_probe' in report:
        trace = worker.object_json(measurement).get('cuda_op_trace')
        result['cuda_op_probe'] = engine_cuda_op_probe.verify(
            report['cuda_op_probe'], trace, config, build, request['recipe'],
        )
        if trace and result['cuda_op_probe']['workload_id'] not in samples:
            raise ValueError('CUDA operator profile workload is absent from the pinned panel')
        result['limits'].append('CUDA operator timing covers the separate graph-disabled probe and its observed decode steps.')
        if source_query is not None and result['cuda_op_probe']['status'] == 'measured':
            # verify() already authenticated these timer bytes and checked row uniqueness.
            operations = engine_cuda_op_probe.parse(trace, engine_cuda_op_probe.TOP_K, full=True)['operations']
            match = next((row for row in operations if row['op'] == source_query['op']
                          and row['shape'] == source_query['shape']), None)
            if match is not None:
                result['queried_cuda_operation'] = {
                    **source_query, 'calls': match['calls'],
                    'gpu_us_per_token': round(match['gpu_us_per_token'], 3),
                }
    if 'cpu_profile' in report:
        cpu_profile = report['cpu_profile']
        instrumentation = config.get('instrumentation')
        if instrumentation and (not isinstance(cpu_profile, dict)
                or cpu_profile.get('sampler_sha256') != instrumentation['sampler_sha256']):
            raise ValueError('Engine profile sampler differs from its pinned configuration')
        bottlenecks = engine_bottlenecks.analyze(samples, cpu_profile)
        result['bottlenecks'] = bottlenecks
        while bottlenecks['targets'] and len(worker.compact_json(result).encode()) > MAX_INSTRUMENTED_PROFILE_BYTES:
            bottlenecks['targets'].pop()
    return result
