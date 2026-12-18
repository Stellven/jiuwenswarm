"""Private Factory Lab measurements for pinned engine experiments."""
from __future__ import annotations

import ctypes
from contextlib import contextmanager
import hashlib
import json
import math
from pathlib import Path
import re
import resource
from statistics import mean
import subprocess
import sys
from tempfile import TemporaryFile, mkdtemp
import time
from urllib.error import HTTPError
from urllib.request import Request
from xml.etree import ElementTree

from . import engine_cuda_op_probe
from .bluezone_runtime import verify_libraries
from .capability_capsules.cuda_op_timer.run import HTTP, _fetch
from .capability_capsules.speculative_decode_suite.run import configuration, verify
from .contract import atomic_json
from .engine_cuda_op_probe import WORKLOAD_ID
from .gui_wave_isolation import GPU_UUID, GpuLeaseBusy, gpu_locks, lab_python
from .lab_build import sha256_file

PORT = 5175
SAMPLE_FIELDS = ('tokens', 'text', 'stop_type', 'prompt_tokens')
EXPERIMENT_MODES = {'ngram-mod', 'ngram-simple', 'ngram-map-k'}
DRAFT_STEP = re.compile(r'accepted\s+(\d+)/\s*(\d+) draft tokens')
MAX_LOG_BYTES = 16 * 1024 * 1024


class GpuBusyError(RuntimeError):
    """The requested GPU is reserved or its idle gate is closed."""


def _read_pinned(config, name):
    data = Path(config[name]).read_bytes()
    if hashlib.sha256(data).hexdigest() != config[f'{name}_sha256']:
        raise ValueError(f'Experiment {name} changed since admission')
    return json.loads(data)


def _inputs(config, model):
    workloads = _read_pinned(config, 'workloads')
    if not isinstance(workloads, list) or not workloads:
        raise ValueError('The experiment requires pinned workloads')
    ids = set()
    for row in workloads:
        if (not isinstance(row, dict) or not WORKLOAD_ID.fullmatch(row['id']) or row['id'] in ids
                or type(row['tier']) is not int or not 1 <= row['tier'] <= 2
                or type(row['n_predict']) is not int or not 1 <= row['n_predict'] <= 4096
                or not isinstance(row['prompt'], str) or not row['prompt']):
            raise ValueError('Invalid or duplicate Tier 2 workload')
        ids.add(row['id'])
    repeats = config['repeats']
    if type(repeats) is not int or repeats < 2:
        raise ValueError('The experiment requires at least two independent samples per workload')
    archived = _read_pinned(config, 'reference')
    index = config['reference_index']
    if type(index) is not int or not isinstance(archived, list) or not 0 <= index < len(archived):
        raise ValueError('The archived Tier 2 reference row is unavailable')
    reference = archived[index]
    if reference.get('stable') is not True or reference.get('parity') is not True:
        raise ValueError('The archived Tier 2 reference was unstable or failed parity')
    command = reference.get('command', [])
    if '-m' not in command or Path(command[command.index('-m') + 1]).resolve() != model:
        raise ValueError('The archived Tier 2 reference identifies a different model path')
    samples = reference['samples']
    if (samples.keys() != ids
            or any(not isinstance(values, list) or len(values) < 2 for values in samples.values())
            or not verify(samples, samples)['parity']):
        raise ValueError('The archived reference lacks stable, repeated evidence for every workload')
    for values in samples.values():
        count = values[0].get('prompt_tokens')
        if type(count) is not int or count <= 0 or any(sample.get('prompt_tokens') != count for sample in values):
            raise ValueError('The archived reference lacks stable prompt token counts')
    return workloads, samples


