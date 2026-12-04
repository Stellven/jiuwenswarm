"""Authorize standalone authoring from a recorded discovery, without admitting a CC."""
from __future__ import annotations

import ast
import asyncio
from copy import deepcopy
from hashlib import sha1, sha256
import json
from pathlib import Path
import re
import shutil
import struct
import tempfile
from threading import Thread
import time
import uuid

from jiuwenswarm.ccv2.ccv2 import Host, ID
from jiuwenswarm.ccv2.roles import read_audience_roles

from . import capsule_swarm
from .cc_factory import _jiuwen_turn
from .cc_factory_program import canonical
from .redact import sanitize


DEADLINE = 480
ACTIVE = {'queued', 'running'}
DOWNLOADS = {'bundle.zip': 'application/zip', 'records.json': 'application/json'}
SCOPE = 'isolated_native_fixtures'
MAX_CASES = 16


def _db(root):
    db = capsule_swarm._db(root)
    db.execute('CREATE TABLE IF NOT EXISTS discovery_builds (run_id TEXT, lane TEXT, attempt INTEGER, '
               'updated REAL, data TEXT, PRIMARY KEY (run_id,lane))')
    return db


def _job(db, run_id, lane):
    row = db.execute('SELECT data FROM discovery_builds WHERE run_id=? AND lane=?', (run_id, lane)).fetchone()
    if row is None:
        return None
    job = json.loads(row[0])
    if job['status'] in ACTIVE and job['deadline'] <= time.time():
        job.update(status='interrupted', error='Discovery build worker stopped before completion')
    return job


def status(root, run_id, lane):
    if not root or not (root / 'swarm.sqlite').is_file():
        return None
    db = _db(root)
    try:
        return _job(db, run_id, lane)
    finally:
        db.close()


def _directory(root, job):
    return root / 'builds' / job['job_id'] / str(job['attempt'])


def artifact(root, run_id, lane, name):
    job = status(root, run_id, lane)
    if not job or name not in DOWNLOADS or name not in job['artifacts']:
        raise KeyError('Unknown discovery build artifact')
    return (_directory(root, job) / name).read_bytes(), DOWNLOADS[name]


def _persist(root, job):
    job['updated_at'] = time.time()
    db = _db(root)
    try:
        with db:
            db.execute('UPDATE discovery_builds SET updated=?, data=? WHERE run_id=? AND lane=? AND attempt=?',
                       (job['updated_at'], json.dumps(sanitize(job)), job['run_id'], job['lane'], job['attempt']))
    finally:
        db.close()


def _launch(root, job, finding):
    Thread(target=_run, args=(root, job.copy(), finding), daemon=True, name=job['job_id']).start()


def start(root, run_id, lane):
    source, finding = capsule_swarm.manufacturing_finding(root, run_id, lane)
    db = _db(root)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            prior = _job(db, run_id, lane)
            if prior and prior['status'] not in {'failed', 'interrupted'}:
                return prior
            now = time.time()
            active = db.execute('SELECT COUNT(*) FROM discovery_builds WHERE updated>? AND '
                                "json_extract(data,'$.status') IN ('queued','running') AND "
                                "json_extract(data,'$.deadline')>?", (now - DEADLINE, now)).fetchone()[0]
            if active >= 2:
                raise ValueError('Two discovery candidates are already building')
            job = dict(job_id=prior['job_id'] if prior else 'cc-build-' + uuid.uuid4().hex,
                       attempt=prior['attempt'] + 1 if prior else 1, run_id=run_id, lane=lane,
                       status='queued', stage='queued', source=source, previous_release=None,
                       cc=None, version=None, release=None, admitted=False, qualification=None, artifacts=[],
                       error=None, created_at=prior['created_at'] if prior else now,
                       updated_at=now, deadline=now + DEADLINE)
            db.execute('INSERT OR REPLACE INTO discovery_builds VALUES (?,?,?,?,?)',
                       (run_id, lane, job['attempt'], now, json.dumps(job)))
    finally:
        db.close()
    try:
        _launch(root, job, finding)
    except RuntimeError:
        job.update(status='failed', error='Discovery build worker could not start')
        _persist(root, job)
    return job


