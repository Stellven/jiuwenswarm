"""Two-machine delivery smoke, factory side: seal a release, send it to the lab manager, read the report.

Runs inside the factory container (or any checkout with PyYAML, jsonschema and rfc8785). Configuration is
environment only (no hosts or paths in this file):

    FACTORY_HOME              factory store (a fresh directory is fine)
    FACTORY_LAB_MANAGER_URL   the lab manager, for example http://<lab tailnet address>:8790
    FACTORY_LAB_TOKEN_FILE    the factory token file
    SMOKE_SOURCE              a git checkout (with a small uncommitted diff) of a public repository
    SMOKE_BASE                the base commit of that diff
    SMOKE_REPOSITORY          the public repository URL holding the base (default llama.cpp upstream)
    SMOKE_RECIPE              lab recipe name (default llama-server-cuda-sm121)
    SMOKE_ENGINE_DIGEST       the engine image digest present on the lab (docker image inspect .Id)
    SMOKE_ENGINE_EXE_SHA256   sha256 of the executable inside it (optional)

    python deploy/factory/smoke_delivery.py init
    python deploy/factory/smoke_delivery.py send <pack dir> <idempotency key>   # prints the transfer
    python deploy/factory/smoke_delivery.py report <request id>                 # prints the stored report fields
    python deploy/factory/smoke_delivery.py done [--keep]                       # removes that throwaway FACTORY_HOME

Single-machine loopback (deploy/factory/smoke.sh runs it in compose.smoke.yaml): the factory container and a
lab manager container with separate volumes; a synthetic two-shard pack (SMOKE_SHARD_MIB per shard, default 2),
no model, no engine, no source tree:

    python deploy/factory/smoke_delivery.py loopback [--keep]   # factory side: send, re-send, change, corrupt
    python deploy/factory/smoke_delivery.py lab-admit [mailbox] # lab side: admit every delivered release, verified

Both print PASS/FAIL lines and exit 1 on any failure. The loopback works in a fresh directory under
FACTORY_HOME and removes it on exit (also on SIGTERM/SIGHUP/SIGINT) unless --keep.

Live Spark delivery uses an explicit JSON configuration and a persistent evidence directory:

    python -m deploy.factory.smoke_delivery live <config.json> <evidence dir>

The configuration supplies contract, manifest, pack_root, layout, executable, launch, workload, arm and
request. The launcher ships the OCI layers and weight pack over authenticated loopback HTTP, then loads
the admitted image on the GPU and runs the selected contract request.
"""
from contextlib import ExitStack, contextmanager
import hashlib
import json
import math
import os
from pathlib import Path
import random
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import NotFound, Store

TASK = 'delivery-smoke'
CONTRACT = 'star-deepseek-v2'


def engine():
    executable = os.environ.get('SMOKE_ENGINE_EXE_SHA256')
    return dict(manifest_digest=os.environ['SMOKE_ENGINE_DIGEST'], platform='linux/arm64', profile='spark-gb10',
                **({'executable': dict(path='/opt/llamacpp/llama-server', sha256=executable)} if executable else {}))


def lab_task(subjects):
    return dict(schema='factory.lab-task/1', lab_task_id='delivery-smoke', purpose='Delivery smoke: admit the release, load nothing.',
                contract=dict(id=CONTRACT), subjects=subjects,
                arms=dict(A=dict(subject='stock'), C3=dict(subject='cache')),
                tests=[dict(id='parity', check='gate_unset_parity', arms=['C3']),
                       dict(id='ttft', measure=['client_ttft_ms'], arms=['A', 'C3'], requests=['p512'])],
                deliverables=dict(files=[dict(name='intake')]))


def launch(first):
    arm = dict(argv=['-m', '{pack}/' + first, '-c', '512', '-ngl', '99'],
               mounts=[dict(role='pack', target='/models', readonly=True)],
               limits=dict(memory_bytes=96 << 30, swap_bytes=0, device_budget_mib=110000))
    return {'A': arm, 'C3': dict(arm, env={'LLAMA_EXPERT_WEIGHT_CACHE': '1'})}


