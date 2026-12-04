"""Run one operator-approved, sealed llama-server token smoke through the Factory mailbox."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import signal
import socket
import stat
import subprocess
import time
import uuid

from deploy.lab_agent.workload_client import completion_params, stories_response
from jiuwenswarm.factory import lab_observed_report as observed
from jiuwenswarm.factory import release
from jiuwenswarm.factory.contract import atomic_json
from jiuwenswarm.factory.lab_agent import LabAgent, owned
from jiuwenswarm.factory.targets import PROFILES
from jiuwenswarm.factory.lab_mailbox import MailboxError, REQUEST_ID, canonical, request_published
from jiuwenswarm.lab_agent.assets import sha
from jiuwenswarm.lab_agent.docker_backend import DOCKER, _command, _docker, utc
from jiuwenswarm.lab_agent.muk_worker import mailbox_at
from jiuwenswarm.lab_agent.service import host_lock

LABEL = 'org.jiuwenswarm.lab.stories-attempt'
# When an older operator grant omits explicit profile/GPU pins, retain its Spark target.
LEGACY_PROFILE = 'spark-gb10'


class WorkerError(ValueError):
    """A worker-authored diagnostic safe to include in a published result."""


def require(condition, message):
    if not condition:
        raise WorkerError(message)


def failure_detail(stage, exc):
    # OS errors, daemon output and third-party exceptions may contain private host paths.
    return f'{stage}: {exc}' if isinstance(exc, WorkerError) else f'{stage} ({type(exc).__name__})'


def expected_gpu(package, binding):
    target = package['contract']['document']['target']
    required = target.get('requires', {})
    require(set(required) <= {'gpu', 'sm'}, 'Unsupported hardware requirements for the token smoke')
    gpu = required.get('gpu', binding.get('gpu_name'))
    sm = PROFILES.get(target['profile'], {}).get('sm')
    require('sm' not in required or str(required['sm']) == sm,
            'GPU capability differs from the approved target profile')
    if gpu is not None:
        require(isinstance(gpu, str) and gpu.strip() and binding.get('gpu_name', gpu) == gpu,
                'No matching approved GPU identity for the sealed target')
    require(gpu is not None or sm is not None, 'The approved target does not identify the GPU')
    return gpu, sm


def launch_endpoint(spec):
    """Only allow explicitly supported local model, compute, and loopback server options."""
    argv = spec['argv']
    require(isinstance(argv, list) and len(argv) % 2 == 0, 'Unsupported llama-server arguments')
    aliases = {'-m': '--model', '-ngl': '--gpu-layers', '--n-gpu-layers': '--gpu-layers',
               '-c': '--ctx-size', '-t': '--threads', '-np': '--parallel'}
    options = {}
    for flag, value in zip(argv[::2], argv[1::2]):
        key = aliases.get(flag, flag)
        require(key in ('--model', '--host', '--port', '--gpu-layers', '--ctx-size', '--threads', '--parallel')
                and key not in options and isinstance(value, str), 'Unsupported or repeated llama-server argument')
        if key not in ('--model', '--host'):
            require(re.fullmatch(r'[0-9]{1,10}', value), 'Invalid numeric llama-server argument')
        options[key] = value
    target = spec['mounts'][0]['target']
    require(options.get('--model') == target and options.get('--host') == '127.0.0.1'
            and 1 <= int(options.get('--port', 0)) <= 65535, 'Expected a mounted model and loopback endpoint')
    return f"http://127.0.0.1:{options['--port']}"


def approved_plan(package, binding):
    """Validate the exact operator-approved package before any transfer or Docker call."""
    require(sha(binding['package_sha256']) and
            hashlib.sha256(canonical(package).encode()).hexdigest() == binding['package_sha256'],
            'Package differs from the operator grant')
    doc = package['release']['document']
    contract = package['contract']['document']
    task = package['lab_task']
    profile = contract['target']['profile']
    constraints = task.get('constraints', {})
    require(profile == binding.get('profile', LEGACY_PROFILE) == constraints.get('lab_profile', profile)
            and profile == contract.get('execution', {}).get('lab_profile', profile), 'Target differs from the operator grant')
    expected_gpu(package, binding)
    completion_params(package)
    arm, = task['arms']
    require(set(doc['launch']['arms']) == {arm}
            and [item['id'] for item in contract['arms']] == [arm], 'Expected one sealed arm')
    spec = doc['launch']['arms'][arm]
    members = doc['pack']['members']
    require(len(members) == 1 and len(spec['mounts']) == 1, 'Expected one model and one pack mount')
    model, mount = members[0], spec['mounts'][0]
    model_files = contract.get('subject', {}).get('model', {}).get('files', [])
    require(len(model_files) == 1 and all(model_files[0].get(k) == model[k] for k in ('name', 'size', 'sha256'))
            and sha(model['sha256']) and type(model['size']) is int and model['size'] > 0
            and re.fullmatch(r'[A-Za-z0-9_.-]+[.]gguf', model['name'], re.I),
            'Sealed model is missing a matching GGUF file identity')
    target = mount['target']
    require(mount.get('role') == 'pack' and mount.get('readonly') is True
            and isinstance(target, str) and re.fullmatch(r'/(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+[.]gguf', target, re.I)
            and '..' not in PurePosixPath(target).parts and str(PurePosixPath(target)) == target,
            'Expected one read-only model file mount')
    limits = spec['limits']
    require(set(limits) == {'memory_bytes', 'swap_bytes', 'cpus'}
            and all(type(limits[k]) is int and limits[k] > 0 for k in ('memory_bytes', 'cpus'))
            and type(limits['swap_bytes']) is int and limits['swap_bytes'] == 0,
            'Expected positive sealed CPU and memory limits and zero swap')
    contract_limits = contract.get('limits', {})
    require(all(contract_limits.get(k, v) == v for k, v in limits.items())
            and constraints.get('max_gpu_launches', 1) >= 1 and contract_limits.get('gpu_launches', 1) >= 1,
            'Sealed resources differ from the measurement contract or launch budget')
    # Only this family of launch flags, not arbitrary server features, has an execution adapter.
    launch_endpoint(spec)
    workload = contract['workload']
    protocol = contract['measurement']['protocol']
    request = workload['requests'][0]
    require(not spec.get('env') and not workload.get('env') and not task['arms'][arm].get('env')
            and [target if x == '{model}' else x for x in workload['argv']] == spec['argv']
            and set(doc) <= {'schema', 'pack', 'engine', 'launch', 'contract', 'run_record', 'workload'}
            and not doc.get('workload', {}).get('assets') and not task.get('steps')
            and protocol.get('repeats', 1) == 1 and protocol.get('order', 'sequential') == 'sequential'
            and not any(protocol.get(k) for k in ('discard_first_request', 'confidence', 'quiet'))
            and protocol.get('cold_load') != 'separate'
            and all(t.get('check') == 'tokens_present' and set(t.get('measure', [])) <= {'generated_tokens'}
                    and t.get('arms') == [arm] and t.get('requests') == [request['id']]
                    and t.get('repeats', 1) == 1 and not t.get('compare') for t in task['tests']),
            'Unsupported token smoke launch or test plan')
    engine = doc['engine']
    require(engine.get('entrypoint') == [engine['executable']['path']] and engine['executable']['path'].startswith('/')
            and engine['platform']['os'] == 'linux' and engine['platform']['architecture'] == 'arm64'
            and engine.get('layers') and sha(engine['executable']['sha256']), 'Expected the shipped ARM64 server image')
    require(sum(b['size'] for b in release.blobs(doc)) <= binding['max_release_bytes'], 'Transfer exceeds approval')
    return spec, model, engine


class ContainerHTTP:
    """Run curl in the engine's isolated loopback namespace with no published port."""
    def __init__(self, call, container):
        self.call, self.container = call, container

    def open(self, req, timeout):
        wire = self.call('exec', '-i', self.container, 'curl', '--silent', '--show-error', '--noproxy', '*',
                         '--max-time', str(timeout), '--max-filesize', '524288',
                         '--header', 'Content-Type: application/json', '--data-binary', '@-',
                         '--write-out', '\\n%{http_code}', req.full_url, data=req.data)
        body, status = wire.rsplit(b'\n', 1)
        response = io.BytesIO(body)
        response.getcode = lambda: int(status)
        return response