def _source_bytes(directory, source, finding, cache):
    file = source['file']
    reference = finding.get('source_reference') or {}
    expected = reference.get('blob')
    for field, value in (('revision', source['revision']), ('path', file), ('line', source['line'])):
        if field in reference and reference[field] != value:
            raise ValueError('Discovery source coordinates differ from the recorded inspection')
    if cache and isinstance(expected, str) and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', expected):
        try:
            with cache.open('rb') as stream:
                data = stream.read(4 * 1024 * 1024 + 1)
            digest = sha1 if len(expected) == 40 else sha256
            if len(data) <= 4 * 1024 * 1024 and digest(
                    f'blob {len(data)}\0'.encode() + data).hexdigest() == expected:
                return expected, data
        except OSError:
            pass  # a missing or unreadable cache falls back to the checked Git tree
    mirror, revision, files = capsule_swarm._sources(directory, source['repo'], source['revision'])
    blob = files.get(file)
    if revision != source['revision'] or not blob or (expected and expected != blob):
        raise ValueError('Pinned discovery source could not be reproduced')
    if int(capsule_swarm._git(mirror, 'cat-file', '-s', blob)) > 4 * 1024 * 1024:
        raise ValueError('Pinned source file exceeds the discovery build budget')
    raw = capsule_swarm._git(mirror, 'cat-file', 'blob', blob)
    if cache and expected:
        with tempfile.NamedTemporaryFile(dir=cache.parent, prefix='.source-', delete=False) as stream:
            stream.write(raw)
            temp = Path(stream.name)
        try:
            temp.replace(cache)
        finally:
            temp.unlink(missing_ok=True)
    return blob, raw


def _source(directory, source, finding, cache=None):
    blob, raw = _source_bytes(directory, source, finding, cache)
    lines = raw.decode('utf-8').splitlines()
    if source['line'] > len(lines):
        raise ValueError('Discovery citation is outside the pinned file')
    if len(raw) <= 24000:
        first, last = 1, len(lines)
        intervals = [(first, last)]
        excerpts = [{'first_line': first, 'last_line': last, 'text': raw.decode('utf-8')}]
    else:
        first = max(1, source['line'] - 50)
        last = min(len(lines), source['line'] + 72)
        intervals = [(1, min(50, first - 1)), (first, last)] if first > 1 else [(first, last)]
        excerpts = [{'first_line': start, 'last_line': end, 'line_limit_bytes': 130,
                     'text': '\n'.join(line.encode()[:130].decode(errors='ignore') for line in lines[start - 1:end])}
                    for start, end in intervals]
    coordinates = [{'first_line': start, 'last_line': end} for start, end in intervals]
    return dict(source, blob=blob, sha256=sha256(raw).hexdigest(), first_line=first, last_line=last,
                excerpts=coordinates), excerpts


def _json(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True, allow_nan=False) + '\n', encoding='utf-8')


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, allow_nan=False).encode()).hexdigest()


def _record(root, job, records):
    directory = _directory(root, job)
    temp = directory / '.records.json'
    _json(temp, sanitize(dict(records, job=job, qualification=job['qualification'])))
    temp.replace(directory / 'records.json')
    _persist(root, job)


def _ask(root, job, records, role, payload, runner):
    job['stage'] = role
    timeout = min(135, job['deadline'] - time.time())
    if timeout <= 0:
        raise TimeoutError('Discovery build exceeded its deadline')
    session = 'cc-discovery-' + role + '-' + uuid.uuid4().hex
    stage = dict(role=role, session_id=session, backend='jiuwen' if runner is _jiuwen_turn else 'fixture_runner',
                 started_at=time.time(), status='running', input_sha256=_digest(payload))
    records['stages'].append(stage)
    _record(root, job, records)
    try:
        async def turn():
            return await asyncio.wait_for(runner(role, session, payload, timeout), timeout)

        result = asyncio.run(turn())
        stage.update(status='completed', output_sha256=_digest(result))
        return result
    except Exception:
        stage.update(status='failed')
        raise
    finally:
        stage['finished_at'] = time.time()
        _record(root, job, records)