# ---- loopback: one host, two containers, no shared filesystem -------------------------------------------------
LOOP_TASK = 'loopback-smoke'
LOOP_LAUNCH = {'A': dict(argv=['-m', '{pack}/tiny-00001-of-00002.gguf', '-c', '512'], env={},
                         mounts=[dict(role='pack', target='/models', readonly=True)],
                         limits=dict(memory_bytes=1 << 30, swap_bytes=0))}


@contextmanager
def local_mailbox(scratch, host='127.0.0.2', port=5175):
    from jiuwenswarm.factory.lab_http import MailboxServer, RemoteMailbox
    from jiuwenswarm.factory.lab_mailbox import Mailbox

    box = Mailbox(scratch / 'mailbox')
    token = secrets.token_hex(24)
    with MailboxServer((host, port), box, {'factory': token}) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield RemoteMailbox(f'http://{host}:{server.server_port}', token, cache=scratch / 'client-cache'), box
        finally:
            server.shutdown()
            thread.join()


def pinned_release(manager, contract_path, manifest, pack_root, layout, executable, launch, workload, arm, request):
    """Seal a real pack, OCI layout and workload for one measured request."""
    from jiuwenswarm.factory.contract import load
    from jiuwenswarm.factory.lab_manager import contract_view

    contract = load(contract_path)
    view = contract_view(contract)
    task = manager.store.get_task(TASK)
    if task['contract_id'] != str(contract_path):
        raise ValueError('The smoke task must pin the supplied contract')
    spec, = [row for row in contract['workload']['requests'] if row['id'] == request]
    expected = contract['inputs'][spec['input']]['sha256']
    from jiuwenswarm.factory.blobstore import hash_file
    if expected not in {hash_file(path)[0] for path in workload}:
        raise ValueError(f'Workload does not include the contract-pinned prompt for {request}')
    sealed = manager.release(TASK, pack_manifest=manifest, pack_root=pack_root, shard_parts=False,
                             engine=dict(oci_layout=layout, platform='linux/arm64',
                                         requires=dict(profile=view['target']), executable=executable),
                             launch={arm: launch}, workload=workload)
    image = sealed['document']['engine']['manifest']['digest']
    metric = 'prompt_tokens_per_second'
    lab = dict(schema='factory.lab-task/1', lab_task_id=TASK, purpose='Smoke the admitted quantized inference release.',
               contract=dict(id=contract['contract_id']),
               subjects=dict(engine=dict(kind='container_image', identity=dict(id=image))),
               arms={arm: dict(subject='engine')},
               tests=[dict(id='prefill', measure=[metric], arms=[arm], requests=[request]),
                      dict(id='tokens', check='server_token_count', arms=[arm])],
               deliverables=dict(files=[dict(name=name) for name in ('inference.json', 'server.log')]),
               constraints=dict(lab_profile=view['target']))
    composed = manager.compose(TASK, lab, release=sealed['release_digest'])
    return sealed, composed


def live_inference(agent, request_id, admission, output, arm, request):
    """Run a contract-declared smoke request and post the lab report."""
    contract = agent.mailbox.package(request_id)['contract']['document']
    spec, = [row for row in contract['workload']['requests'] if row['id'] == request]
    result = measure_live_inference(agent, request_id, admission, output, arm,
                                    contract['inputs'][spec['input']]['sha256'],
                                    spec['expect']['rendered_prompt_tokens'], spec['params'])
    report = dict(outcome='completed', summary='Generated text with the admitted quantized pack and measured prefill.',
                  results=[dict(test_id='prefill', arm=arm, request=request, metric='prompt_tokens_per_second',
                                value=result['response']['timings']['prompt_per_second'], unit='tokens/s')],
                  checks=[dict(test_id='tokens', arm=arm, check='server_token_count', verdict='pass',
                               detail=f"Model processed {result['response']['timings']['prompt_n']} prompt tokens")])
    agent.report(request_id, report, {'inference.json': output / 'inference.json', 'server.log': output / 'server.log'})