def actual_launch(obj, spec, source, image_id, executable, device):
    mount, = obj['Mounts']
    host = obj['HostConfig']
    require(obj['Image'] == image_id and obj['Path'] == executable and obj['State']['Running']
            and mount['Type'] == 'bind' and Path(mount['Source']).resolve(strict=True) == source
            and not mount['RW'] and host['NetworkMode'] == 'none' and not host['Privileged']
            and host['ReadonlyRootfs'] and host['PidsLimit'] == 256 and 'ALL' in (host.get('CapDrop') or [])
            and not host.get('CapAdd')
            and any(opt in ('no-new-privileges', 'no-new-privileges:true', 'no-new-privileges=true')
                    for opt in host.get('SecurityOpt') or [])
            and host['NanoCpus'] % 1000000000 == 0 and host['MemorySwap'] == host['Memory']
            and len(host['DeviceRequests']) == 1 and host['DeviceRequests'][0]['DeviceIDs'] == [str(device)]
            and 'gpu' in sum(host['DeviceRequests'][0]['Capabilities'], []), 'Unexpected runtime identity or isolation')
    effective = dict(argv=obj['Args'], mounts=[dict(role='pack', target=mount['Destination'], readonly=not mount['RW'])],
                     limits=dict(cpus=host['NanoCpus'] // 1000000000, memory_bytes=host['Memory'],
                                 swap_bytes=host['MemorySwap'] - host['Memory']))
    if 'env' in spec:
        effective['env'] = {}  # This adapter rejects all request-specific environment overrides.
    require(effective == spec, 'Effective engine arguments, mount or limits differ from sealed launch')
    return effective


