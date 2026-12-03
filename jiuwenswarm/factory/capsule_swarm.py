"""Source-grounded repository discovery for the Factory's Capsule Swarm tab."""
from __future__ import annotations

import argparse
import asyncio
from functools import partial
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import uuid

from jiuwenswarm.ccv2.ccv2 import load
from jiuwenswarm.ccv2.roles import read_audience_roles

from .redact import sanitize

LANES = {
    'Weight formats': 'quant pack gguf scale weight format',
    'Expert execution': 'moe expert prefill router routing',
    'Cache and memory': 'cache kv ssd memory engram',
    'Attention and decoding': 'attention sparse spec decode draft',
    'Device placement': 'cuda gpu metal placement layer tensor distributed',
    'Build and validation': 'build cmake makefile tests bench eval',
}
SOURCE = {'.c', '.h', '.cu', '.cuh', '.cc', '.cpp', '.py', '.rs', '.go',
          '.metal', '.m', '.mm', '.zig', '.ts', '.tsx', '.js', '.java', '.kt', '.swift'}
_ACTIVE = set()
# A queued role waits outside its model deadline; Git reads and evidence writes still run concurrently.
_MODEL_SLOTS = asyncio.Semaphore(3)
DEADLINE = 600
MANUFACTURE_LAUNCH_GRACE = 45  # Also allow the task store's 30-second SQLite contention timeout.
DISPOSITIONS = {
    'reuse': 'Use an existing catalog actor operation as declared. Identify the matching input and output scope.',
    'upgrade': 'Append or revise the closest existing capsule. Name the related operation and identify the bounded missing behavior or evidence.',
    'new': 'Propose an independent capability when no reviewed actor operation covers it and extending the closest capsule would cross its responsibility boundary.',
    'defer': 'Leave unresolved when source, fit, reproducibility, or evidence is insufficient. Identify the deciding observation.',
}


def canonical_repo(repo):
    if not isinstance(repo, str):
        raise ValueError('Enter a public GitHub repository URL')
    match = re.fullmatch(r'https://github\.com/([A-Za-z0-9][\w-]{0,38})/([A-Za-z0-9_][\w.-]{0,99})/?', repo.strip(), re.ASCII)
    if not match:
        raise ValueError('Enter https://github.com/owner/repository')
    name = match[2].removesuffix('.git')
    return f'https://github.com/{match[1]}/{name}'


def _db(root):
    root.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(root / 'swarm.sqlite', timeout=10)
    db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, updated REAL, data TEXT)')
    db.execute('CREATE TABLE IF NOT EXISTS evidence (repo TEXT, revision TEXT, digest TEXT, '
               'metadata TEXT, content BLOB, PRIMARY KEY (repo, revision, digest))')
    db.execute('CREATE TABLE IF NOT EXISTS manufactures (run_id TEXT, lane TEXT, factory_run_id TEXT, '
               'request_id TEXT, data TEXT, PRIMARY KEY (run_id, lane, factory_run_id, request_id))')
    db.execute('CREATE TABLE IF NOT EXISTS manufacture_dispatches (factory_run_id TEXT, request_id TEXT, '
               'claim TEXT, started REAL, PRIMARY KEY (factory_run_id, request_id))')
    return db


def _evidence_rows(db, repo, revision):
    rows = db.execute('SELECT digest,metadata FROM evidence WHERE repo=? AND revision=? ORDER BY rowid',
                      (repo.casefold(), revision))
    return [dict(json.loads(metadata), id=digest) for digest, metadata in rows]


def runs(root):
    if not root or not (root / 'swarm.sqlite').is_file():
        return []
    db = _db(root)
    try:
        rows = db.execute('SELECT updated,data FROM runs ORDER BY rowid DESC LIMIT 100').fetchall()
        results = []
        for updated, data in rows:
            row = json.loads(data)
            if row['status'] == 'running' and time.time() - updated > DEADLINE:
                row.update(status='interrupted', error='Worker stopped reporting before completion')
            if row.get('revision'):
                row['evidence'] = _evidence_rows(db, row['repo'], row['revision'])
            results.append(row)
        return results
    finally:
        db.close()