def _launch(binary, model, cuda, config, recipe):
    flash = recipe['flash_attention']
    if type(flash) is not bool:
        raise ValueError('flash_attention must be boolean')
    switches = config['switches']
    if any(not re.fullmatch(r'LLAMA_[A-Z0-9_]+', key) or key.startswith('LLAMA_M6_MAMBA_SPEC')
           or key in engine_cuda_op_probe.PROFILE_ENV or not isinstance(value, str)
           for key, value in switches.items()):
        raise ValueError('Use pinned LLAMA_ switches outside the recipe and diagnostic settings')
    spec = recipe['speculation']
    spec_args, spec_env = [], {'LLAMA_M6_MAMBA_SPEC': '0'}
    if spec is not None:
        if spec['mode'] not in EXPERIMENT_MODES:
            raise ValueError('The experiment supports only local n-gram speculation')
        settings = configuration(spec['mode'], spec['batch'], lookup=spec['lookup'], exact=spec['exact'])
        from .engine_generation import launch
        spec_args, spec_env = launch(spec, settings, switches)
    if 'optimization' in config:
        from .engine_width import launch as apply_width
        apply_width(config['optimization'], spec, spec_args, spec_env)
    idx, uuid = config['gpu_index'], config['gpu_uuid']
    if type(idx) is not int or not 0 <= idx <= 252 or not GPU_UUID.fullmatch(uuid):
        raise ValueError('The experiment requires an indexed NVIDIA GPU UUID')
    host = f'127.0.0.{idx + 2}'
    command = [str(binary), '-m', str(model), '-ngl', '99', '-c', '4096', '--host', host,
               '--port', str(PORT), '-ctk', 'f16', '-ctv', 'f16', '-fa', 'on' if flash else 'off',
               *spec_args, '--parallel', '1']
    env = {'PATH': f'{cuda}/bin:/usr/bin:/bin', 'LANG': 'C.UTF-8', 'HOME': '/tmp',
           'LD_LIBRARY_PATH': f'{binary.parent}:{cuda}/lib64', 'CUDA_VISIBLE_DEVICES': uuid,
           **switches, **spec_env}
    return command, env, f'http://{host}:{PORT}'