def import_image(view, remaining):
    """Stream the verified layout to the local daemon under the attempt deadline."""
    with subprocess.Popen(['tar', '-C', str(view), '-cf', '-', 'index.json', 'oci-layout', 'blobs'],
                          stdout=subprocess.PIPE) as archive:
        try:
            subprocess.run([*DOCKER, 'load'], stdin=archive.stdout, stdout=subprocess.DEVNULL,
                           timeout=remaining(), check=True)
            archive.stdout.close()
            require(archive.wait(timeout=remaining()) == 0, 'OCI layout transfer failed')
        finally:
            archive.stdout.close()
            if archive.poll() is None:
                archive.kill()


def execute(agent, package, admission, spec, member, engine, binding, work, run, raw, remaining, guard):
    files = work / 'files'
    def call(*args, **kw):
        return _docker(*args, timeout=remaining(), guard=guard, **kw)
    source = (Path(admission['pack']['view']) / member['name']).resolve(strict=True)
    with source.open('rb') as stream:
        model_digest = hashlib.file_digest(stream, 'sha256').hexdigest()
    require(source.stat().st_size == member['size'] and model_digest == member['sha256'], 'Admitted model bytes changed')
    # Admission checked all layers. Recompute the descriptor from the actual cached manifest.
    blobs = agent.blob_store()
    manifest_path = blobs.path(engine['manifest']['digest'][7:])
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    run['manifest_digest'] = 'sha256:' + hashlib.sha256(manifest_bytes).hexdigest()
    require(run['manifest_digest'] == admission['image']['manifest_digest']
            and manifest['config']['digest'] == engine['config']['digest'], 'Admitted manifest/config changed')
    image_id = manifest['config']['digest']
    view = release.oci_view(blobs, engine, 'stories-' + run['manifest_digest'][7:])
    import_image(view, remaining)
    image, = json.loads(call('image', 'inspect', image_id))
    require(image['Id'] == image_id and image['Os'] == 'linux' and image['Architecture'] == 'arm64'
            and not image['Config'].get('Volumes') and image['Config']['Entrypoint'] == engine['entrypoint'],
            'Loaded image differs from admitted server')
    run['config_digest'] = image['Id']
    name = 'stories-' + run['invocation_id']
    device = binding['device']
    inventory = _command(['nvidia-smi', '-i', str(device), '--query-gpu=name,driver_version', '--format=csv,noheader'],
                         timeout=remaining()).decode().strip()
    gpu, sm = expected_gpu(package, binding)
    require(inventory.strip() and (gpu is None or inventory.split(',')[0].strip() == gpu),
            'Observed GPU differs from the approved target')
    if sm is not None:
        cap = _command(['nvidia-smi', '-i', str(device), '--query-gpu=compute_cap', '--format=csv,noheader,nounits'],
                       timeout=remaining()).decode().strip()
        require(cap.replace('.', '') == sm, 'Observed GPU capability differs from the approved target')
        run['gpu_compute_capability'] = cap
    for query, expected in [('--query-compute-apps=pid', ''), ('--query-gpu=utilization.gpu', '0')]:
        value = _command(['nvidia-smi', '-i', str(device), query, '--format=csv,noheader,nounits'],
                         timeout=remaining()).decode().strip()
        require(value == expected, 'Reserved GPU is busy or its state is unavailable')
    run['gpu_inventory'] = inventory
    executable = engine['executable']['path']
    # The unique name and ownership label are durable before Docker receives create.
    limits = spec['limits']
    target = spec['mounts'][0]['target']
    base = launch_endpoint(spec)
    cid = call('create', '--name', name, '--label', LABEL + '=' + run['invocation_id'], '--pull=never',
               '--network', 'none', '--read-only', '--security-opt', 'no-new-privileges', '--cap-drop', 'ALL',
               '--gpus', 'device=' + str(device), '--memory', str(limits['memory_bytes']),
               '--memory-swap', str(limits['memory_bytes']), '--cpus', str(limits['cpus']), '--pids-limit', '256',
               '--log-driver', 'json-file', '--log-opt', 'max-size=1m', '--log-opt', 'max-file=1',
               '--mount', f"type=bind,src={source},dst={target},readonly",
               image_id, *spec['argv']).decode().strip()
    require(sha(cid), 'Invalid created container ID')
    run['container_id'] = cid
    call('start', cid)
    obj, = json.loads(call('inspect', cid))
    run['launch'] = actual_launch(obj, spec, source, image_id, executable, device)
    run['engine_started'] = True
    run['engine_pid'] = obj['State']['Pid']
    executable_hash = call('exec', cid, 'sha256sum', '/proc/1/exe').decode().split()
    require(executable_hash and sha(executable_hash[0]), 'Missing running executable hash')
    run['executable_sha256'] = executable_hash[0]
    require(run['executable_sha256'] == engine['executable']['sha256'], 'Running executable digest mismatch')
    while not _ready(call, cid, base):
        require(json.loads(call('inspect', cid))[0]['State']['Running'], 'Engine exited before readiness')
        time.sleep(min(0.2, remaining()))
    run['ready'] = True
    maps = call('exec', cid, 'cat', '/proc/1/maps').decode().splitlines()
    mapped = [line for line in maps if line.split()[-1:] == [target]]
    require(mapped, 'Engine model mapping was not observed')
    (files / 'model-mapping.log').write_text('\n'.join(mapped) + '\n')
    fields = call('exec', cid, 'sha256sum', target).decode().split()
    require(fields and sha(fields[0]), 'Missing mounted model hash')
    mounted_hash = fields[0]
    require(mounted_hash == model_digest, 'Mounted bytes differ from admitted model')
    run.update(model_loaded=True, model=dict(name=member['name'], size=source.stat().st_size,
                                            sha256=mounted_hash, target=target))
    raw.update(stories_response(dict(package=package, invocation_id=run['invocation_id'], timeout=remaining()),
                                base, ContainerHTTP(call, cid)))
    run['inference_ran'] = raw.get('http_status') == 200 and isinstance(raw.get('response'), dict) and type(raw['response'].get('tokens_predicted')) is int
    run['state'] = 'completed' if run['inference_ran'] else 'failed'


