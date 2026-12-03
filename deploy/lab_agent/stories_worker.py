"""One operator-bound Stories invocation through the Factory mailbox on DGX Spark."""
import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import time
import uuid

from deploy.lab_agent.workload_client import stories_response
from jiuwenswarm.factory import lab_observed_report as observed
from jiuwenswarm.factory import release
from jiuwenswarm.factory.contract import atomic_json
from jiuwenswarm.factory.lab_agent import LabAgent, owned
from jiuwenswarm.factory.lab_mailbox import REQUEST_ID, canonical, request_published
from jiuwenswarm.lab_agent.assets import require, sha
from jiuwenswarm.lab_agent.docker_backend import DOCKER, _command, _docker, utc
from jiuwenswarm.lab_agent.muk_worker import mailbox_at
from jiuwenswarm.lab_agent.service import host_lock

LABEL = 'org.jiuwenswarm.lab.stories-attempt'
PARAMS = dict(prompt='Once upon a time', seed=42, temperature=0, n_predict=12)


def approved_plan(package, binding):
    """Validate the exact operator-approved package before any transfer or Docker call."""
    require(sha(binding['package_sha256']) and
            hashlib.sha256(canonical(package).encode()).hexdigest() == binding['package_sha256'],
            'Package differs from the operator grant')
    doc = package['release']['document']
    contract = package['contract']['document']
    task = package['lab_task']
    require(package['contract']['id'] == observed.STORY and contract['target']['profile'] == 'spark-gb10'
            and list(task['arms']) == ['candidate'] and set(doc['launch']['arms']) == {'candidate'}
            and len(contract['workload']['requests']) == 1 and contract['workload']['requests'][0]['params'] == PARAMS,
            'Expected the original single-arm Stories smoke')
    spec = doc['launch']['arms']['candidate']
    mount = dict(role='pack', target='/fixture.gguf', readonly=True)
    argv = ['-m', mount['target'], '-ngl', '99', '-c', '128', '-t', '2', '--host', '127.0.0.1', '--port', '8080']
    require(spec['argv'] == argv and not spec.get('env') and spec['mounts'] == [mount]
            and spec['limits'] == dict(memory_bytes=1 << 30, swap_bytes=0, cpus=2)
            and contract['workload']['tool'] == 'llama-server'
            and [mount['target'] if x == '{model}' else x for x in contract['workload']['argv']] == argv
            and set(doc) <= {'schema', 'pack', 'engine', 'launch', 'contract', 'run_record', 'workload'}
            and not doc.get('workload', {}).get('assets') and not task.get('steps')
            and len(task['tests']) == 1 and task['tests'][0].get('check') == 'tokens_present'
            and task['tests'][0].get('measure') == ['generated_tokens'],
            'Unsupported Stories launch, limits or test plan')
    model, = doc['pack']['members']
    require((model['name'], model['size'], model['sha256']) == (
        'stories260K.gguf', 1185376, '270cba1bd5109f42d03350f60406024560464db173c0e387d91f0426d3bd256d'),
        'The real Stories260K model is required')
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
            and host['ReadonlyRootfs'] and host['NanoCpus'] % 1000000000 == 0 and host['MemorySwap'] == host['Memory']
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
    require(inventory.split(',')[0].strip() == 'NVIDIA GB10', 'Wrong Spark GPU')
    for query, expected in [('--query-compute-apps=pid', ''), ('--query-gpu=utilization.gpu', '0')]:
        value = _command(['nvidia-smi', '-i', str(device), query, '--format=csv,noheader,nounits'],
                         timeout=remaining()).decode().strip()
        require(value == expected, 'Reserved GPU is busy or its state is unavailable')
    run['gpu_inventory'] = inventory
    executable = engine['executable']['path']
    # The unique name and ownership label are durable before Docker receives create.
    limits = spec['limits']
    cid = call('create', '--name', name, '--label', LABEL + '=' + run['invocation_id'], '--pull=never',
               '--network', 'none', '--read-only', '--security-opt', 'no-new-privileges', '--cap-drop', 'ALL',
               '--gpus', 'device=' + str(device), '--memory', str(limits['memory_bytes']),
               '--memory-swap', str(limits['memory_bytes']), '--cpus', str(limits['cpus']), '--pids-limit', '256',
               '--log-driver', 'json-file', '--log-opt', 'max-size=1m', '--log-opt', 'max-file=1',
               '--mount', f"type=bind,src={source},dst=/fixture.gguf,readonly",
               image_id, *spec['argv']).decode().strip()
    require(sha(cid), 'Invalid created container ID')
    run['container_id'] = cid
    call('start', cid)
    obj, = json.loads(call('inspect', cid))
    run['launch'] = actual_launch(obj, spec, source, image_id, executable, device)
    run['engine_started'] = True
    run['engine_pid'] = obj['State']['Pid']
    run['executable_sha256'] = call('exec', cid, 'sha256sum', '/proc/1/exe').decode().split()[0]
    require(run['executable_sha256'] == engine['executable']['sha256'], 'Running executable digest mismatch')
    while not _ready(call, cid):
        require(json.loads(call('inspect', cid))[0]['State']['Running'], 'Engine exited before readiness')
        time.sleep(min(0.2, remaining()))
    run['ready'] = True
    maps = call('exec', cid, 'cat', '/proc/1/maps').decode().splitlines()
    mapped = [line for line in maps if line.split()[-1] == '/fixture.gguf']
    require(mapped, 'Engine model mapping was not observed')
    (files / 'model-mapping.log').write_text('\n'.join(mapped) + '\n')
    mounted_hash = call('exec', cid, 'sha256sum', '/fixture.gguf').decode().split()[0]
    require(mounted_hash == model_digest, 'Mounted bytes differ from admitted model')
    run.update(model_loaded=True, model=dict(name=member['name'], size=source.stat().st_size,
                                            sha256=mounted_hash, target='/fixture.gguf'))
    raw.update(stories_response(dict(package=package, invocation_id=run['invocation_id'], timeout=remaining()),
                                'http://127.0.0.1:8080', ContainerHTTP(call, cid)))
    run['inference_ran'] = raw.get('http_status') == 200 and isinstance(raw.get('response'), dict) and type(raw['response'].get('tokens_predicted')) is int
    run['state'] = 'completed' if run['inference_ran'] else 'failed'


