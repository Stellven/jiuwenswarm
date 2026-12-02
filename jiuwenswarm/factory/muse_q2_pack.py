"""Bind Muse Q2 measurement and delivery to the compiler's accepted manifest."""

import hashlib
import json
from pathlib import PurePosixPath
import re

from .blobstore import safe_relative
from .release import PACK_MANIFEST, digest_of
from .taskgraph import plan_get


COMPILER = 'weights.build_weight_pack_compiler.verify_pack'
REPORT_SECTION = 'q2_pack_manifests'
DELIVERY_KINDS = {'measure', 'deliver'}


def compiled_pack_edge(contract):
    """Find the typed compiler output carried into the Q2 engine build."""
    if contract.get('contract_id') != 'muse-q2-ttft-v2':
        return None
    from .node_contract import from_contract
    document = from_contract(contract) or {}
    sources = {edge['from'] for node in document.get('nodes', [])
               if node['kind'] == 'build' and any(out['kind'] == 'source_bundle' for out in node['outputs'])
               for edge in node.get('inputs', []) if edge['name'] == 'compiled_pack'}
    if len(sources) > 1:
        raise ValueError('The Q2 engine build must name a single compiled pack producer')
    return next(iter(sources), None)


def accepted_pack(store, task, contract, node_id):
    from .node_check import accepted_entries, accepted_tool_receipts
    edge = compiled_pack_edge(contract)
    if edge is None:
        return None
    task_id = task['task_id']
    nodes = {item['node_id']: item for item in plan_get(store, task_id)['nodes']}
    consumer = nodes.get(node_id) or {}
    if not consumer.get('node_contract') or consumer['kind'] not in DELIVERY_KINDS:
        raise ValueError('The compiled Q2 pack requires a linked measurement or delivery node')
    producer, output = edge.split('.')
    compiled = [item for item in nodes.values() if item.get('node_contract') == producer and item['state'] == 'done']
    if len(compiled) != 1:
        raise ValueError('The official Q2 pack requires its completed compiler node')
    receipts = accepted_tool_receipts(store, task_id, compiled[0], output)
    sealed = [row for row in receipts if row.get('passed') and row['entry'].get('verifier') == COMPILER
              and row['entry'].get('seal') in {True, 'manifest'}
              and row['entry'].get('inputs', {}).get('target') == 'q2_k'
              and row['entry']['inputs'].get('hash') is True
              and row['verifier'].get('sealed_artifact') in row.get('source_artifacts', [])]
    if len(sealed) != 1 or not sealed[0]['verifier'].get('sealed_artifact'):
        raise ValueError('The accepted compiler check must pin q2_k and hash=true and seal its manifest')
    artifact_id = sealed[0]['verifier']['sealed_artifact']
    record = store.read_artifact(task_id, artifact_id)
    data = store.artifact_bytes(task_id, artifact_id)
    sha256 = hashlib.sha256(data).hexdigest()
    if record['sha256'] != sha256:
        raise ValueError('The sealed Q2 compiler manifest changed')
    if consumer['kind'] == 'deliver':
        predecessors = [nodes[dep] for dep in consumer['depends_on']
                        if nodes[dep]['kind'] == 'measure' and nodes[dep]['state'] == 'done']
        if len(predecessors) != 1:
            raise ValueError('The Q2 delivery needs its accepted measurement predecessor')
        measurement, = predecessors
        checks = accepted_entries(store, task_id, measurement, measurement['node_contract'] + '_out')
        ids = {ref for check in checks for ref in check['refs']['evidence_ids']}
        require_measurement(store, task, measurement, [store.read(task_id, ref) for ref in ids])
    return sha256, manifest_members(json.loads(data))


def manifest_members(manifest):
    if manifest.get('format') != PACK_MANIFEST or not manifest.get('files'):
        raise ValueError('The Q2 compiler manifest has no members')
    rows = [(safe_relative(row['name']), row['bytes'], row['sha256']) for row in manifest['files']]
    if (len({row[0] for row in rows}) != len(rows)
            or any(type(size) is not int or size <= 0 or not isinstance(sha, str)
                   or not re.fullmatch('[0-9a-f]{64}', sha) for _, size, sha in rows)):
        raise ValueError('The Q2 compiler manifest requires unique sized members with full SHA-256 hashes')
    return tuple(rows)


def isolated_pack_mount(mounts):
    pack_mounts = [mount for mount in mounts if mount['role'] == 'pack']
    if len(pack_mounts) != 1 or pack_mounts[0].get('readonly') is not True:
        return False
    target = PurePosixPath(pack_mounts[0]['target'])
    if target.root != '/' or target == PurePosixPath('/') or '..' in target.parts:
        return False
    for mount in mounts:
        if mount['role'] == 'pack':
            continue
        other = PurePosixPath(mount['target'])
        if (other.root != '/' or '..' in other.parts
                or target.is_relative_to(other) or other.is_relative_to(target)):
            return False
    return True


