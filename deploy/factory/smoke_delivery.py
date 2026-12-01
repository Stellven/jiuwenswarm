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
"""
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import random
import shutil
import signal
import sys
import tempfile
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