def _ready(call, cid):
    # Connection refusal is expected only during startup. No generation request is retried.
    from jiuwenswarm.lab_agent.docker_backend import CommandError
    try:
        wire = call('exec', cid, 'curl', '--silent', '--noproxy', '*', '--max-time', '2', '--max-filesize', '4096',
                    '--write-out', '\\n%{http_code}', 'http://127.0.0.1:8080/health')
        body, status = wire.rsplit(b'\n', 1)
        return status == b'200' and json.loads(body).get('status') == 'ok'
    except CommandError as exc:
        if exc.returncode in (7, 28):
            return False
        raise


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


def consume(agent, binding, state):
    rid = binding['request_id']
    require(REQUEST_ID.fullmatch(rid), 'Invalid bound request ID')
    package = agent.mailbox.package(rid)
    thread = agent.mailbox.thread(rid)
    require(request_published(thread) and owned(agent, thread), 'Unpublished request or another consumer owns it')
    spec, member, engine = approved_plan(package, binding)
    work = state / rid
    files = work / 'files'
    files.mkdir(parents=True, exist_ok=True, mode=0o700)
    marker = work / 'attempt.json'
    report_path = work / 'report.json'
    def publish():
        return agent.report(rid, json.loads(report_path.read_bytes()),
                            {p.name: p for p in files.iterdir() if p.is_file()})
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
    expires = datetime.fromisoformat(binding['expires_at'])
    require(expires.tzinfo is not None, 'Approval expiry requires a timezone')
    limit = min(binding['total_s'], package['lab_task'].get('constraints', {}).get('wall_clock_s', binding['total_s']),
                package['contract']['document'].get('limits', {}).get('wall_clock_s', binding['total_s']),
                (expires - datetime.now(timezone.utc)).total_seconds())
    require(limit > 0, 'Approval expired')
    require(not _docker('ps', '-aq', '--filter', 'label=' + LABEL).strip(),
            'An earlier Stories container requires reconciliation')
    if thread['state'] == 'requested':
        agent.accept(rid, 'Bound Stories worker on ' + socket.gethostname())
    require(agent.mailbox.thread(rid)['state'] == 'accepted', 'Cannot start from current mailbox state')
    deadline = time.monotonic() + limit
    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError('Stories execution deadline exceeded')
        return seconds
    last_check = 0.0
    def guard():
        nonlocal last_check
        remaining()
        if time.monotonic() - last_check < 1:
            return
        require(agent.mailbox.thread(rid)['state'] in ('accepted', 'running'), 'Request cancelled or closed')
        with open('/proc/meminfo') as stream:
            available = next(int(line.split()[1]) * 1024 for line in stream if line.startswith('MemAvailable:'))
        require(available >= binding['mem_available_floor_bytes'], 'Host memory below operator floor')
        last_check = time.monotonic()
    invocation = uuid.uuid4().hex
    run = dict(request_id=rid, package_id=package['package_id'], contract_sha256=package['contract']['sha256'],
               release_digest=package['release']['digest'], arm='candidate',
               request=package['contract']['document']['workload']['requests'][0]['id'],
               invocation_id=invocation, runner='spark-stories/' + hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
               profile='spark-gb10', host=socket.gethostname(), tool='llama-server', evidence_mode='real',
               report_rendering='observed-smoke/1', started_at=utc(), state='failed')
    raw = dict(invocation_id=invocation)
    admission = None
    started = False
    try:
        with attempt_deadline(limit):
            guard()
            admission = agent.admit(rid, verify=True)
            if admission['decision'] != 'admitted':
                return agent.fail(rid, 'Stories release admission failed', admission['problems'])
            atomic_json(work / 'package.json', package)
            atomic_json(work / 'admission.json', admission)
            guard()
            atomic_json(marker, dict(invocation_id=invocation, package_sha256=binding['package_sha256']))
            started = True
            agent.progress(rid, 'Verified release. Starting the exact approved Stories invocation.',
                           dict(invocation_id=invocation, runner=run['runner'], host=run['host']))
            execute(agent, package, admission, spec, member, engine, binding, work, run, raw, remaining, guard)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        if not started:
            return agent.fail(rid, 'Stories admission or preflight failed', [str(exc)[:1000]])
        raw['error'] = f'{type(exc).__name__}: {str(exc)[:1000]}'
        run['state'] = 'timeout' if isinstance(exc, TimeoutError) else 'failed'
    finally:
        if started:
            try:
                cleanup(invocation, files)
                atomic_json(marker, dict(invocation_id=invocation, package_sha256=binding['package_sha256'], clean=True))
            except (OSError, RuntimeError, ValueError) as exc:
                raw['error'] = (raw.get('error', '') + ' Cleanup requires operator reconciliation: ' + str(exc))[:1600]
                run['state'] = 'failed'
            run['ended_at'] = utc()
            atomic_json(files / observed.RAW, raw)
            atomic_json(files / observed.RUNTIME, run)
    observed.main(['--package', str(work / 'package.json'), '--admission', str(work / 'admission.json'),
                   '--output', str(work)])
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
    require(state.is_dir() and not state.stat().st_mode & 0o022, 'Expected a private Agent state directory')
    with host_lock(str(lock)):
        agent = LabAgent(mailbox_at(binding['mailbox'], binding['token_file']), binding['lab'], 'command', 'spark-gb10',
                         cache=state / 'blobs', state=state / 'agent')
        print(json.dumps(consume(agent, binding, state), indent=2))


if __name__ == '__main__':
    main()