def _fixture_argument(argument):
    """Encode optional independent binary fixtures without model-counted hex padding."""
    if not isinstance(argument, dict) or 'struct' not in argument:
        return argument
    if set(argument) - {'struct', 'length_edit'}:
        raise ValueError('Binary fixture recipes take struct and optional length_edit')
    spec = argument['struct']
    if not isinstance(spec, dict) or set(spec) != {'format', 'values'}:
        raise ValueError('Binary fixture struct needs format and values')
    fmt, values = spec['format'], spec['values']
    if (not isinstance(fmt, str) or not re.fullmatch(r'[<>!][0-9bBhHiIqQefdspx]{1,60}', fmt)
            or not isinstance(values, list) or len(values) > 128):
        raise ValueError('Binary fixture struct must use a bounded explicit-endian format')
    try:
        if not 0 < struct.calcsize(fmt) <= 4096:
            raise ValueError('Binary fixture struct size exceeds its budget')
        packed = struct.pack(fmt, *(bytes.fromhex(value['hex']) if isinstance(value, dict) and set(value) == {'hex'}
                                     else value for value in values))
    except (struct.error, OverflowError, TypeError, ValueError) as exc:
        raise ValueError('Independent checker supplied an invalid binary fixture recipe') from exc
    edits = {'truncate_last': packed[:-1], 'append_zero': packed + b'\0', 'none': packed}
    edit = argument.get('length_edit', 'none')
    if not isinstance(edit, str) or edit not in edits:
        raise ValueError('Unknown binary fixture length edit')
    return {'hex': edits[edit].hex()}


def _check_plan(plan):
    expected = {'operation', 'interface', 'cases', 'kind', 'rules'}
    if not isinstance(plan, dict) or set(plan) != expected:
        raise ValueError('Independent checker returned an invalid acceptance plan')
    if (not isinstance(plan['operation'], str) or plan['operation'].startswith('factory_check_')
            or not re.fullmatch(r'[a-z][a-z0-9_]{2,47}', plan['operation'])):
        raise ValueError('Independent checker must name one operation')
    if not isinstance(plan['interface'], str) or not 10 <= len(plan['interface']) <= 2400:
        raise ValueError('Independent checker must define a public JSON interface')
    if not isinstance(plan['rules'], str) or not 10 <= len(plan['rules'].strip()) <= 3500:
        raise ValueError('Independent checker must supply checker rules')
    if plan['kind'] not in ('binary_validator', 'validator', 'computation'):
        raise ValueError('Independent checker did not identify a portable operation kind')
    offered = plan['cases']
    count = len(offered) if isinstance(offered, list) else f'type {type(offered).__name__}'
    if not isinstance(offered, list) or not 3 <= count <= MAX_CASES:
        raise ValueError(f'Independent checker needs 3 to {MAX_CASES} held-out cases (received {count})')
    seen, arguments, accepted = set(), set(), 0
    for case in plan['cases']:
        if (not isinstance(case, dict) or set(case) != {'name', 'argument', 'expected', 'kind'}
                or not isinstance(case['name'], str) or not 1 <= len(case['name']) <= 80
                or case['kind'] not in ('accept', 'reject')):
            raise ValueError('Checker cases need a unique name, argument, expectation and case kind')
        expected = case['expected']
        canonical(expected)
        if plan['kind'] != 'computation' and (not isinstance(expected, dict)
                or expected.get('valid') is not (case['kind'] == 'accept')):
            raise ValueError('Validation cases must have exact expected validity')
        if plan['kind'] == 'binary_validator':
            case['argument'] = _fixture_argument(case['argument'])
        key = canonical(case['argument'])
        if case['name'] in seen or key in arguments:
            raise ValueError('Independent checker cases must explore distinct arguments')
        seen.add(case['name'])
        arguments.add(key)
        accepted += int(case['kind'] == 'accept')
    rejected = len(seen) - accepted
    if accepted < 2 or rejected < (4 if plan['kind'] == 'binary_validator' else 1):
        needed = 4 if plan['kind'] == 'binary_validator' else 1
        raise ValueError(f'Independent checker needs at least 2 accepted and {needed} rejected cases '
                         f'(received {accepted} accepted and {rejected} rejected)')