def measure_live_inference(agent, request_id, admission, output, arm, prompt_sha, expected_tokens, params):
    """Run one digest-bound workload with the admitted image, pack and resource guards."""
    from jiuwenswarm.factory import capped_run, release
    from jiuwenswarm.factory.ccs.prefill_batch_sizing.run import parse_log
    from jiuwenswarm.factory.contract import atomic_json

    if admission['decision'] != 'admitted' or admission['request_id'] != request_id:
        raise ValueError('Inference requires an admission for this request')
    package = agent.mailbox.package(request_id)
    document = package['release']['document']
    spec, engine = document['launch']['arms'][arm], document['engine']
    limits = spec['limits']
    if limits['swap_bytes'] != 0 or not all(limits[k] > 0 for k in ('memory_bytes', 'device_budget_mib', 'gpus')):
        raise ValueError('Live inference requires GPU, memory, device budget and zero swap limits')
    mount, = spec['mounts']
    if mount['role'] != 'pack' or not mount['readonly']:
        raise ValueError('Live inference requires one read-only pack mount')
    asset, = [row for row in admission['workload'] if row['sha256'] == prompt_sha]
    store = agent.blob_store()
    prompt = store.path(asset['sha256']).read_text(encoding='utf-8')
    image_layout = release.oci_view(store, engine, 'oci-' + admission['admission_id'])
    load_log = release.load_oci(image_layout)
    (output / 'image-load.log').write_text(load_log, encoding='utf-8')
    image_id, = [line.split(': ', 1)[1] for line in load_log.splitlines() if line.startswith('Loaded image ID: ')]
    image = release._docker_image(image_id)
    if (image_id != engine['manifest']['digest'] or not image
            or image['Architecture'] != engine['platform']['architecture']):
        raise ValueError('Docker did not load the admitted platform image')

    probe = capped_run.machine({}, output)
    if not probe['ok'] or capped_run._gpu_apps(strict=True):
        raise RuntimeError(f'GPU launch admission failed: {probe}')
    exe = engine['executable']
    argv = [arg.replace('{pack}', mount['target']) for arg in spec['argv']]
    if argv[argv.index('--host') + 1] != '127.0.0.1' or argv[argv.index('--port') + 1] != '5175':
        raise ValueError('The admitted launch must listen on container loopback port 5175')
    if argv[argv.index('-m') + 1] != mount['target'] + '/' + admission['pack']['first']:
        raise ValueError('The admitted launch does not name the first admitted shard')
    name = 'factory-live-' + secrets.token_hex(8)
    command = ['docker', 'run', '-d', '--name', name, '--pull=never', '--network=none', '--read-only',
               '--no-healthcheck', '--cap-drop=ALL', '--security-opt=no-new-privileges',
               '--memory', str(limits['memory_bytes']), '--memory-swap', str(limits['memory_bytes']),
               '--gpus', str(limits['gpus']), '--mount', f'type=bind,src={admission["pack"]["view"]},dst={mount["target"]},readonly']
    for key, value in spec.get('env', {}).items():
        command.extend(('-e', f'{key}={value}'))
    command.extend(('--entrypoint', '/bin/sh', image_id, '-ec',
                    'printf "%s  %s\\n" "$1" "$2" | sha256sum -c; shift; exec "$@"',
                    'factory-live', exe['sha256'], exe['path'], *argv))
    started = time.monotonic()
    atomic_json(output / 'launch.json', dict(command=command, machine=probe, image=image))
    subprocess.run(command, check=True, capture_output=True, text=True, timeout=60)

    def watch():
        available = capped_run._meminfo()['MemAvailable']
        if available < capped_run.FLOOR_GIB << 30:
            raise RuntimeError(f'Host memory below the {capped_run.FLOOR_GIB} GiB guard')
        return available

    def call(path, body, timeout):
        from concurrent.futures import ThreadPoolExecutor, TimeoutError

        cmd = ['docker', 'exec', '-i', name, 'curl', '--fail-with-body', '-sS', '--max-time', str(timeout)]
        if body is not None:
            cmd += ['-H', 'Content-Type: application/json', '--data-binary', '@-']
        payload = json.dumps(body) if body is not None else None
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(subprocess.run, [*cmd, 'http://127.0.0.1:5175' + path],
                                 input=payload, text=True, capture_output=True, timeout=timeout + 5)
            while True:
                try:
                    result = future.result(timeout=2)
                    break
                except TimeoutError:
                    try:
                        samples.append(watch())
                    except RuntimeError:
                        subprocess.run(['docker', 'kill', name], check=True, capture_output=True, timeout=15)
                        raise
        if result.returncode:
            raise RuntimeError(f'{path}: {result.stderr.strip()} {result.stdout[:200]}')
        return json.loads(result.stdout)

    log = output / 'server.log'
    try:
        samples = [watch()]
        while True:
            state = subprocess.check_output(['docker', 'inspect', '--format', '{{.State.Running}}', name],
                                            text=True, timeout=15).strip()
            if state != 'true' or time.monotonic() - started > 900:
                raise RuntimeError(f'Engine did not become ready (running={state})')
            try:
                if call('/health', None, 3)['status'] == 'ok':
                    break
            except RuntimeError as error:
                if not str(error).startswith('/health:'):
                    raise
            samples.append(watch())
            time.sleep(2)
        ready = time.monotonic() - started
        before = subprocess.check_output(['docker', 'logs', name], stderr=subprocess.STDOUT, text=True, timeout=30)
        observed = parse_log(before)
        if (observed['n_batch'], observed['n_ubatch']) != tuple(int(argv[argv.index(flag) + 1]) for flag in ('-b', '-ub')):
            raise ValueError('The measured server batch and microbatch differ from launch')
        device = observed['device_mib']
        if not all(device.get(key, 0) > 0 for key in ('model', 'kv', 'compute')) or sum(device.values()) > limits['device_budget_mib']:
            raise ValueError(f'Missing device buffers or over budget: {device}')
        rendered = call('/apply-template', dict(messages=[dict(role='user', content=prompt)],
                                                chat_template_kwargs=params['chat_template_kwargs']), 30)['prompt']
        tokens = call('/tokenize', dict(content=rendered, add_special=True, parse_special=True), 30)['tokens']
        if len(tokens) != expected_tokens:
            raise ValueError(f'Template rendered {len(tokens)} tokens, expected {expected_tokens}')
        response = call('/completion', dict(prompt=tokens, temperature=params['temperature'], seed=params['seed'],
                                            cache_prompt=False, n_predict=params['n_predict']), 900)
        timings = response['timings']
        rate = timings['prompt_per_second']
        result = dict(admission_id=admission['admission_id'], image_id=image_id, launch_digest=admission['launch_digest'],
                      pack_sha256=admission['pack']['sha256'], prompt_sha256=prompt_sha,
                      ready_seconds=ready, observed=observed, min_available_bytes=min(samples), response=response)
        atomic_json(output / 'inference.json', result)
        if (timings['prompt_n'] != expected_tokens or timings['predicted_n'] <= 0
                or not response['content'].strip() or not math.isfinite(rate) or rate <= 0):
            raise ValueError('Completion did not produce text and finite prefill timing for the pinned prompt')
    finally:
        try:
            with log.open('w', encoding='utf-8') as stream:
                subprocess.run(['docker', 'logs', name], stdout=stream, stderr=subprocess.STDOUT, check=True, timeout=30)
        finally:
            subprocess.run(['docker', 'rm', '-f', name], capture_output=True, check=True, timeout=30)
    return result


