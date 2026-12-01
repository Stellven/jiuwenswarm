"""Read-only checks on the capped runner's retained, node-scoped observations."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys

from jiuwenswarm.factory.node_check import decisive
from jiuwenswarm.factory.taskgraph import plan_get
from jiuwenswarm.factory.store import FactoryError, Store


def positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def checked_executable(store, task, node_id, output, req, started):
    node = next((n for n in plan_get(store, task)['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError('No graph node for the sibling build receipt')
    built, reason = decisive(store, task, node, output, 'factory.capped_runner.verify_build')
    if not built or not built['passed']:
        raise ValueError(f"Check the build receipt before the smoke: {reason or 'build did not pass'}")
    target, = [run['target'] for run in built['entry']['inputs']['runs']]
    expected = store.home / 'builds' / req['build'] / 'build/bin' / target
    if Path(req['server']) != expected or str(expected) not in built['file_digests']:
        raise ValueError('Served executable differs from the executable in the checked build receipt')
    with expected.open('rb') as stream:
        digest = hashlib.file_digest(stream, 'sha256').hexdigest()
        if os.fstat(stream.fileno()).st_ctime > started:
            raise ValueError('Cannot establish executable identity: the file changed since serve started')
        if digest != built['file_digests'][str(expected)]:
            raise ValueError('Served executable bytes differ from the checked build')


def verify(store, task, obs_id, node, policy, patch_sha=None, binary=None):
    obs = store.read(task, obs_id)
    doc = obs['values']
    aid = doc['attempt_id']
    req, result = doc['request'], doc['result']
    recipe = policy['recipe']
    if (obs['kind'] != 'capped_run' or obs['host_run']['module'] != 'jiuwenswarm.factory.capped_run'
            or obs['host_run']['attempt_id'] != aid or doc['format'] != 'factory.capped-run/1'
            or doc['node_id'] != node or req['node_id'] != node or req['recipe'] != recipe
            or doc['recipe'] != recipe or doc['outcome'] != 'ok' or doc['error'] is not None):
        raise ValueError(f'{obs_id} is not a successful host {recipe} observation for {node}')

    attempt = store.read(task, aid)
    if attempt['state'] != 'succeeded' or attempt['request'] != req:
        raise ValueError(f'{obs_id} does not match a completed, successful host attempt')

    def artifact(name):
        key = f'run-{aid[:12]}-{name}'
        if key not in obs['source_artifacts']:
            raise ValueError(f'{obs_id} lacks host artifact {key}')
        return store.artifact_bytes(task, key)

    if 'replay_job' in policy:
        origin = doc['replayed_from']
        manifest = artifact('pack-manifest.json')
        if (recipe not in ('convert', 'quantize') or origin['job_id'] != policy['replay_job']
                or req['replayed_from'] != origin or result['replayed_from'] != origin
                or result['commit'] != policy['producer'] or not positive(origin['duration_seconds'])
                or not positive(result['tensors']) or not positive(result['bytes'])
                or hashlib.sha256(manifest).hexdigest() != result['manifest_sha256']):
            raise ValueError('Pack replay does not match the pinned production job, producer, census and manifest')
        return f'{obs_id}: verified {recipe} replay of {origin["job_id"]}, manifest {result["manifest_sha256"]}'

    if recipe == 'build':
        target = policy['target']
        product = result['binaries'][target]
        if binary is None or Path(binary) != Path(product['path']):
            raise ValueError('Cited executable differs from the one in the host build receipt')
        expected = Path(os.environ['FACTORY_HOME']) / 'builds' / req['name'] / 'build/bin' / target
        if (Path(binary).resolve(strict=True) != expected or attempt['kind'] != 'build'
                or req['commit'] != result['commit'] or req['name'] != result['name']
                or result['base_commit'] != policy['base_commit'] or target not in req['targets']
                or req['cuda'] is not True or '-DGGML_CUDA=ON' not in result['cmake_flags']
                or '-DCMAKE_CUDA_ARCHITECTURES=' + policy['cuda_arch'] not in result['cmake_flags']):
            raise ValueError('Build output, revision, executable target or CUDA recipe differs from the pinned policy')
        with open(binary, 'rb') as stream:
            if hashlib.file_digest(stream, 'sha256').hexdigest() != product['sha256']:
                raise ValueError(f'{binary} differs from the executable digest in the host build receipt')
        return f'{obs_id}: {target} at {result["commit"]}, sha256 {product["sha256"]}'

    cap = policy['memory_cap']
    unit = re.fullmatch(r'([1-9]\d*)([KMGT]?)', cap)
    if unit is None:
        raise ValueError(f'Expected an integer binary memory limit: {cap}')
    limit = int(unit[1]) * 1024 ** {'': 0, 'K': 1, 'M': 2, 'G': 3, 'T': 4}[unit[2]]
    if (doc['memory_cap'] != cap or not positive(doc['peak_memory_bytes'])
            or doc['peak_memory_bytes'] > limit or not positive(doc['min_available_bytes'])):
        raise ValueError(f'Missing or invalid memory measurements for the {cap} capped run')
    if recipe == 'wire_fixture':
        from jiuwenswarm.factory import wiring_fixture
        receipt = result['receipt']
        verifier = req['check']['verifier']
        if (attempt['kind'] != wiring_fixture.ATTEMPT_KIND or attempt['idem_key'] != wiring_fixture.ONCE_KEY
                or verifier['cc'] != wiring_fixture.CC or verifier['capability'] != wiring_fixture.CAPABILITY
                or receipt['capability'] != verifier['capability'] or patch_sha is None or req['check']['diff_sha256'] != patch_sha
                or receipt['release'] != req['check']['verifier']['release']
                or receipt['state'] != 'succeeded' or receipt['outputs']['done'] is not True):
            raise ValueError('Capped wiring fixture did not finish successfully')
    elif recipe == 'serve':
        if 'build_output' in policy:
            checked_executable(store, task, node, policy['build_output'], req, attempt['started'])
        if 'attempt_key' in policy and attempt['idem_key'] != policy['attempt_key']:
            raise ValueError(f"Expected serve attempt with idempotency key {policy['attempt_key']}")
        rows = json.loads(artifact('rows.json'))
        expected = {(p['id'], rep) for p in req['prompts'] for rep in range(req['repeat'])}
        if 'request_count' in policy and len({r[0] for r in expected}) != policy['request_count']:
            raise ValueError(f"Expected {policy['request_count']} different requests in {obs_id}")
        if (not expected or result['rows'] != len(expected) or len(rows) != len(expected)
                or {(r['request'], r['rep']) for r in rows} != expected or result['model'] != req['model']
                or result['build'] != req['build'] or not positive(result['available_gib_before'])):
            raise ValueError('Serve result does not cover the recorded build, model and every requested repetition')
        for r in rows:
            if not r['text'].strip() or hashlib.sha256(r['text'].encode()).hexdigest() != r['output_sha256']:
                raise ValueError(f'Missing or corrupt generated text for {r["request"]}')
    else:
        raise ValueError(f'Unsupported capped evidence recipe: {recipe}')
    return f'{obs_id}: {recipe} completed under {cap}, peak {doc["peak_memory_bytes"]} bytes'


def fixture_observation(store, task, node, digest):
    """Find the host's one-shot fixture result for this candidate, produced by the preceding verifier."""
    since = 0
    matches = []
    while True:
        page = store.query(task, kinds=['capped_run'], text=digest, since=since)
        if not page['items']:
            break
        since = page['cursor']
        for item in page['items']:
            doc = store.read(task, item['id'])['values']
            if (doc['recipe'] == 'wire_fixture' and doc['node_id'] == node
                    and doc['request']['check']['diff_sha256'] == digest):
                matches.append(item['id'])
    if len(matches) != 1:
        raise ValueError(f'Expected one host wiring fixture observation for {node} at patch {digest}, found {len(matches)}')
    return matches[0]