def _save(root, row):
    db = _db(root)
    try:
        with db:
            db.execute('UPDATE runs SET updated=?, data=? WHERE id=?',
                       (time.time(), json.dumps(sanitize(row)), row['id']))
    finally:
        db.close()


def _git(directory, *args, timeout=90):
    env = dict(os.environ, GIT_TERMINAL_PROMPT='0', GIT_CONFIG_NOSYSTEM='1',
               GIT_CONFIG_GLOBAL=os.devnull, GIT_ALLOW_PROTOCOL='https')
    result = subprocess.run(['git', '-c', 'credential.helper=', '-c', 'http.followRedirects=false',
                             *args], cwd=directory, env=env, capture_output=True, timeout=timeout)
    if result.returncode:
        raise ValueError('Git could not read the public repository: ' +
                         result.stderr.decode(errors='replace')[:240])
    return result.stdout


def _sources(directory, repo, pinned=None):
    mirror = directory / 'source.git'
    _git(directory, 'clone', '--bare', '--depth=1', '--single-branch', '--no-tags',
         '--filter=blob:limit=2m', '--', repo, str(mirror), timeout=120)
    revision = _git(mirror, 'rev-parse', 'HEAD').decode().strip()
    if pinned and pinned != revision:
        _git(mirror, 'fetch', '--no-tags', '--depth=1', 'origin', pinned)
        revision = _git(mirror, 'rev-parse', 'FETCH_HEAD').decode().strip()
        if revision != pinned:
            raise ValueError('Could not recover the original revision')
    files = {}
    for entry in _git(mirror, 'ls-tree', '-rz', revision).split(b'\0'):
        if not entry:
            continue
        meta, path = entry.split(b'\t', 1)
        mode, _, oid = meta.split()
        name = path.decode(errors='replace')
        if mode not in (b'100644', b'100755') or not (
                Path(name).suffix.lower() in SOURCE or Path(name).name.lower() == 'makefile'):
            continue
        if any(part in {'third_party', 'vendor', 'node_modules'} for part in Path(name).parts):
            continue
        files[name] = oid.decode()
    return mirror, revision, files