def require_release(expected, document, lab_task, contract):
    manifest_sha256, members = expected
    document = document or {}
    pack = document.get('pack') or {}
    actual = tuple((row['name'], row['size'], row['sha256']) for row in pack.get('members', []))
    if ((pack.get('manifest') or {}).get('sha256') != manifest_sha256
            or actual != members or pack.get('first') != members[0][0]):
        raise ValueError('The sealed Q2 release must carry the accepted compiler manifest and its exact ordered members')
    launch = (document.get('launch') or {}).get('arms') or {}
    arms = {arm['id'] for arm in contract['arms']}
    from .contract_v2 import arms_for, request_ids
    wanted = {(arm, request, metric) for arm in arms for request in request_ids(contract) or [None]
              for metric in contract['measurement']['metrics']}
    measured = {(arm, request, metric) for test in lab_task['tests'] for arm in test['arms']
                for request in test.get('requests') or [None] for metric in test.get('measure', [])}
    checks = {(check['id'], arm) for check in contract['correctness']['checks']
              for arm in arms_for(contract, check['applies_to'])}
    requested = {(test.get('check'), arm) for test in lab_task['tests'] for arm in test['arms']}
    if set(launch) != arms or set(lab_task['arms']) != arms or not wanted <= measured or not checks <= requested:
        raise ValueError('The Q2 package must seal a launch and request all contract metrics and applicable checks')
    for arm, spec in launch.items():
        model = '{pack}/' + members[0][0]
        argv = spec['argv']
        selectors = []
        for idx, arg in enumerate(argv):
            if arg in {'-m', '--model'}:
                selectors.append(argv[idx + 1] if idx + 1 < len(argv) else None)
            elif arg.startswith('--model='):
                selectors.append(arg.partition('=')[2])
        alternatives = {'-mu', '--model-url', '-hf', '-hfr', '--hf-repo', '-hff', '--hf-file',
                        '--models-dir', '--models-preset'}
        model_env = {'LLAMA_ARG_MODEL', 'LLAMA_ARG_MODEL_URL', 'LLAMA_ARG_HF_REPO', 'LLAMA_ARG_HF_FILE',
                     'LLAMA_ARG_MODELS_DIR', 'LLAMA_ARG_MODELS_PRESET'}
        if (selectors != [model] or not isolated_pack_mount(spec.get('mounts', []))
                or alternatives.intersection(arg.partition('=')[0] for arg in argv)
                or model_env.intersection(spec.get('env', {}))):
            raise ValueError(f'Q2 arm {arm} must load the exact sealed pack through its read-only mount')
    return dict(manifest_sha256=manifest_sha256, arms=sorted(arms))


def check_package(expected, package, contract):
    release = package.get('release') or {}
    document = release.get('document')
    bound = require_release(expected, document, package['lab_task'], contract)
    if package.get('compiled_q2_pack') != bound or digest_of(document) != release['digest']:
        raise ValueError('The Q2 package does not bind its current compiler manifest and sealed release')


def report_problems(report, package):
    """Check per-arm manifest attestations and reject partial metric matrices."""
    bound = package.get('compiled_q2_pack')
    if not bound:
        return []
    section = (report.get('sections') or {}).get(REPORT_SECTION)
    try:
        attestations = json.loads(section) if section is not None else None
    except ValueError:
        attestations = None
    expected = dict.fromkeys(bound['arms'], bound['manifest_sha256'])
    if attestations != expected:
        return [f'sections/{REPORT_SECTION}: each Q2 arm must attest the accepted compiler manifest SHA-256']
    if report['outcome'] != 'completed':
        return []
    have = {(row['test_id'], row['arm'], row.get('request'), row['metric']) for row in report['results']}
    checks = {(row['test_id'], row.get('arm')) for row in report['checks']}
    found = []
    for test in package['lab_task']['tests']:
        wanted = {(test['id'], arm, request, metric)
                  for arm in test['arms'] for request in test.get('requests') or [None]
                  for metric in test.get('measure', [])}
        if missing := wanted - have:
            found.extend(f'tests/{t}: missing Q2 result for {arm}/{metric}' + (f'/{request}' if request else '')
                         for t, arm, request, metric in sorted(missing))
        if 'check' in test and (test['id'], None) not in checks:
            found.extend(f'tests/{test["id"]}: missing Q2 check for {arm}'
                         for arm in test['arms'] if (test['id'], arm) not in checks)
    return found


def require_measurement(store, task, node, records, evidence=None):
    """Only a completed, host-validated measurement package can carry the checked pack downstream."""
    from .contract import load_for_task
    from .store import NotFound

    contract = load_for_task(task, task['contract_id'])
    expected = accepted_pack(store, task, contract, node['node_id'])
    if not expected:
        return
    digest, _ = expected
    task_id = task['task_id']
    matches = []
    for record in records:
        values = record.get('values') or {}
        if (record.get('kind') != 'lab_report' or values.get('valid') is not True or values.get('verdict') != 'pass'
                or values.get('outcome') != 'completed' or values.get('admitted_pack_manifest_sha256') != digest
                or record.get('obs_id') != values.get('request_id', '') + ':report'):
            continue
        try:
            package = json.loads(store.artifact_bytes(task_id, 'lab-package:' + values['package_id']))
        except NotFound:
            continue
        if (package['origin'].get('node_id') != node['node_id'] or package['origin'].get('task_id') != task_id
                or values.get('release_digest') != (package.get('release') or {}).get('digest')
                or values.get('contract_sha256') != package['contract']['sha256']):
            continue
        check_package(expected, package, contract)
        if evidence is not None and not any(
            file['sha256'] == evidence.get('sha256') and file['artifact_id'] in record['source_artifacts']
            for file in values.get('files', [])
        ):
            continue
        matches.append(record['obs_id'])
    if len(set(matches)) != 1:
        raise ValueError('Q2 measurement requires one completed Factory-validated lab report for the accepted pack'
                         ' and the exact cited attachment when a capsule checks metric evidence')
