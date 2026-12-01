#!/usr/bin/env python3
"""Run the factory's offline demos. Add --live for the Codex scheduler repair drill."""
import argparse
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from functools import partial
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def clean_factory_environment():
    return {key: value for key, value in os.environ.items()
            if not key.startswith(('FACTORY_', 'JIUWENSWARM_', 'CCV2_', 'JOBQ_'))}


# Some factory modules read settings at import time (e.g. blobstore's transfer parallelism).
with patch.dict(os.environ, clean_factory_environment(), clear=True):
    from deploy.factory import smoke_delivery
    from jiuwenswarm.factory import lab_http, pack_parts, release
    from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.store import Store
    from scripts.factory import drill_repair


def run_script(scratch, script, *args):
    proc = subprocess.run([sys.executable, str(ROOT / 'scripts/factory' / script), *args],
                          cwd=scratch, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    if proc.returncode:
        print(proc.stdout, end='')
        raise RuntimeError(f'{script} exited {proc.returncode}')


@contextmanager
def local_mailbox(scratch):
    box = Mailbox(scratch / 'mailbox')
    token = secrets.token_hex(24)
    with lab_http.MailboxServer(('127.0.0.1', 0), box, {'factory': token}) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            remote = lab_http.RemoteMailbox(f'http://127.0.0.1:{server.server_port}', token,
                                            cache=scratch / 'client-cache')
            yield remote, box
        finally:
            server.shutdown()
            thread.join()


def delivery(scratch):
    with local_mailbox(scratch) as (remote, box):
        if smoke_delivery.loopback(mailbox=remote):
            raise RuntimeError('delivery loopback failed')
        if smoke_delivery.lab_admit(box.root):
            raise RuntimeError('lab release admission failed')


def cut_upload(remote, request, path, part):
    """Stop the real sender as soon as the server acknowledges one chunk of the data part."""
    class TransferCut(Exception):
        pass

    def stop_after_chunk(name, offset, size):
        if not 0 < offset < size:
            raise RuntimeError(f'expected a partial upload of {name}, got {offset} of {size} bytes')
        raise TransferCut(offset)

    source = pack_parts.Slice(path, part['offset'], part['size'])
    with patch.object(lab_http, 'CHUNK', 8 << 10):
        try:
            remote.blob_upload(request, part, source, progress=stop_after_chunk)
        except TransferCut as error:
            return error.args[0]
    raise RuntimeError('transfer completed before the simulated cut')


def pack_resend(scratch):
    """Interrupt a part upload after its first acknowledged chunk, then send the release again."""
    task = 'resend'
    with local_mailbox(scratch) as (remote, box), Store(scratch / 'factory') as store:
        store.create_task(dict(task_id=task, objective='resend synthetic GGUF shards',
                               contract_id='star-deepseek-v2'))
        manager = LabManager(store, remote, route='mailbox')

        received = set()

        def send(key, paths, *, cut=False, headers_only=False):
            sealed = manager.release(task, pack_files=paths, shard_parts=True)
            document = sealed['document']
            package = dict(schema='factory.lab-package/1', release=dict(digest=sealed['release_digest'],
                                                                        document=document))
            request = 'labreq-' + secrets.token_hex(12)
            remote.open_request(request, package)
            staged = 0
            if cut:
                part = document['pack']['members'][1]['parts'][1]
                staged = cut_upload(remote, request, paths[1], part)

            # This demo seals every shard with parts. Count each new part and each
            # other release blob once, including any new run record or workload.
            blobs = release.blobs(document, parts=True)
            expected = {row['sha256']: row['size'] for row in blobs
                        if row['role'] != 'pack' and row['sha256'] not in received}
            moved = manager._push_release(task, request, package)
            check_transfer(key, moved, sum(expected.values()) - staged)
            sent = {row['sha256'] for row in moved['sent']}
            if sent != expected.keys():
                raise RuntimeError(f'{key} transferred unexpected blobs: {sent ^ expected.keys()}')
            if headers_only:
                parts = {row['sha256'] for row in blobs if row['role'] == 'pack-part'}
                headers = {m['parts'][0]['sha256'] for m in document['pack']['members']}
                if sent & parts != headers:
                    raise RuntimeError(f'{key} did not send exactly the changed pack headers: {moved}')
            admitted = release.admit(document, sealed['release_digest'], box.blobs, verify=True)
            if admitted['decision'] != 'admitted':
                raise RuntimeError(f'{key} admission failed: {admitted["problems"]}')
            received.update(row['sha256'] for row in blobs)

        layout = wpc_gguf_fixture.layout(expert_type='q2_k')
        prefix = scratch / 'muse-q2'
        paths = wpc_gguf_fixture.write_pack(prefix, layout, {'general.file_type': 10})
        send('first send', paths)
        send('resend', paths)

        paths = wpc_gguf_fixture.write_pack(prefix, layout, {'general.file_type': 11})
        send('metadata change', paths, headers_only=True)

        overrides = {f'blk.{i}.ffn_down_exps.weight': 'iq2_xxs' for i in range(wpc_gguf_fixture.N_LAYER)}
        changed = wpc_gguf_fixture.layout(expert_type='q2_k', overrides=overrides)
        paths = wpc_gguf_fixture.write_pack(prefix, changed, {'general.file_type': 10})
        send('resume', paths, cut=True)


def check_transfer(step, moved, expected):
    if moved['sent_bytes'] != expected:
        raise RuntimeError(f'{step} expected {expected} bytes, transferred {moved["sent_bytes"]}')


OFFLINE = {
    'scheduler': lambda scratch: run_script(scratch, 'smoke_scheduler.py'),
    'repair': drill_repair.run_drill,
    'muse': lambda scratch: run_script(scratch, 'make_muse_2bit_demo_r8.py', '--check'),
    'delivery': delivery,
    'pack-resend': pack_resend,
}
LIVE = {'repair-live': partial(drill_repair.run_drill, live=True)}


def run_demo(name):
    demo = (OFFLINE | LIVE)[name]
    with tempfile.TemporaryDirectory(prefix=f'factory-scratch-{name}-') as folder:
        scratch = Path(folder)
        home = scratch / 'factory'
        home.mkdir()
        with patch.dict(os.environ, clean_factory_environment(), clear=True,
                        FACTORY_HOME=str(home), JOBQ_DIR=str(scratch / 'jobq'),
                        FACTORY_LAB_STATE=str(scratch / 'lab-state'), FACTORY_LAB_ROUTE='mailbox',
                        TMPDIR=folder, PYTHONPATH=str(ROOT)):
            log = io.StringIO()
            try:
                with redirect_stdout(log), redirect_stderr(log):
                    return demo(scratch)
            except Exception:
                print(log.getvalue(), end='', file=sys.stderr)
                raise


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', help='include repair-live (requires Codex sign-in)')
    parser.add_argument('--only', metavar='NAME[,NAME...]', help=', '.join([*OFFLINE, *LIVE]))
    args = parser.parse_args(argv)
    available = OFFLINE | LIVE if args.live else OFFLINE
    names = list(available) if args.only is None else [n.strip() for n in args.only.split(',')]
    for name in names:
        if name not in available:
            parser.error(f'{name!r} is unavailable; choose from {", ".join(available)}')

    failed = False
    for name in dict.fromkeys(names):
        start = time.monotonic()
        try:
            run_demo(name)
        except Exception as error:
            failed = True
            reason = ' '.join(str(error).splitlines()) or type(error).__name__
            print(f'FAIL {name} {time.monotonic() - start:.2f}s  {reason}', flush=True)
        else:
            print(f'PASS {name} {time.monotonic() - start:.2f}s', flush=True)
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