def _ready(call, cid, base):
    # Connection refusal is expected only during startup. No generation request is retried.
    from jiuwenswarm.lab_agent.docker_backend import CommandError
    try:
        wire = call('exec', cid, 'curl', '--silent', '--noproxy', '*', '--max-time', '2', '--max-filesize', '4096',
                    '--write-out', '\\n%{http_code}', base + '/health')
    except CommandError as exc:
        if exc.returncode in (7, 28):
            return False
        raise
    try:
        body, status = wire.rsplit(b'\n', 1)
        if status != b'200':
            return False
        health = json.loads(body)
    except (ValueError, RecursionError):
        raise WorkerError('Engine health endpoint returned an invalid response') from None
    require(isinstance(health, dict) and isinstance(health.get('status'), str),
            'Engine health response must contain a status string')
    return health['status'] == 'ok'


def cleanup(invocation, files):
    name = 'stories-' + invocation
    ids = _docker('ps', '-aq', '--no-trunc', '--filter', 'name=^/' + name + '$', timeout=5).decode().splitlines()
    if not ids:
        return
    cid, = ids
    obj, = json.loads(_docker('inspect', cid, timeout=5))
    require(sha(cid) and obj['Id'] == cid and obj['Name'] == '/' + name and
            obj['Config']['Labels'].get(LABEL) == invocation, 'Cannot establish container ownership')
    try:
        with (files / 'engine.log').open('wb') as out:
            _docker('logs', '--tail', '150', cid, timeout=5, out=out, err_out=out, limit=1 << 20)
    finally:
        _docker('rm', '--force', cid, timeout=10)
    require(not _docker('ps', '-aq', '--no-trunc', '--filter', 'id=' + cid, timeout=5).strip(),
            'Container cleanup could not be verified')