def live_delivery(config_path, output):
    from jiuwenswarm.factory.contract import atomic_json
    from jiuwenswarm.factory.lab_agent import LabAgent

    config = json.loads(Path(config_path).read_text(encoding='utf-8'))
    contract = Path(config.pop('contract')).resolve()
    output = Path(output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    home = output / 'factory'
    with (patch.dict(os.environ, FACTORY_HOME=str(home)), Store(home) as store,
          local_mailbox(output) as (remote, box)):
        manager = LabManager(store, mailbox=remote, route='mailbox')
        try:
            store.get_task(TASK)
        except NotFound:
            store.create_task(dict(task_id=TASK, objective='Live quantized delivery smoke', contract_id=str(contract)))
        sealed, package = pinned_release(manager, contract, **config)
        atomic_json(output / 'release.json', sealed)
        atomic_json(output / 'package.json', package)
        print(f'Sealed {sealed["release_digest"]} ({sealed["bytes"]} bytes)', flush=True)
        sent = manager.send(TASK, package['package_id'], 'pinned-' + sealed['release_digest'])
        atomic_json(output / 'transfer.json', sent)
        request_id = sent['request_id']
        agent = LabAgent(box, 'spark-live-delivery', 'command', state=output / 'lab')
        state = box.thread(request_id)['state']
        if state == 'requested':
            agent.accept(request_id, 'Capped live engine smoke')
        elif state != 'accepted':
            raise RuntimeError(f'{request_id} is {state}; use a fresh evidence directory for another run')
        try:
            admission = agent.admit(request_id)
            atomic_json(output / 'admission.json', admission)
            if admission['decision'] != 'admitted':
                raise RuntimeError(f'Release admission refused: {admission["problems"]}')
            agent.progress(request_id, 'Admitted release and starting capped engine')
            live_inference(agent, request_id, admission, output, config['arm'], config['request'])
        except BaseException as error:
            agent.fail(request_id, str(error)[:400])
            raise
        result = manager.report(TASK, request_id)
        atomic_json(output / 'factory-report.json', result)
        report = result.get('report') or {}
        if not report.get('valid') or report.get('verdict') != 'pass':
            raise RuntimeError(f'Factory rejected the live report: {report.get("problems")}')
        print(f'PASS {request_id} {report["admission_id"]}', flush=True)
    return 0


class Checks:
    def __init__(self):
        self.rows = []

    def __call__(self, ok, title, detail=''):
        self.rows.append((bool(ok), title))
        print(f'{"PASS" if ok else "FAIL"}  {title}' + (f'  ({detail})' if detail else ''), flush=True)
        return ok

    def exit_code(self):
        return 0 if self.rows and all(ok for ok, _ in self.rows) else 1


def write_shard(path, size, seed):
    """Deterministic incompressible bytes: a shard changes only when its seed does."""
    rng = random.Random(seed)
    with path.open('wb') as out:
        out.write(b'GGUF')
        left = size - 4
        while left > 0:
            block = rng.randbytes(min(left, 1 << 20))
            out.write(block)
            left -= len(block)
    return path


def terminate_on_signals():
    """SIGTERM/SIGHUP unwind like Ctrl-C, so every finally (scratch removal) runs."""
    def stop(signum, frame):
        raise KeyboardInterrupt(f'signal {signum}')
    for sig in (signal.SIGTERM, getattr(signal, 'SIGHUP', None)):
        if sig is not None:
            signal.signal(sig, stop)


def loopback(keep=False, *, mailbox=None):
    from jiuwenswarm.factory import release as rel
    from jiuwenswarm.factory.lab_http import RemoteError
    check = Checks()
    base = Path(os.environ.get('FACTORY_HOME') or tempfile.gettempdir())
    base.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix='factory-scratch-loopback-', dir=base))
    shard = int(float(os.environ.get('SMOKE_SHARD_MIB', '2')) * (1 << 20))
    started = time.monotonic()
    resources = ExitStack()
    try:
        store = resources.enter_context(Store(scratch / 'factory'))
        with patch.dict(os.environ, FACTORY_LAB_CACHE=str(scratch / 'lab-cache')):
            manager = LabManager(store, mailbox=mailbox)
        check(manager.route == 'mailbox' and str(manager.mailbox.root).startswith('http'),
              'the factory reaches the lab manager over HTTP only', manager.mailbox.root)
        store.create_task(dict(task_id=LOOP_TASK, objective='loopback delivery smoke', contract_id=CONTRACT))
        pack = scratch / 'pack'
        pack.mkdir()
        files = [write_shard(pack / 'tiny-00001-of-00002.gguf', shard, 1),
                 write_shard(pack / 'tiny-00002-of-00002.gguf', shard, 2)]
        subjects = dict(stock=dict(kind='stock', identity=dict(name='stock llama.cpp')),
                        cache=dict(kind='native_build', identity=dict(executable_sha256='e' * 64)))

        def deliver(key):
            sealed = manager.release(LOOP_TASK, pack_files=files, launch=LOOP_LAUNCH)
            composed = manager.compose(LOOP_TASK, lab_task(subjects), release=sealed['release_digest'])
            t0 = time.monotonic()
            sent = manager.send(LOOP_TASK, composed['package_id'], key)
            seconds = time.monotonic() - t0
            transfer = sent.get('transfer') or {}
            print(json.dumps(dict(key=key, request=sent['request_id'], release=sealed['release_digest'][:16],
                                  blobs=sealed['blobs'], bytes=sealed['bytes'], sent_bytes=transfer.get('sent_bytes'),
                                  skipped=transfer.get('skipped'), send_s=round(seconds, 3))), flush=True)
            return sealed, transfer

        sealed, first = deliver('first')
        total = sum(row['size'] for row in rel.blobs(sealed['document']))
        check(first.get('sent_bytes') == total and first.get('skipped') == 0,
              'first send moves every blob once', f'{first.get("sent_bytes")} of {total} bytes')
        _, again = deliver('second')
        check(again.get('sent_bytes') == 0 and again.get('skipped') == sealed['blobs'],
              're-send of the same release moves 0 bytes', f'{again.get("skipped")} blobs skipped')
        write_shard(files[1], shard, 3)
        _, third = deliver('third')
        check(third.get('sent_bytes') == files[1].stat().st_size and len(third.get('sent') or []) == 1,
              'one changed shard moves exactly that shard', f'{third.get("sent_bytes")} bytes')

        # A blob whose bytes differ from the digest its release names is refused by the lab manager.
        mailbox = manager.mailbox
        claimed = b'x' * 4096
        fake = dict(sha256=hashlib.sha256(claimed).hexdigest(), size=len(claimed), name='bad.gguf')
        request = 'labreq-' + hashlib.sha256(scratch.name.encode()).hexdigest()[:24]
        mailbox.open_request(request, dict(schema='factory.lab-package/1', release=dict(digest='0' * 64, document=dict(
            schema=rel.SCHEMA, workload=dict(assets=[dict(name='bad.gguf', sha256=fake['sha256'], size=len(claimed))])))))
        bad = scratch / 'bad.gguf'
        bad.write_bytes(b'y' * len(claimed))
        detail = 'the upload was accepted'
        try:
            mailbox.blob_upload(request, fake, bad)
            refused = False
        except RemoteError as error:
            refused, detail = True, str(error)[:120]
        check(refused, 'the factory client will not send bytes that miss their digest', detail)
        # The lab manager itself: the same wrong bytes put straight on the wire, past the client check.
        import http.client
        connection = http.client.HTTPConnection(mailbox.host, mailbox.port, timeout=30)
        try:
            connection.request('PUT', f'{mailbox.base}/v1/requests/{request}/blobs/{fake["sha256"]}?size={len(claimed)}&offset=0',
                               body=bad.read_bytes(), headers=dict(mailbox._headers(), **{'Content-Length': str(len(claimed))}))
            response = connection.getresponse()
            status, body = response.status, response.read()[:160].decode(errors='replace')
        finally:
            connection.close()
        still_missing = [row['sha256'] for row in mailbox.blobs_missing(request, [fake])] == [fake['sha256']]
        check(status >= 400 and still_missing, 'the lab manager refuses a corrupted blob and never installs it',
              f'HTTP {status}: {body}')
        print(json.dumps(dict(loopback_s=round(time.monotonic() - started, 2), shard_bytes=shard)), flush=True)
    except Exception as error:  # a failure is a FAIL line as well as a traceback
        import traceback
        traceback.print_exc()
        check(False, f'loopback raised {type(error).__name__}', str(error)[:200])
    finally:
        resources.close()
        if keep:
            print(f'kept {scratch}')
        else:
            shutil.rmtree(scratch, ignore_errors=True)
    return check.exit_code()