def _collect(endpoint, workload, windows=None, repeat=0):
    payload = {'prompt': workload['prompt'], 'n_predict': workload['n_predict'], 'temperature': 0,
               'seed': 42, 'cache_prompt': False, 'stream': True, 'return_tokens': True}
    request = Request(f'{endpoint}/completion', data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json'})
    text, tokens, arrivals = [], [], []
    final = None
    started = time.monotonic_ns()
    with HTTP.open(request, timeout=90) as response:
        for line in response:
            if not line.startswith(b'data:'):
                continue
            frame = json.loads(line[5:])
            if frame.get('error'):
                raise RuntimeError('Completion returned an error frame')
            if frame.get('stop'):
                final = frame
                break
            if frame.get('tokens'):
                arrivals.extend([time.monotonic_ns()] * len(frame['tokens']))
                tokens.extend(frame['tokens'])
            text.append(frame.get('content', ''))
    ended = time.monotonic_ns()
    if not final or final.get('truncated'):
        raise RuntimeError('Completion was missing its final response or truncated')
    timings = final.get('timings') or {}
    speed = float(timings.get('predicted_per_second') or 0)
    content, stop, prompt_count = ''.join(text), final.get('stop_type'), timings.get('prompt_n')
    if (not content or len(tokens) < 2 or any(type(token) is not int for token in tokens)
            or not math.isfinite(speed) or speed <= 0 or not isinstance(stop, str) or not stop
            or type(prompt_count) is not int or prompt_count <= 0):
        raise RuntimeError(f'Incomplete completion evidence for {workload["id"]}')
    if windows is not None:
        windows.append((workload['id'], repeat, started, arrivals[0], ended))
    return {'text': content, 'tokens': tokens, 'stop_type': stop, 'tok_s': speed,
            'ttft_ms': (arrivals[0] - started) / 1_000_000,
            'itl_ms': [(b - a) / 1_000_000 for a, b in zip(arrivals, arrivals[1:])],
            'server_timings': timings, 'prompt_tokens': prompt_count}


def _stream_sample(endpoint, workload, windows, repeat):
    """Match the native Tier 2 sequence and keep server and client clocks separate."""
    from .gui_wave_lab import _payload
    report = _fetch(endpoint + '/completion', _payload(workload), timeout=110)
    sample = _collect(endpoint, workload, windows, repeat)
    if (report.get('stop') is not True or report.get('truncated') or not report.get('tokens')
            or not isinstance(report.get('content'), str) or not isinstance(report.get('stop_type'), str)):
        raise ValueError('Incomplete Tier 2 completion')
    # A genuine discrepancy is a quality observation. Preserve both outputs for replay.
    sample['completion'] = dict(tokens=report['tokens'], text=report['content'], stop_type=report['stop_type'])
    intervals = sample['itl_ms']
    if not intervals or sum(intervals) <= 0:
        raise ValueError('Missing client decode interval')
    sample['server_tok_s'] = sample['tok_s']
    sample['tok_s'] = len(intervals) * 1000 / sum(intervals)
    sample['timing'] = 'client_stream'
    return sample


def _run(command, env, endpoint, workloads, repeats, sampler=None, client_stream=False):
    # Keep the driver and receipt channel inaccessible to candidate descendants.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), 'Unable to protect the isolated experiment driver')
    resource.setrlimit(resource.RLIMIT_FSIZE, (MAX_LOG_BYTES, MAX_LOG_BYTES))
    result = {}
    windows = None
    if sampler:
        from .engine_instrumentation import cpu_profiler_env, summarize_cpu_profile
        library, expected = sampler
        if sha256_file(Path(library)) != expected:
            raise ValueError('CPU sampler changed before isolated launch')
        # Only the benchmark child receives the probe. Raw addresses and maps
        # are discarded with the private tmpfs when the sandbox exits.
        base = Path(mkdtemp(dir='/tmp')) / 'cpu'
        env = {**env, **cpu_profiler_env(Path(library), base)}
        windows = []
    with TemporaryFile() as log:
        try:
            with subprocess.Popen(command, env=env, stdin=subprocess.DEVNULL, stdout=log,
                                  stderr=subprocess.STDOUT) as engine:
                try:
                    deadline = time.monotonic() + 35
                    while time.monotonic() < deadline and engine.poll() is None:
                        try:
                            if _fetch(f'{endpoint}/health').get('status') == 'ok':
                                break
                        except OSError:
                            time.sleep(0.2)
                    else:
                        raise RuntimeError('Benchmark server exited or did not become healthy')
                    collect = _stream_sample if client_stream else _collect
                    if client_stream:
                        from .gui_wave_lab import _completion
                        _completion(endpoint, workloads[0], warmup=True)
                    result['samples'] = {
                        workload['id']: [collect(endpoint, workload, windows, i) for i in range(repeats)]
                        for workload in workloads
                    }
                finally:
                    if engine.poll() is None:
                        engine.terminate()
                        try:
                            engine.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            engine.kill()
                            engine.wait()
        except HTTPError as exc:
            with exc:
                result['error'] = f'Benchmark HTTP {exc.code}'
        except (OSError, RuntimeError, TypeError, ValueError) as exc:
            result['error'] = f'{type(exc).__name__}: {exc}'
        log.seek(0)
        result['log'] = log.read().decode(errors='replace')
    if sampler and 'samples' in result:
        result['cpu_profile'] = {**summarize_cpu_profile(base, windows, Path(command[0]).parent),
                                 'sampler_sha256': expected}
    return result


def _percentile(intervals, percentile):
    position = (len(intervals) - 1) * percentile / 100
    lower, upper = math.floor(position), math.ceil(position)
    return round(intervals[lower] + (intervals[upper] - intervals[lower]) * (position - lower), 3)


def _compare(reference, candidate, repeats, log):
    if reference.keys() != candidate.keys() or any(len(values) != repeats for values in candidate.values()):
        raise ValueError('The isolated run omitted required workload repetitions')
    parity = verify(reference, candidate)
    mismatch, workloads = {}, {}
    stable = True
    for name, samples in candidate.items():
        expected = reference[name][0]
        for index, sample in enumerate(samples):
            changed = [key for key in SAMPLE_FIELDS if sample[key] != expected[key]]
            other = sample.get('completion')
            if other is not None and any(sample[k] != other[k] for k in ('tokens', 'text', 'stop_type')):
                changed.append('completion')
                stable = False
            if not changed:
                continue
            expected_ids, ids = expected['tokens'], sample['tokens']
            token_index = next((pos for pos, (a, b) in enumerate(zip(expected_ids, ids)) if a != b), None)
            if token_index is None and len(expected_ids) != len(ids):
                token_index = min(len(expected_ids), len(ids))
            mismatch[f'{name}:{index}'] = {
                **({'stream_disagrees': True} if 'completion' in changed else {}),
                'token_index': token_index, 'text_matches': 'text' not in changed,
                'stop_matches': 'stop_type' not in changed,
                'prompt_tokens_match': 'prompt_tokens' not in changed,
            }
            parity['by_workload'][name] = False
        stable &= all(all(sample[key] == samples[0][key] for key in SAMPLE_FIELDS) for sample in samples)
        intervals = sorted(interval for sample in samples for interval in sample['itl_ms'])
        workloads[name] = {'tok_s': mean(sample['tok_s'] for sample in samples),
                           'ttft_ms': mean(sample['ttft_ms'] for sample in samples),
                           **{f'itl_p{p}_ms': _percentile(intervals, p) for p in (50, 95, 99)}}
    parity['parity'] = all(parity['by_workload'].values())
    steps = [(int(accepted), int(drafted)) for accepted, drafted in DRAFT_STEP.findall(log)]
    parity.update(observed_verification_batches=sorted({drafted + 1 for _, drafted in steps}),
                  partial_acceptance_steps=sum(accepted < drafted for accepted, drafted in steps))
    return {'workloads': workloads, 'tok_s': mean(row['tok_s'] for row in workloads.values()),
            'parity': parity['parity'], 'parity_by_workload': parity['by_workload'], 'stable': stable,
            'verification': parity, 'mismatch': mismatch}


def _devices(uuid, index):
    xml = subprocess.check_output(['nvidia-smi', '-i', str(index), '-q', '-x'], timeout=8)
    cards = ElementTree.fromstring(xml).findall('gpu')
    if len(cards) != 1 or cards[0].findtext('uuid') != uuid:
        raise ValueError('NVIDIA index does not identify the pinned GPU UUID')
    minor = int(cards[0].findtext('minor_number'))
    return f'/dev/nvidia{minor}', '/dev/nvidiactl', '/dev/nvidia-uvm'


def _is_idle(uuid):
    readings = subprocess.check_output(
        ['nvidia-smi', '-i', uuid, '--query-gpu=memory.used,utilization.gpu',
         '--format=csv,noheader,nounits'], text=True, timeout=8)
    memory, utilization = map(int, readings.split(','))
    if memory > 500 or utilization > 5:
        raise GpuBusyError(f'GPU {uuid} is busy ({memory} MiB, {utilization}% utilization)')


@contextmanager
def available_device(config):
    """Only back off before a measurement. Retain the shared UUID lease for the entire job."""
    uuid = config['gpu_uuid']
    wait = config.get('gpu_wait_seconds', 0)
    if type(wait) is not int or not 0 <= wait <= 3600:
        raise ValueError('Invalid device wait')
    deadline = time.monotonic() + wait
    while True:
        started = False
        try:
            with gpu_locks([uuid], lock_dir=config['lock_dir']):
                _is_idle(uuid)
                started = True
                yield
                return
        except (GpuLeaseBusy, GpuBusyError):
            if started or time.monotonic() >= deadline:
                raise
            time.sleep(min(5, max(0, deadline - time.monotonic())))


def first_seen_metrics(reference, samples):
    """Client decode for one unprimed stream per workload in a separate process."""
    if not samples or reference.keys() != samples.keys() or any(len(rows) != 1 for rows in samples.values()):
        raise ValueError('First-seen measurement requires one stream per workload')
    rates, parity = {}, {}
    drafted = accepted = 0
    for name, (sample,) in samples.items():
        intervals = sample['itl_ms']
        if ('completion' in sample or len(intervals) != len(sample['tokens']) - 1
                or any(not math.isfinite(ms) or ms < 0 for ms in intervals) or sum(intervals) <= 0):
            raise ValueError('Invalid first-seen stream timing')
        rates[name] = 1000 * len(intervals) / sum(intervals)
        parity[name] = all(sample[k] == reference[name][0][k] for k in SAMPLE_FIELDS)
        timings = sample['server_timings']
        drafted += timings.get('draft_n', 0)
        accepted += timings.get('draft_n_accepted', 0)
    return {'tok_s': mean(rates.values()), 'by_workload': rates, 'parity_by_workload': parity,
            'drafted': drafted, 'accepted': accepted}


def measure(build, config, recipe, directory):
    """Run one recipe and retain the executable, GPU, timing, and exact parity evidence."""
    binary = (Path(build['app']) / 'llama-server').resolve(strict=True)
    model, cuda = (Path(config[key]).resolve(strict=True) for key in ('model', 'cuda'))
    workloads, reference = _inputs(config, model)
    verify_libraries(binary, build['runtime_libraries'])
    if sha256_file(binary) != build['executable_sha256']:
        raise ValueError('Lab executable differs from the build receipt')
    command, env, endpoint = _launch(binary, model, cuda, config, recipe)
    uuid = config['gpu_uuid']
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    sampler = None
    mounts = (binary.parent, model, cuda)
    if 'instrumentation' in config:
        from .engine_instrumentation import compile_cpu_profiler
        library = compile_cpu_profiler(directory.resolve())
        expected = config['instrumentation']['sampler_sha256']
        if sha256_file(library) != expected:
            raise ValueError('Lab CPU sampler differs from the enrollment pin')
        sampler = (str(library), expected)
        mounts += (library,)
    vram = directory / 'vram.csv'
    cuda_probe, cuda_trace = None, ''
    fresh = None
    try:
        with available_device(config):
            devices = _devices(uuid, config['gpu_index'])
            with vram.open('w', encoding='utf-8') as trace:
                monitor = subprocess.Popen(
                    ['nvidia-smi', '-i', uuid, '--query-gpu=memory.used', '--format=csv,noheader,nounits',
                     '--loop-ms=100'], stdin=subprocess.DEVNULL, stdout=trace, stderr=subprocess.DEVNULL)
                try:
                    isolated = lab_python(
                        'jiuwenswarm.factory.engine_experiment_lab',
                        [json.dumps([command, env, endpoint, workloads, config['repeats'], sampler,
                                     config.get('timing') == 'client_stream'])],
                        readonly=mounts, devices=devices, timeout=240)
                    if monitor.poll() is not None:
                        raise RuntimeError('GPU memory sampler exited before the measurement finished')
                finally:
                    monitor.terminate()
                    try:
                        monitor.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        monitor.kill()
                        monitor.wait()
            if config.get('first_seen') and not isolated.get('error'):
                # Do not reuse a server that has seen completions or a sampled diagnostic pass.
                fresh = lab_python(
                    'jiuwenswarm.factory.engine_experiment_lab',
                    [json.dumps([command, env, endpoint, workloads, 1, None, False])],
                    readonly=mounts, devices=devices, timeout=240)
                if fresh.get('error'):
                    raise RuntimeError(f'First-seen measurement failed: {fresh["error"]}')
            if 'cuda_op_probe' in config and not isolated.get('error'):
                cuda_probe, cuda_trace = engine_cuda_op_probe.collect(
                    config, build, recipe, command, env, endpoint, workloads, isolated['samples'],
                    mounts=mounts, devices=devices, lab_python=lab_python,
                )
    except GpuLeaseBusy as exc:
        raise GpuBusyError(str(exc)) from exc
    log = isolated['log']
    (directory / 'engine.log').write_text(log, encoding='utf-8')
    if isolated.get('error'):
        raise RuntimeError(f'Isolated experiment measurement failed: {isolated["error"]}')
    samples = isolated['samples']
    samples_path = directory / 'samples.json'
    atomic_json(samples_path, samples)
    result = _compare(reference, samples, config['repeats'], log)
    if 'optimization' in config:
        from .engine_width import observed_effect
        result['optimization'] = observed_effect(config['optimization'], result['verification'])
    if fresh is not None:
        result['first_seen'] = first_seen_metrics(reference, fresh['samples'])
        result['parity_by_workload'] = result['parity_by_workload'].copy()
        for name, passed in result['first_seen']['parity_by_workload'].items():
            if not passed:
                result['parity_by_workload'][name] = False
                result['mismatch'][f'{name}:first_seen'] = {'first_seen': True}
        result['parity'] = all(result['parity_by_workload'].values())
    if config.get('timing') == 'client_stream':
        result['timing'] = 'client_stream'
        result['server_tok_s'] = mean(mean(row['server_tok_s'] for row in group) for group in samples.values())
    if sampler:
        profile = isolated['cpu_profile']
        if profile['sampler_sha256'] != sampler[1] or profile['schema'] != config['instrumentation']['schema']:
            raise ValueError('CPU sample evidence differs from the enrolled profiler')
        result['cpu_profile'] = profile
    if cuda_probe is not None:
        result['cuda_op_probe'] = engine_cuda_op_probe.verify(cuda_probe, cuda_trace, config, build, recipe)
    readings = [int(line) for line in vram.read_text(encoding='utf-8').splitlines() if line.strip().isdigit()]
    if not readings or max(readings) <= 0:
        raise ValueError('GPU memory sampler did not record a valid peak')
    verify_libraries(binary, build['runtime_libraries'])
    if sha256_file(binary) != build['executable_sha256']:
        raise ValueError('Lab executable changed during measurement')
    pins = {key: config[key] for key in ('model_sha256', 'workloads_sha256', 'reference_sha256')}
    result.update(gpu_uuid=uuid, peak_vram_mib=max(readings), samples_sha256=sha256_file(samples_path), **pins)
    atomic_json(directory / 'measurement.json', {
        **result, 'command': command, 'env': env,
        **({'first_seen_samples': fresh['samples']} if fresh is not None else {}),
        'executable_sha256': build['executable_sha256'], 'reference_index': config['reference_index'],
        **({'cuda_op_trace': cuda_trace} if cuda_probe is not None else {}),
    })
    return result


if __name__ == '__main__':
    print(json.dumps(_run(*json.loads(sys.argv[1]))))
