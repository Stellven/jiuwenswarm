"""Verify the durable result of the requested build in the current task's store."""
import json
import os
import re
import sys

from jiuwenswarm.factory.node_check import decisive
from jiuwenswarm.factory.spark_engine import build_flags
from jiuwenswarm.factory.taskgraph import plan_get
from jiuwenswarm.factory.store import FactoryError, Store


def verify(store, task, inputs):
    aid = inputs['attempt_id']
    attempt = store.read(task, aid)
    request = attempt['request']
    if (attempt['kind'] != 'build' or attempt['state'] != 'succeeded'
            or request['node_id'] != inputs['node_id'] or request['target'] != inputs['target']
            or request['build_target'] != inputs['build_target']):
        raise ValueError('Expected a successful build for the contracted node, target and executable')

    def artifact(name, reference=None):
        key = aid + ':' + name
        if key not in attempt['result_refs']:
            raise ValueError(f'{key} is absent from the successful build results')
        record = store.read_artifact(task, key)
        if record['producer_attempt'] != aid:
            raise ValueError(f'{key} belongs to another attempt')
        if name != 'receipt' and reference != dict(artifact_id=key, sha256=record['sha256']):
            raise ValueError(f'{key} differs from the artifact pinned by the receipt')
        return json.loads(store.artifact_bytes(task, key))

    receipt = artifact('receipt')
    record = artifact('build-record', receipt['build_record'])
    if (receipt['request_fingerprint'] != attempt['fingerprint'] or receipt['target'] != request['target']
            or record['status'] != 'success' or record['target'] != request['target']
            or record['build_target'] != request['build_target']):
        raise ValueError('Build record does not match the successful request')
    commit = request['source']['commit']
    digest = record['executable_sha256']
    if (not re.fullmatch('[0-9a-f]{40}', commit) or record['source']['commit'] != commit
            or not re.fullmatch('[0-9a-f]{64}', digest)):
        raise ValueError('Missing or mismatched source commit or executable SHA-256')
    if request['target'] == 'spark-gb10':
        archs = [v.partition('=')[2].split(';') for v in record['flags'] if v.startswith('-DCMAKE_CUDA_ARCHITECTURES=')]
        recipe = build_flags(request['build_target'], record.get('dependency'))
        switches = [flag for flag in recipe if flag.endswith('_CUDA=ON')]
        if not switches:
            raise ValueError(f"No CUDA switch in the Spark build recipe for {request['build_target']}")
        for switch in switches:
            key = switch.partition('=')[0] + '='
            if [flag for flag in record['flags'] if flag.startswith(key)] != [switch]:
                raise ValueError(f"Spark build for {request['build_target']} requires {switch}")
        if len(archs) != 1 or not {'121', '121-real'}.intersection(archs[0]):
            raise ValueError('Spark build record lacks the CUDA SM121 compile recipe')
    details = [('build_receipt', f'{aid} built {record["build_target"]} at {commit}, sha256 {digest}')]
    if inputs.get('image_start'):
        check = artifact('image-check', receipt['image_check'])
        executable = check['executable']
        image = receipt['image_id']
        if 'image_output' in inputs:
            node = next((n for n in plan_get(store, task)['nodes'] if n['node_id'] == inputs['node_id']), None)
            if node is None:
                raise ValueError('No graph node for the sibling image output')
            accepted, reason = decisive(store, task, node, inputs['image_output'])
            if not accepted or not accepted['passed'] or accepted['kind'] != 'image':
                raise ValueError(f"Check the sibling image output first: {reason or 'no passing image check'}")
            found = accepted['found']
            if (aid, image) != (found['build_attempt_id'], found['image_id']):
                raise ValueError('Probe attempt or image ID differs from the checked image output')
        versions = re.findall(r'^version: (.+) \(build (\d+), commit ([0-9a-f]{40})\)$', check['output'], re.M)
        hashes = re.findall(r'^([0-9a-f]{64})  ' + re.escape(executable) + '$', check['output'], re.M)
        if (request['verify_image'] is not True or check != record['image_check']
                or check['format'] != 'factory.image-check/1' or check['status'] != 'passed'
                or not re.fullmatch(r'sha256:[0-9a-f]{64}', image)
                or image != check['image_id'] or image != record['image']['Id']
                or check['source_commit'] != commit or receipt['executable_sha256'] != digest
                or check['executable_sha256'] != digest or hashes != [digest]
                or versions != [(check['version'], str(check['build_number']), commit)]
                or executable.rsplit('/', 1)[-1] != request['build_target'] or check['argv'] != [executable, '--version']
                or check['network'] != 'none' or check['gpu_devices'] != [] or check['model_mounts'] != []):
            raise ValueError('Image startup evidence differs from the build, command, version output or isolation policy')
        details.append(('image_start', f'{image} reported {commit} and executable sha256 {digest} offline'))
    return details


if __name__ == '__main__':
    packet = json.load(sys.stdin)
    try:
        task = os.environ['FACTORY_TASK_ID']
        with Store(os.environ['FACTORY_HOME']) as store:
            details = verify(store, task, packet['inputs'])
        checks = [dict(name=name, stage='native CC execution', status='pass', detail=detail) for name, detail in details]
    except (KeyError, OSError, ValueError, TypeError, FactoryError) as exc:
        checks = [dict(name='build_receipt', stage='native CC execution', status='fail', detail=str(exc))]
    print(json.dumps(dict(outcome='ok', outputs=dict(done=all(c['status'] == 'pass' for c in checks), checks=checks))))