def lab_admit(mailbox_dir, keep=False):
    """Lab side: every request that carries a sealed release is admitted after verifying every blob.

    Unless ``keep``, the read-only pack views it made are dropped and the lab-agent state is removed;
    the mailbox itself belongs to the lab manager (the loopback removes its volume)."""
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    check = Checks()
    mailbox = Mailbox(mailbox_dir)
    views = set()
    state = tempfile.mkdtemp(prefix='factory-scratch-lab-agent-')
    try:
        agent = LabAgent(mailbox, 'smoke-lab', 'command', None, state=state)
        delivered = []
        for request in mailbox.requests():
            package = mailbox.package(request)
            if package.get('release') and package.get('package_id'):
                delivered.append(request)
        check(len(delivered) == 3, 'the lab manager holds the three delivered requests', f'{len(delivered)} found')
        for request in delivered:
            try:
                receipt = agent.admit(request, verify=True)
            except Exception as error:
                receipt = dict(decision='error', problems=[f'{type(error).__name__}: {error}'])
            check(receipt['decision'] == 'admitted', f'{request}: admitted after verifying every blob',
                  '; '.join(receipt.get('problems') or [])[:300])
            view = (receipt.get('pack') or {}).get('view')
            if view:
                views.add(Path(view).name)
    finally:
        if keep:
            print(f'kept {state} and views {sorted(views)}')
        else:
            for name in views:
                agent.blob_store().drop_view(name)
            shutil.rmtree(state, ignore_errors=True)
    return check.exit_code()