@contextmanager
def attempt_deadline(seconds):
    def stop(signum, _frame):
        raise TimeoutError('Stories execution deadline or service shutdown')
    before = {s: signal.signal(s, stop) for s in (signal.SIGTERM, signal.SIGALRM)}
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        for s, handler in before.items():
            signal.signal(s, handler)


def execution_deadline(binding, task_constraints, contract_limits, thread, work):
    """Keep the first attempt's absolute deadline across preflight retries and process restarts."""
    now = datetime.now(timezone.utc)
    expires = datetime.fromisoformat(binding['expires_at'])
    require(expires.tzinfo is not None, 'Approval expiry requires a timezone')
    seconds = min(binding['total_s'], task_constraints.get('wall_clock_s', binding['total_s']),
                  task_constraints.get('deadline_s', binding['total_s']), contract_limits.get('wall_clock_s', binding['total_s']))
    started_at = now
    if thread['state'] == 'accepted':
        accepted = next(row for row in thread['messages'] if row['sender'] == 'lab' and row['type'] == 'accepted')
        stamp = datetime.fromisoformat(accepted['at'])
        require(stamp.tzinfo is not None, 'Missing acceptance timestamp timezone')
        started_at = min(now, stamp)
    deadline = min(expires, started_at + timedelta(seconds=seconds))
    path = work / 'execution-budget.json'
    if path.exists():
        original = json.loads(path.read_bytes())
        require(original['package_sha256'] == binding['package_sha256'], 'Spool budget identity mismatch')
        deadline = min(deadline, datetime.fromisoformat(original['deadline']))
    else:
        atomic_json(path, dict(package_sha256=binding['package_sha256'], deadline=deadline.isoformat()))
    return time.monotonic() + (deadline - datetime.now(timezone.utc)).total_seconds()


