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
"""
import json
import os
from pathlib import Path
import sys
import time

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


def main(argv=None):
    argv = argv or sys.argv[1:]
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
    raise SystemExit('init | send <pack dir> <key> | report <request id>')


if __name__ == '__main__':
    sys.exit(main())