def done(keep):
    """Two-machine smoke, factory side: remove the throwaway FACTORY_HOME that init/send/report used."""
    home = Path(os.environ['FACTORY_HOME']).resolve()
    if not (home / 'smoke-source.json').is_file():
        raise SystemExit(f'{home} holds no delivery smoke (smoke-source.json); refusing to remove it')
    if keep:
        print(f'kept {home}')
        return 0
    shutil.rmtree(home)
    print(f'removed {home}')
    return 0


def main(argv=None):
    argv = argv or sys.argv[1:]
    if argv and argv[0] == 'live':
        if len(argv) != 3:
            raise SystemExit('live <config.json> <evidence dir>')
        terminate_on_signals()
        return live_delivery(*argv[1:])
    if argv and argv[0] in {'loopback', 'lab-admit', 'done'}:
        terminate_on_signals()
        keep = '--keep' in argv
        rest = [a for a in argv[1:] if a != '--keep']
        if argv[0] == 'loopback':
            return loopback(keep)
        if argv[0] == 'done':
            return done(keep)
        return lab_admit(rest[0] if rest else '/var/lib/lab/mailbox', keep)
    home = Path(os.environ['FACTORY_HOME'])
    store = Store(home)
    manager = LabManager(store)
    if argv[0] == 'init':
        try:
            store.get_task(TASK)
        except NotFound:
            store.create_task(dict(task_id=TASK, objective='two-machine delivery smoke', contract_id=CONTRACT))
        shipped = manager.source_bundle(TASK, os.environ['SMOKE_SOURCE'], os.environ['SMOKE_BASE'],
                                        os.environ.get('SMOKE_RECIPE', 'llama-server-cuda-sm121'),
                                        repository=os.environ.get('SMOKE_REPOSITORY', 'https://github.com/ggml-org/llama.cpp'))
        (home / 'smoke-source.json').write_text(json.dumps(shipped))
        print(json.dumps(dict(route=manager.route, source_sha256=shipped['sha256'], source_bytes=shipped['size'])))
        return 0
    shipped = json.loads((home / 'smoke-source.json').read_text())
    if argv[0] == 'send':
        files = sorted(Path(argv[1]).glob('*.gguf'))
        started = time.monotonic()
        sealed = manager.release(TASK, source_artifact=shipped['artifact_id'], pack_files=files, engine=engine(),
                                 launch=launch(files[0].name))
        seal_s = time.monotonic() - started
        subjects = dict(stock=dict(kind='container_image', identity=dict(id=os.environ['SMOKE_ENGINE_DIGEST'])),
                        cache=shipped['subject'])
        composed = manager.compose(TASK, lab_task(subjects), release=sealed['release_digest'])
        started = time.monotonic()
        sent = manager.send(TASK, composed['package_id'], argv[2])
        print(json.dumps(dict(release=sealed['release_digest'], blobs=sealed['blobs'], bytes=sealed['bytes'],
                              seal_s=round(seal_s, 2), send_s=round(time.monotonic() - started, 2),
                              request=sent['request_id'], transfer=sent.get('transfer'))))
        return 0
    if argv[0] == 'report':
        got = manager.report(TASK, argv[1])
        values = got.get('report') or {}
        keys = ('request_id', 'package_id', 'contract_sha256', 'release_digest', 'admission_id', 'admitted_image',
                'admitted_executable_sha256', 'admitted_pack_sha256', 'admitted_launch_digest', 'verdict', 'valid', 'problems')
        print(json.dumps({k: values.get(k) for k in keys} | dict(state=got['state']), indent=1))
        return 0
    raise SystemExit('init | send <pack dir> <key> | report <request id> | done | loopback | lab-admit')


if __name__ == '__main__':
    sys.exit(main())