def consume(agent, binding, state):
    rid = binding['request_id']
    require(REQUEST_ID.fullmatch(rid), 'Invalid bound request ID')
    package = agent.mailbox.package(rid)
    thread = agent.mailbox.thread(rid)
    require(request_published(thread) and owned(agent, thread), 'Unpublished request or another consumer owns it')
    spec, member, engine = approved_plan(package, binding)
    profile = package['contract']['document']['target']['profile']
    arm, = package['lab_task']['arms']
    work = state / rid
    files = work / 'files'
    files.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = work / 'attempt.json'
    report_path = work / 'report.json'
    def publish():
        try:
            report = json.loads(report_path.read_bytes())
            paths = {p.name: p for p in files.iterdir() if p.is_file()}
        except (ValueError, OSError) as exc:
            return agent.fail(rid, failure_detail('Saved report could not be read', exc))
        try:
            return agent.report(rid, report, paths)
        except MailboxError:
            if agent.check_report(rid, report, paths):
                return agent.fail(rid, 'Saved report or its evidence failed validation in the worker spool')
            # Ambiguous delivery may have committed. Keep the same envelope for reconciliation.
            raise
    old = json.loads(marker.read_bytes()) if marker.exists() else None
    if old:
        require(old['package_sha256'] == binding['package_sha256'] and
                re.fullmatch('[0-9a-f]{32}', old['invocation_id']), 'Spool identity mismatch')
        if not old.get('clean'):
            cleanup(old['invocation_id'], files)
            atomic_json(marker, dict(old, clean=True))
    if thread['state'] in ('reported', 'failed', 'cancelled', 'rejected'):
        return dict(request_id=rid, state=thread['state'])
    if thread['state'] == 'cancel_requested':
        return agent.cancelled(rid)
    if report_path.is_file():
        return publish()
    if old or thread['state'] == 'running':
        return agent.fail(rid, 'Previous attempt interrupted. Saved evidence retained; inference cannot be replayed.')
    constraints = package['lab_task'].get('constraints', {})
    contract_limits = package['contract']['document'].get('limits', {})
    deadline = execution_deadline(binding, constraints, contract_limits, thread, work)
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('Approved execution deadline exceeded')
        return seconds
    try:
        require(not _docker('ps', '-aq', '--filter', 'label=' + LABEL, timeout=min(8, remaining())).strip(),
                'An earlier worker container requires reconciliation')
        remaining()
        if thread['state'] == 'requested':
            agent.accept(rid, 'Bound token smoke worker on ' + socket.gethostname())
        require(agent.mailbox.thread(rid)['state'] == 'accepted', 'Cannot start from current mailbox state')
    except TimeoutError:
        return agent.fail(rid, 'Token smoke preflight reached its original execution deadline')
    last_check = 0.0
    floor = max(binding['mem_available_floor_bytes'], contract_limits.get('watchdog_available_bytes', 0))
    def guard():
        nonlocal last_check
        remaining()
        if time.monotonic() - last_check < 1:
            return
        require(agent.mailbox.thread(rid)['state'] in ('accepted', 'running'), 'Request cancelled or closed')
        with open('/proc/meminfo') as stream:
            available = next((int(line.split()[1]) * 1024 for line in stream if line.startswith('MemAvailable:')), None)
        require(available is not None, 'Available host memory could not be measured')
        require(available >= floor and (started or available >= contract_limits.get('start_available_bytes', 0)),
                'Available host memory below the approved floor')
        last_check = time.monotonic()
    invocation = uuid.uuid4().hex
    run = dict(request_id=rid, package_id=package['package_id'], contract_sha256=package['contract']['sha256'],
               release_digest=package['release']['digest'], arm=arm,
               request=package['contract']['document']['workload']['requests'][0]['id'],
               invocation_id=invocation, runner='spark-stories/' + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               profile=profile, host=socket.gethostname(), tool='llama-server', evidence_mode='real',
               report_rendering='observed-smoke/1', started_at=utc(), state='failed')
    if attempt := package['lab_task'].get('extensions', {}).get('spark.agent-v1', {}).get('attempt_id'):
        run['attempt_id'] = attempt
    raw = dict(invocation_id=invocation)
    admission = None
    started = False
    evidence_error = None
    try:
        with attempt_deadline(remaining()):
            guard()
            admission = agent.admit(rid, verify=True)
            atomic_json(work / 'admission.json', admission)
            if admission['decision'] != 'admitted':
                return agent.fail(rid, 'Release admission refused; diagnostics retained in the private worker spool')
            atomic_json(work / 'package.json', package)
            guard()
            atomic_json(marker, dict(invocation_id=invocation, package_sha256=binding['package_sha256']))
            started = True
            agent.progress(rid, 'Verified release. Starting the approved token smoke.',
                           dict(invocation_id=invocation, runner=run['runner'], host=run['host']))
            execute(agent, package, admission, spec, member, engine, binding, work, run, raw, remaining, guard)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if not started:
            return agent.fail(rid, failure_detail('Release admission or preflight failed', exc))
        raw['error'] = failure_detail('Token smoke execution failed', exc)
        run['state'] = 'timeout' if isinstance(exc, TimeoutError) else 'failed'
    finally:
        if started:
            try:
                cleanup(invocation, files)
                atomic_json(marker, dict(invocation_id=invocation, package_sha256=binding['package_sha256'], clean=True))
            except (OSError, RuntimeError, ValueError) as exc:
                raw['error'] = ' '.join(filter(None, (raw.get('error'), failure_detail('Cleanup requires operator reconciliation', exc))))
                run['state'] = 'failed'
            run['ended_at'] = utc()
            try:
                atomic_json(files / observed.RAW, raw)
                atomic_json(files / observed.RUNTIME, run)
            except (OSError, ValueError) as exc:
                evidence_error = failure_detail('Attempt evidence could not be written to the worker spool', exc)
    if evidence_error:
        return agent.fail(rid, evidence_error)
    try:
        observed.finalize_report(work / 'package.json', work / 'admission.json', work)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError) as exc:
        return agent.fail(rid, failure_detail('Report finalization failed; attempt evidence retained', exc))
    return publish()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binding', required=True, type=Path, help='Private, operator-issued approval for exactly one request')
    args = parser.parse_args(argv)
    with os.fdopen(os.open(args.binding, os.O_RDONLY | os.O_NOFOLLOW), 'r') as stream:
        info = os.fstat(stream.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_uid in (0, os.geteuid()) and
                not info.st_mode & 0o077 and info.st_size <= 16384, 'Expected a private operator binding')
        binding = json.load(stream)
    for k in ('total_s', 'max_release_bytes', 'mem_available_floor_bytes'):
        require(type(binding[k]) is int and binding[k] > 0, f'Missing positive operator {k}')
    require(type(binding['device']) is int and binding['device'] >= 0 and binding['hostname'] == socket.gethostname(),
            'Approval targets a different device or host')
    lock = Path(binding['host_lock'])
    require(lock.is_absolute() and lock.is_file(), 'Configure the shared physical Spark supervisor lock')
    state = Path(binding['state']).resolve(strict=True)
    state_info = state.stat()
    require(stat.S_ISDIR(state_info.st_mode) and state_info.st_uid in (0, os.geteuid())
            and not state_info.st_mode & 0o022, 'Expected a host-controlled Agent state directory')
    with host_lock(str(lock)):
        agent = LabAgent(mailbox_at(binding['mailbox'], binding['token_file']), binding['lab'], 'command', binding.get('profile', LEGACY_PROFILE),
                         cache=state / 'blobs', state=state / 'agent')
        print(json.dumps(consume(agent, binding, state), indent=2))


if __name__ == '__main__':
    main()