def _author_checker(root, job, records, trace, runner):
    payload = dict(trace=trace, instruction=(
        'Derive the real interface and held-out expected behavior from the pinned source and reviewed finding. '
        'Return exactly {operation,interface,kind,rules,cases}, choosing a new operation name when extending a release. '
        'If the capability requires an engine patch, GPU, network, equipment or runtime unavailable to standalone '
        'isolated Python, return only {unsupported: concrete reason}. Choose kind binary_validator, validator or '
        'computation. Write checker rules in Markdown. Each case has name, argument, expected and kind (accept or '
        f'reject). Use 3 to {MAX_CASES} cases total, including at least 2 accept and at least 1 reject '
        '(at least 4 reject for binary_validator). Expected is the full JSON result, including Boolean valid for '
        'validators. For binary data the public argument is {hex: string}. To author cases without hand-counting bytes, '
        'prefer {struct:{format: an explicit-endian Python struct format, values:[numbers or {hex: byte-string}]}, '
        'length_edit: none|truncate_last|append_zero}. The host materializes these private recipes into the public input. '
        'Follow source calls and test their acceptance and rejection boundaries as part of the actual mechanism. '
        'Keep fixtures and expected answers out of the public interface prose.'))
    for correction in (False, True):
        proposed = _ask(root, job, records, 'independent_checker', payload, runner)
        if isinstance(proposed, dict) and set(proposed) == {'unsupported'}:
            raise ValueError('Unsupported discovery build: ' + str(proposed['unsupported'])[:300])
        try:
            plan = deepcopy(proposed)
            _check_plan(plan)
            return plan
        except ValueError as exc:
            records.setdefault('checker_schema_rejections', []).append(dict(error=str(exc), proposal=sanitize(proposed)))
            _record(root, job, records)
            if correction:
                raise
            payload = dict(payload, correction=dict(validation_error=str(exc), previous_proposal=proposed,
                instruction='Correct the structural error. Keep the same source behavior and rejection coverage. '
                            'Return the complete corrected acceptance plan in the required JSON schema.'))


def _actor(output):
    if not isinstance(output, dict) or set(output) != {'cc', 'description', 'method', 'python'}:
        raise ValueError('Discovery actor returned an invalid candidate')
    if not isinstance(output['cc'], str) or not ID.fullmatch(output['cc']) or len(output['cc']) > 80:
        raise ValueError('Discovery actor must name a valid CC ID')
    for field, limit in (('description', 1000), ('method', 5000), ('python', 11000)):
        if not isinstance(output[field], str) or not 1 <= len(output[field].strip()) <= limit:
            raise ValueError(f'Discovery actor must supply bounded {field}')
    module = ast.parse(output['python'])
    if not any(isinstance(node, ast.FunctionDef) and node.name == 'validate' for node in module.body):
        raise ValueError('Discovery actor must implement validate(argument)')


def _parent(host, source):
    if not source.get('owner'):
        if source['kind'] == 'repair':
            raise ValueError('Upgrade finding needs a current capsule owner')
        return None, None, None
    from .node_check import capsule_folder

    release = host.prepare(capsule_folder(source['owner']))
    declaration, bundle = host.release(release)
    return release, declaration, bundle