if __name__ == '__main__':
    checks = []
    try:
        packet = json.load(sys.stdin)
        inputs = packet['inputs']
        task = os.environ['FACTORY_TASK_ID']
        policies = inputs['runs']
        allowed = {'verify_run': {'serve', 'convert', 'quantize'}, 'verify_build': {'build'},
                   'verify_fixture': {'wire_fixture'}}[packet['capability']]
        if any(policy['recipe'] not in allowed for policy in policies):
            raise ValueError(f"Unsupported recipe for {packet['capability']}")
        patch_sha = None
        if packet['capability'] == 'verify_fixture':
            from jiuwenswarm.factory.node_check import working_diff
            patch = Path(inputs['diff_path']).read_bytes() if 'diff_path' in inputs else working_diff(inputs['checkout'])
            patch_sha = hashlib.sha256(patch).hexdigest()
        with Store(os.environ['FACTORY_HOME']) as store:
            ids = ([fixture_observation(store, task, inputs['node_id'], patch_sha)] if patch_sha is not None
                   else inputs['evidence_ids'])
            if isinstance(ids, str):
                ids = [ids]
            if not isinstance(ids, list) or not ids or len(set(ids)) != len(ids) or len(ids) != len(policies):
                raise ValueError('Supply a distinct host observation ID for each required run, in order')
            for index, (obs_id, policy) in enumerate(zip(ids, policies)):
                detail = verify(store, task, obs_id, inputs['node_id'], policy, patch_sha, inputs.get('binary'))
                checks.append(dict(name=f'run_{index + 1}', status='pass', stage='native CC execution', detail=detail))
    except (KeyError, OSError, TypeError, ValueError, FactoryError) as exc:
        row = dict(name='run_evidence', status='fail', stage='native CC execution', detail=str(exc))
        if isinstance(exc, FileNotFoundError) and exc.filename == 'git':
            row['missing_tool'] = 'git'
        checks.append(row)
    print(json.dumps(dict(outcome='ok', outputs=dict(done=all(c['status'] == 'pass' for c in checks), checks=checks))))