def _sample(mirror, files, path, keywords):
    oid = files[path]
    size = int(_git(mirror, 'cat-file', '-s', oid))
    if size > 16 * 1024 * 1024:
        return {}
    lines = _git(mirror, 'cat-file', 'blob', oid).decode(errors='replace').splitlines()
    anchors = [i for i, line in enumerate(lines) if any(w in line.lower() for w in keywords)]
    indices = {i for i in range(min(18, len(lines)))}
    for i in anchors[::max(1, len(anchors)//10)][:10]:
        indices.update(range(max(0, i-2), min(len(lines), i+5)))
    return {str(i+1): lines[i][:220] for i in sorted(indices)}


def _index(files, words):
    return sorted(files, key=lambda p: (-sum(w in p.lower() for w in words), len(p), p))[:160]


def _catalog(root):
    """Read each available declaration's operations and role metadata."""
    from . import cc_performance, plan_catalog

    catalog = {}
    performance = cc_performance.declarations(plan_catalog.load(root, include_builtin=False)['capsules'])
    paths = sorted(set(root.glob('*/cc.yaml')) | set(root.glob('*/components/*/cc.yaml')))
    for path in paths:
        cc = load(path)
        try:
            roles = read_audience_roles(cc, path.parent)['capabilities']
        except ValueError:
            roles = {}
        operations = {
            name: dict(job=op.get('does', '')[:240], role=roles.get(name, {}).get('for', 'unknown'),
                       takes=list(op.get('takes', {})), gives=list(op.get('gives', {})))
            for name, op in cc.get('capabilities', {}).items()
        }
        catalog[cc['id']] = dict(version=cc['version'], operations=operations,
                                 performance_scope=performance.get(cc['id']))
    return catalog


def _catalog_material(catalog, words, proposal=None):
    """Project the closest current operations and the bounded catalog search context."""
    subject = ''
    if proposal:
        subject = ' '.join(str(proposal.get(key, ''))[:400] for key in ('mechanism', 'actor_job'))
    specific = set(re.findall(r'[a-z][a-z0-9_]{3,}', subject.lower()))
    ranked = []
    for capsule_id, entry in catalog.items():
        for name, operation in entry['operations'].items():
            desc = f"{capsule_id} {name} {operation['job']}".lower()
            score = sum(token in desc for token in words) + 2 * sum(token in desc for token in specific)
            if score:
                ranked.append((score, capsule_id, name, entry, operation))
    entries = sorted(ranked, key=lambda entry: (-entry[0], entry[1], entry[2]))[:16]
    return dict(capsule_ids=sorted(catalog), relevant_operations=[
        dict(cc=cc, operation=name, version=entry['version'], **operation,
             **({'performance_scope': entry['performance_scope']} if entry.get('performance_scope') else {}))
        for _, cc, name, entry, operation in entries])


def _lane_evidence(evidence, words, proposal=None):
    subject = ' '.join(str(proposal.get(key, ''))[:400] for key in ('mechanism', 'actor_job')) if proposal else ''
    terms = set(words) | set(re.findall(r'[a-z][a-z0-9_]{3,}', subject.lower()))
    ranked = []
    for index, row in enumerate(evidence):
        description = ' '.join(row[k] for k in ('name', 'kind', 'detail')).lower()
        score = sum(word in description for word in terms)
        ranked.append((score, index, row))
    return [dict(id=row['id'], name=row['name'], kind=row['kind'], status=row['status'], detail=row['detail'][:600])
            for _, _, row in sorted(ranked, key=lambda item: (-item[0], -item[1]))[:12]]


def _review_result(review, catalog_material, evidence):
    decision = review.get('decision')
    if not isinstance(decision, str) or decision not in DISPOSITIONS:
        raise ValueError('Independent review did not return a recognized disposition')
    for key in ('reason', 'gap', 'next_test'):
        value = review.get(key)
        if not isinstance(value, str) or len(value) > 1600 or (key != 'gap' and not value.strip()):
            raise ValueError('Review needs a bounded reason, gap and next test')
    if decision in {'upgrade', 'new', 'defer'} and not review['gap'].strip():
        raise ValueError(f'{decision} needs a specific missing behavior or evidence gap')
    cc, operation = review.get('existing_cc'), review.get('existing_operation')
    if not isinstance(cc, str) or not isinstance(operation, str) or bool(cc) != bool(operation):
        raise ValueError('An existing capsule reference needs both the catalog ID and operation')
    entries = catalog_material['relevant_operations']
    reference = next((item for item in entries if item['cc'] == cc and item['operation'] == operation), None)
    if (cc and reference is None) or (decision in {'reuse', 'upgrade'} and reference is None):
        raise ValueError('Review did not cite an inspected catalog operation')
    if decision == 'reuse' and reference['role'] not in {'actor', 'both'}:
        raise ValueError('Reuse requires a declared actor operation')
    if decision == 'new' and cc:
        raise ValueError('New capability must describe its independent boundary in the gap')
    known = {row['id']: row for row in evidence}
    ids = review.get('evidence_ids')
    if not isinstance(ids, list) or len(ids) > len(known) or any(
            not isinstance(item, str) or item not in known for item in ids) or len(set(ids)) != len(ids):
        raise ValueError('Review cited evidence outside the inspected repository revision')
    return dict(decision=decision, reason=review['reason'], gap=review['gap'], next_test=review['next_test'],
                existing_cc=cc, existing_operation=operation, catalog_reference=reference,
                evidence_ids=ids, evidence_used=[known[item] for item in ids])


async def _lane(lane, mirror, files, catalog, save, turn, *, evidence=(), revision=None, preceding=None):
    words = LANES[lane['name']].split()
    names = _index(files, words)
    catalog_material = _catalog_material(catalog, words)
    async def ask(role, payload):
        session = f'swarm-{role}-{uuid.uuid4().hex}'
        lane.setdefault('sessions', []).append(session)
        save()
        async with _MODEL_SLOTS:
            return await turn(role, session, payload, 75)
    try:
        lane['status'] = 'selecting'
        selected = await ask('source_locator', dict(area=lane['name'], paths=names,
            task='Choose up to three relevant files. Return {"paths":["exact path"]}.'))
        paths = selected.get('paths')
        if not isinstance(paths, list) or not paths or len(paths)>3 or any(p not in names for p in paths):
            raise ValueError('Locator did not return existing source paths')
        lane['status'] = 'extracting'
        excerpts = {p: await asyncio.to_thread(_sample, mirror, files, p, words) for p in dict.fromkeys(paths)}
        excerpts = {p: lines for p, lines in excerpts.items() if lines}
        if not excerpts:
            raise ValueError('Selected files contain no inspectable source in the 16 MiB file budget')
        proposal = await ask('component_extractor', dict(area=lane['name'], source=excerpts, catalog=catalog_material,
            evidence=_lane_evidence(evidence, words),
            task='Identify one reusable inference mechanism. If the excerpt leaves reuse unresolved, describe the observed behavior '
                 'and missing fact in limits. Return {"mechanism":"...",'
                 '"source_path":"exact path","line":integer,"actor_job":"...", "positive_case":"...",'
                 '"negative_case":"...", "limits":"..."}. Cite a supplied line that supports the mechanism.'))
        path, line = proposal.get('source_path'), proposal.get('line')
        if not isinstance(path, str) or path not in excerpts or type(line) is not int or str(line) not in excerpts[path]:
            raise ValueError('Proposal cited a line outside the observed source')
        lane['status'] = 'reviewing'
        catalog_material = _catalog_material(catalog, words, proposal)
        inspected_evidence = _lane_evidence(evidence, words, proposal)
        related_findings = await asyncio.to_thread(preceding, proposal) if preceding else []
        review = await ask('capsule_pruner', dict(proposal=proposal, catalog=catalog_material, source=excerpts,
            evidence=inspected_evidence, dispositions=DISPOSITIONS, related_findings=related_findings,
            task='Compare the mechanism with the inspected operation contracts and cited source. '
                 'A checker can validate a result; it cannot be reused as an actor operation. '
                 'Use only the supplied evidence IDs and preserve their observed status and scope. '
                 'Related project findings are leads only. They do not establish verification, release eligibility or admission. '
                 'A passing component fixture does not qualify target runtime behavior, and source inspection proves no runtime result. '
                 'For a performance opportunity, name the KPI, workload, active CPU/GPU path and bottleneck evidence when known. '
                 'When the target context or measurement is missing, say so in the gap or next test. Give a falsifiable '
                 'hypothesis and propose one matched control and treatment with activation and parity checks. '
                 'Keep correctness and infrastructure mechanisms valuable for their own work even when no speed claim applies. '
                 'Describe the exact coverage, missing behavior or deciding evidence. Acknowledge unresolved ownership. '
                 'For new, leave both existing-operation fields empty and explain why the closest reviewed operation cannot own the proposed seam. '
                 'Return {"decision":"reuse|upgrade|new|defer","reason":"...",'
                 '"existing_cc":"inspected catalog ID or empty string","existing_operation":"inspected operation or empty string",'
                 '"gap":"bounded gap or empty string for reuse","evidence_ids":["supplied digest"],"next_test":"..."}.'))
        lane.update(status='completed', result=dict(proposal=proposal, proof='source inspection',
            source_reference=dict(revision=revision, path=path, blob=files[path], line=line),
            review=_review_result(review, catalog_material, inspected_evidence), related_findings=related_findings))
    except Exception as exc:
        lane.update(status='failed', error=str(exc)[:400] or type(exc).__name__)
    finally:
        save()


async def execute(root, row):
    def save():
        _save(root, row)
    try:
        from .cc_factory import _jiuwen_turn
        from .swarm_precedents import lookup
        with tempfile.TemporaryDirectory(prefix='cc-source-') as directory:
            mirror, rev, files = await asyncio.to_thread(_sources, Path(directory), row['repo'], row.get('revision'))
            if not files:
                raise ValueError('No supported source files found')
            row['revision'] = rev
            save()
            catalog = _catalog(Path(__file__).with_name('ccs'))
            db = _db(root)
            try:
                evidence = _evidence_rows(db, row['repo'], rev)
            finally:
                db.close()
            await asyncio.wait_for(asyncio.gather(*(
                _lane(lane, mirror, files, catalog, save, _jiuwen_turn, evidence=evidence, revision=rev,
                      preceding=partial(lookup, root, row['repo']))
                for lane in row['lanes'] if lane['status'] == 'queued'
            )), timeout=400)
            done = sum(lane['status']=='completed' for lane in row['lanes'])
            row['status'] = 'completed' if done == len(row['lanes']) else ('partial' if done else 'failed')
    except (Exception, asyncio.CancelledError) as exc:
        row.update(status='failed', error=str(exc)[:400] or type(exc).__name__)
    finally:
        for lane in row['lanes']:
            if lane['status'] not in {'failed','completed'}:
                lane.update(status='interrupted')
        save()


def submit(root, repo):
    repo = canonical_repo(repo)
    if not root:
        raise RuntimeError('Set FACTORY_CAPSULE_SWARM_ROOT on the Factory host to enable submissions')
    row = dict(id=uuid.uuid4().hex, repo=repo, revision=None, created_at=time.time(),
               status='running', lanes=[dict(name=k, status='queued') for k in LANES])
    db = _db(root)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            active = [json.loads(r[0]) for r in db.execute(
                'SELECT data FROM runs WHERE updated>?', (time.time()-DEADLINE,))]
            active = [r for r in active if r['status']=='running']
            for previous in active:
                if previous['repo'].casefold() == repo.casefold():
                    return previous
            if len(active) >= 3:
                raise RuntimeError('Three repository swarms are already active')
            db.execute('INSERT INTO runs VALUES (?,?,?)', (row['id'], time.time(), json.dumps(row)))
    finally:
        db.close()
    return _start(root, row)


def _start(root, row):
    task = asyncio.create_task(execute(root, row))
    _ACTIVE.add(task)
    task.add_done_callback(_ACTIVE.discard)
    return row


def manufacturing_source(root, run_id, lane_name):
    """Resolve source coordinates from a completed discovery finding."""
    source, _ = manufacturing_finding(root, run_id, lane_name)
    return source


def manufacturing_finding(root, run_id, lane_name):
    """Resolve the recorded finding and its source coordinates."""
    if not root or not (root / 'swarm.sqlite').is_file():
        raise KeyError('Unknown swarm')
    db = _db(root)
    try:
        record = db.execute('SELECT data FROM runs WHERE id=?', (run_id,)).fetchone()
    finally:
        db.close()
    if record is None:
        raise KeyError('Unknown swarm')
    run = json.loads(record[0])
    lane = next((lane for lane in run['lanes'] if lane['name'] == lane_name), None)
    if lane is None:
        raise KeyError('Unknown discovery lane')
    finding = lane.get('result') or {}
    proposal, review = finding.get('proposal') or {}, finding.get('review') or {}
    decision = review.get('decision')
    revision = run.get('revision')
    line = proposal.get('line')
    if (lane['status'] != 'completed' or decision not in {'new', 'upgrade', 'extend'}
            or not re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', revision or '')
            or not proposal.get('source_path') or type(line) is not int or line < 1):
        raise ValueError('This finding does not have a completed manufacturing recommendation')
    return dict(repo=canonical_repo(run['repo']), revision=revision, file=proposal['source_path'],
                line=line, kind='new' if decision == 'new' else 'repair', owner=review.get('existing_cc')), finding


def manufacturing_requests(store, task_id, source):
    """Find open requests whose operator-pinned fixture intake covers the cited source."""
    from . import cc_factory, scheduler_actions

    task = store.get_task(task_id)
    if ('process.exec' not in task['allowed_effects'] or task['constraints'].get('execution_owner')
            or not task['constraints'].get('cc_factory')):
        return
    components, _ = cc_factory._task_controls(store, task_id)
    for request in scheduler_actions.open_cc_requests(store, task_id):
        request_kind = request.get('kind')
        cc = (request.get('target') or {}).get('cc')
        if not cc or request.get('deadline', 0) <= time.time():
            continue
        if source['kind'] == 'new':
            if request_kind != 'new':
                continue
        elif request_kind not in {'fix', 'revise'} or cc != source['owner']:
            continue
        try:
            entry = cc_factory.request_intake(store, task_id, cc)
            if entry is None:
                continue
            spec = cc_factory._read_intake(entry['path'], entry['sha256'])
            cc_factory._intake(spec)
            cc_factory._request_target(request, spec)
            receipt = cc_factory._source_receipt(spec['source'])
            excerpt = receipt.get('excerpt')
            target = spec['targets'][0]
            if (spec['source']['reuse_approved'] is not True or receipt['kind'] != 'repository'
                    or receipt['revision'] != source['revision']
                    or receipt['file'] != source['file']
                    or canonical_repo(receipt['locator']).casefold() != source['repo'].casefold()
                    or (excerpt and not excerpt['first_line'] <= source['line'] <= excerpt['last_line'])
                    or target['scope'] != 'mapped' or target['target'] not in components):
                continue
        except (KeyError, TypeError, OSError, ValueError):
            continue
        yield request, entry


def manufacturing_links(root, run_id, lane):
    db = _db(root)
    try:
        return [dict(json.loads(data), launch_started=started) for data, started in db.execute(
            'SELECT m.data, d.started FROM manufactures AS m LEFT JOIN manufacture_dispatches AS d '
            'USING (factory_run_id, request_id) WHERE m.run_id=? AND m.lane=? ORDER BY m.rowid DESC',
            (run_id, lane))]
    finally:
        db.close()


def link_manufacture(root, run_id, lane, link):
    """Keep the exact task request even if the UI closes before qualification."""
    db = _db(root)
    try:
        with db:
            keys = (run_id, lane, link['factory_run_id'], link['request_id'])
            db.execute('INSERT OR IGNORE INTO manufactures VALUES (?,?,?,?,?)', (*keys, json.dumps(link)))
            row = db.execute('SELECT data FROM manufactures WHERE run_id=? AND lane=? AND factory_run_id=? '
                             'AND request_id=?', keys).fetchone()
            return json.loads(row[0])
    finally:
        db.close()


def claim_manufacture_dispatch(root, factory_run_id, request_id):
    """Reserve one Studio launch per request until a native job becomes visible."""
    db = _db(root)
    now, claim = time.time(), uuid.uuid4().hex
    try:
        with db:
            changed = db.execute(
                'INSERT INTO manufacture_dispatches VALUES (?,?,?,?) ON CONFLICT (factory_run_id,request_id) '
                'DO UPDATE SET claim=excluded.claim, started=excluded.started '
                'WHERE manufacture_dispatches.started <= ?',
                (factory_run_id, request_id, claim, now, now - MANUFACTURE_LAUNCH_GRACE)).rowcount
        return claim if changed else None
    finally:
        db.close()


def release_manufacture_dispatch(root, factory_run_id, request_id, claim):
    """Release only this launch claim after a synchronous dispatch failure."""
    db = _db(root)
    try:
        with db:
            db.execute('DELETE FROM manufacture_dispatches WHERE factory_run_id=? AND request_id=? AND claim=?',
                       (factory_run_id, request_id, claim))
    finally:
        db.close()



def retry(root, run_id):
    if not root or not (root / 'swarm.sqlite').is_file():
        raise KeyError('Unknown swarm')
    db = _db(root)
    try:
        with db:
            db.execute('BEGIN IMMEDIATE')
            value = db.execute('SELECT updated,data FROM runs WHERE id=?', (run_id,)).fetchone()
            if not value:
                raise KeyError('Unknown swarm')
            updated, data = value
            row = json.loads(data)
            if row['status'] == 'running' and time.time() - updated <= DEADLINE:
                return row
            if row['status'] == 'completed':
                return row
            active = [json.loads(v[0]) for v in db.execute(
                'SELECT data FROM runs WHERE updated>?', (time.time()-DEADLINE,))]
            if sum(item['status'] == 'running' for item in active) >= 3:
                raise RuntimeError('Three repository swarms are already active')
            for lane in row['lanes']:
                if lane['status'] != 'completed':
                    previous = {k:v for k,v in lane.items() if k not in ('name','attempts')}
                    attempts = lane.get('attempts', []) + [previous]
                    name = lane['name']
                    lane.clear()
                    lane.update(name=name, status='queued', attempts=attempts)
            if row.get('error'):
                row.setdefault('previous_errors', []).append(row.pop('error'))
            row['status'] = 'running'
            db.execute('UPDATE runs SET updated=?,data=? WHERE id=?',
                       (time.time(),json.dumps(row),run_id))
    finally:
        db.close()
    return _start(root,row)


def publish(root, repo, revision, artifact, *, name, kind, status, detail):
    """Attach a trusted worker's original evidence to its exact public source revision."""
    repo = canonical_repo(repo)
    if not re.fullmatch('[0-9a-f]{40}|[0-9a-f]{64}', revision):
        raise ValueError('Publish the complete source commit')
    if status not in {'passed', 'failed', 'skipped', 'partial'}:
        raise ValueError('Use the observed test outcome')
    if not all(isinstance(v, str) and 0 < len(v) <= limit
               for v, limit in ((name, 160), (kind, 80), (detail, 2500))):
        raise ValueError('Evidence needs a bounded name, kind and observed detail')
    with artifact.open('rb') as f:
        content = f.read(2 * 1024 * 1024 + 1)
    if not 0 < len(content) <= 2 * 1024 * 1024:
        raise ValueError('Supply a nonempty evidence artifact of up to 2 MiB')
    digest = sha256(content).hexdigest()
    metadata = dict(name=name, kind=kind, status=status, detail=detail, artifact=artifact.name,
                    download='/api/factory/capsule-swarm/evidence/' + digest)
    db = _db(root)
    try:
        with db:
            db.execute('INSERT OR REPLACE INTO evidence VALUES (?,?,?,?,?)',
                       (repo.casefold(), revision, digest, json.dumps(sanitize(metadata)), content))
    finally:
        db.close()
    return digest


def evidence_content(root, digest):
    if not root or not (root / 'swarm.sqlite').is_file() or not re.fullmatch('[0-9a-f]{64}', digest):
        return None
    db = _db(root)
    try:
        row = db.execute('SELECT content,metadata FROM evidence WHERE digest=? LIMIT 1', (digest,)).fetchone()
        if row:
            return row[0], json.loads(row[1])['artifact']
        return None
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=publish.__doc__)
    parser.add_argument('--root', required=True, type=Path)
    for field in ('repo','revision','name','kind','status','detail'):
        parser.add_argument('--' + field, required=True)
    parser.add_argument('artifact', type=Path)
    print(publish(**vars(parser.parse_args())))