def _package(bundle, actor, plan, job, declaration, base):
    operation = plan['operation']
    checker = 'factory_check_' + operation
    files_root = 'discovery_' + operation
    if base:
        shutil.copytree(base, bundle)
        roles = read_audience_roles(declaration, bundle)
        roles_path = declaration['materials']['roles']['path']
        declaration = deepcopy(declaration)
        major, minor, patch = declaration['version'].split('.')
        declaration['version'] = f'{major}.{minor}.{int(patch) + 1}'
    else:
        bundle.mkdir()
        roles_path = 'roles.json'
        declaration = dict(cc='2', id=actor['cc'], version='0.1.0', capabilities={}, bindings={},
                           materials={'roles': {'path': roles_path}}, provenance=f'{files_root}/source.json')
        roles = dict(format='factory-roles/2', materials={'roles': {'kind': 'reference', 'for': 'both'}}, capabilities={})
    if {operation, checker} & declaration['capabilities'].keys() or files_root in declaration['bindings']:
        raise ValueError('Candidate operation would overwrite an existing capsule capability')
    files = bundle / files_root
    actor_root = files / 'actor'
    actor_root.mkdir(parents=True)
    declaration['bindings'][files_root] = dict(kind='native',
        command=['{python}', f'{{bundle}}/{files_root}/actor/discovery_native.py'])
    declaration['capabilities'][operation] = dict(does=actor['description'], using=files_root,
        takes={'argument': 'json'}, gives={'result': 'json'}, needs=['python'], changes=['process.exec'])
    roles['capabilities'][operation] = {'kind': 'tool', 'for': 'actor'}
    declaration['capabilities'][checker] = dict(does='Run the independently derived held-out cases in isolated Python.',
        using=files_root, takes={}, gives={'result': 'json'}, needs=['python'], changes=['process.exec'])
    roles['capabilities'][checker] = {'kind': 'tool', 'for': 'checker'}
    for name, file, audience in [(files_root + '_method', 'METHOD.md', 'actor'),
                                 (files_root + '_source', 'source.json', 'both'),
                                 (files_root + '_checker', 'CHECKER.md', 'checker'),
                                 (files_root + '_fixtures', 'CHECKER.json', 'checker')]:
        declaration['materials'][name] = {'path': f'{files_root}/{file}'}
        roles['materials'][name] = {'kind': 'reference', 'for': audience}
    _json(files / 'source.json', dict(job['source'], previous_release=job['previous_release']))
    _json(files / 'CHECKER.json', plan)
    (files / 'CHECKER.md').write_text(plan['rules'] + f'\n\nReplay the pinned cases with `{checker}`.\n',
                                      encoding='utf-8')
    (files / 'METHOD.md').write_text(actor['method'] + '\n\n' + plan['interface'] + '\n', encoding='utf-8')
    (actor_root / 'actor.py').write_text(actor['python'], encoding='utf-8')
    shutil.copyfile(Path(__file__).with_name('discovery_native.py'), actor_root / 'discovery_native.py')
    _json(bundle / roles_path, roles)
    _json(bundle / 'cc.yaml', declaration)
    return declaration


def _verify(host, job, plan):
    checks = []
    unavailable = False
    for case in plan['cases']:
        if time.time() >= job['deadline']:
            unavailable = True
            break
        receipt = host.call(job['release'], plan['operation'], {'argument': case['argument']},
                            grants=['process.exec'], timeout=10)
        output = receipt.get('outputs', {}).get('result')
        passed = receipt['state'] == 'succeeded' and canonical(output) == canonical(case['expected'])
        checks.append(dict(name=case['name'], passed=passed, expected=case['expected'], observed=output,
                           receipt=receipt['key'], reason=receipt.get('reason')))
        if receipt.get('reason') == 'ISOLATION_UNAVAILABLE':
            unavailable = True
            break
    replay = None
    if not unavailable and time.time() < job['deadline']:
        replay = host.call(job['release'], 'factory_check_' + plan['operation'], {}, grants=['process.exec'],
                           timeout=min(80, max(1, job['deadline'] - time.time())))
        unavailable = replay.get('reason') == 'ISOLATION_UNAVAILABLE'
    replay_passed = (replay and replay['state'] == 'succeeded'
                     and replay['outputs'].get('result', {}).get('passed') is True)
    state = 'unavailable' if unavailable else ('passed' if replay_passed and all(c['passed'] for c in checks) else 'failed')
    return dict(status=state, scope=SCOPE, checks=checks, checker_receipt=replay['key'] if replay else None)


def _run(root, job, finding, *, runner=_jiuwen_turn):
    directory = _directory(root, job)
    records = dict(job_id=job['job_id'], discovery_run=job['run_id'], lane=job['lane'], stages=[])
    try:
        directory.mkdir(parents=True, exist_ok=False)
        job.update(status='running', stage='source_pin')
        job['artifacts'].append('records.json')
        _record(root, job, records)
        host = Host(root / 'candidate_ccstore', session_grants=['process.exec'])
        with tempfile.TemporaryDirectory(prefix='cc-build-source-') as source_dir:
            job['source'], excerpt = _source(Path(source_dir), job['source'], finding, directory.parent / 'source.blob')
        job['previous_release'], declaration, base = _parent(host, job['source'])
        if declaration:
            existing = dict(id=declaration['id'], version=declaration['version'], release=job['previous_release'],
                            operations=sorted(declaration['capabilities']))
        else:
            existing = None
        trace = dict(source=job['source'], excerpts=excerpt, finding=finding.get('proposal'), review=finding.get('review'),
                     current_release=existing)
        plan = _author_checker(root, job, records, trace, runner)
        actor = _ask(root, job, records, 'native_actor', dict(trace=trace, operation=plan['operation'],
            interface=plan['interface'], instruction=(
            'Author the actual general mechanism as standard-library-only native Python. '
            'Return {cc,description,method,python}. python is the source of validate(argument), returning the '
            'promised JSON result. Code runs offline with a small resource budget. '
            'Return only {unsupported: concrete reason} if the requested behavior needs unavailable runtime effects. '
            'Do not copy upstream files or special-case tests. Preserve the full stated behavior including errors. '
            'Supply no dependencies or commands. For an upgrade use the current release CC ID.')), runner)
        if isinstance(actor, dict) and set(actor) == {'unsupported'}:
            raise ValueError('Unsupported discovery build: ' + str(actor['unsupported'])[:300])
        _actor(actor)
        if declaration and actor['cc'] != declaration['id']:
            raise ValueError('Authored upgrade must preserve the current release CC ID')
        job['stage'] = 'seal'
        _persist(root, job)
        bundle = directory / 'candidate'
        sealed = _package(bundle, actor, plan, job, declaration, base)
        job.update(cc=sealed['id'], version=sealed['version'], release=host.prepare(bundle))
        shutil.make_archive(str(directory / 'bundle'), 'zip', bundle)
        job['artifacts'].append('bundle.zip')
        job['stage'] = 'independent_execution'
        _persist(root, job)
        job['qualification'] = _verify(host, job, plan)
        verification = job['qualification']['status']
        if verification == 'passed':
            job.update(status='candidate_ready', stage='done')
        else:
            job.update(status='failed', stage='done', error={
                'failed': 'The sealed candidate did not pass the independent checks',
                'unavailable': 'The sealed candidate could not complete checks in the isolated runtime',
            }[verification])
        records['interface'] = plan['interface']
        records['operation'] = plan['operation']
    except Exception as exc:
        job.update(status='failed', error=str(exc)[:400] if isinstance(exc, (ValueError, TimeoutError)) else type(exc).__name__)
    finally:
        if directory.is_dir():
            _record(root, job, records)
        else:
            _persist(root, job)
