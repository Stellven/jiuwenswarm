"""Read M2 Factory traces and observer pages from SQLite and content-addressed files."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
from pathlib import Path
import re
import shutil
import signal
import sqlite3
import sys
import tempfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def document_digest(document):
    data = json.dumps(document, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    return digest(data.encode())


def require(condition, message):
    if not condition:
        raise ValueError(message)


def factory_run_id(source_home, task_id):
    return digest(f'{source_home}\0{task_id}'.encode())[:24]


class Trace:
    def __init__(self, db, home, task, verify_files, *, include_results=True):
        self.db = db
        self.home = home
        self.task = task
        self.verify_files = verify_files
        self.include_results = include_results

    def artifact(self, artifact_id, *, document=False):
        row = self.db.execute(
            'SELECT artifact_id, sha256, size, media_type, location, complete FROM artifacts '
            'WHERE task_id=? AND artifact_id=?', (self.task, artifact_id)).fetchone()
        require(row and row['complete'] == 1, f'Missing or incomplete artifact: {artifact_id}')
        ref = dict(row)
        del ref['complete']
        sha = ref['sha256']
        require(re.fullmatch('[a-f0-9]{64}', sha) and ref['location'] == f'artifacts/{sha[:2]}/{sha}',
                f'Invalid artifact location: {artifact_id}')
        path = self.home / ref['location']
        require(path.resolve() == path and path.is_file() and path.stat().st_size == ref['size'],
                f'Artifact path or size mismatch: {artifact_id}')
        ref['verification'] = 'size_only'
        value = None
        if document or self.verify_files:
            with path.open('rb') as source:
                if document:
                    data = source.read()
                    computed = digest(data)
                else:
                    hasher = hashlib.sha256()
                    for chunk in iter(lambda: source.read(1024 * 1024), b''):
                        hasher.update(chunk)
                    computed = hasher.hexdigest()
            require(computed == sha, f'Artifact SHA-256 mismatch: {artifact_id}')
            ref['verification'] = 'sha256'
            if document:
                value = json.loads(data)
        return ref, value

    def request(self, request_row, report_row, releases):
        values = json.loads(request_row['values'])
        pid, rid = values['package_id'], values['request_id']
        idem_key = values['idem_key']
        require(isinstance(idem_key, str), 'Invalid native request idempotency key')
        expected = digest(f'{self.task}\0{pid}\0{idem_key}'.encode())[:24]
        require(rid == 'labreq-' + expected and request_row['obs_id'] == rid + ':request',
                'Request identity mismatch')
        package_id = 'lab-package:' + pid
        require(package_id in json.loads(request_row['source_artifacts']), 'Missing package reference')
        package_ref, package = self.artifact(package_id, document=True)
        unsigned = {k: v for k, v in package.items() if k != 'package_id'}
        require(package['schema'] == 'factory.lab-package/1' and package['origin']['task_id'] == self.task
                and package['package_id'] == pid == 'labpkg-' + document_digest(unsigned)[:32],
                'Sealed package identity mismatch')
        lab_task, contract = package['lab_task'], package['contract']
        require(lab_task['lab_task_id'] == values['lab_task_id'] and contract['id'] == values['contract'],
                'Request differs from sealed task or contract')
        release = package.get('release')
        sha = release['digest'] if release else None
        require(values.get('release_digest') == sha, 'Requested release differs from sealed release')
        release_ref = None
        release_doc = {}
        if release:
            release_ref = releases.get(sha)
            release_doc = release['document']
            require(release_ref and document_digest(release_doc) == sha, 'Release document identity mismatch')
        launch_arms = (release_doc.get('launch') or {}).get('arms', {})
        arms = {}
        for arm, spec in lab_task['arms'].items():
            subject = package['subjects'][spec['subject']]
            arms[arm] = dict(subject=spec['subject'], kind=subject['kind'], identity=subject['identity'],
                             build_attempt_id=subject.get('build_attempt_id'),
                             execution_options_sha256=document_digest(dict(args=spec.get('args', []),
                                                                           env=spec.get('env', {}))),
                             release_launch_sha256=document_digest(launch_arms[arm]) if arm in launch_arms else None)
        contract_doc = contract.get('document') or {}
        target = contract_doc.get('target')
        lab_profile = ((lab_task.get('constraints') or {}).get('lab_profile')
                       or (target.get('profile') if isinstance(target, dict) else target))
        out = dict(request_id=rid, lab_task_id=values['lab_task_id'], package_id=pid, package=package_ref,
                   contract_id=contract['id'], contract_sha256=contract['sha256'], arms=arms,
                   lab_profile=lab_profile, rsi_reproduction=idem_key.startswith('m2-reproduction/'),
                   release_digest=sha, release=release_ref, admitted_release_digest=None,
                   report_status='no_ingested_report', report=None)
        if report_row:
            self.report(out, report_row, lab_task, release_doc)
        return out

    def report(self, out, row, lab_task, release_doc):
        rid, pid = out['request_id'], out['package_id']
        vals = json.loads(row['values'])
        sources = json.loads(row['source_artifacts'])
        report_id = rid + ':report.json'
        require(vals['request_id'] == rid and vals['package_id'] == pid and report_id in sources
                and vals.get('release_digest') == out['release_digest'], 'Report observation linkage mismatch')
        ref, message = self.artifact(report_id, document=True)
        require(message['schema'] == 'factory.lab-message/1' and message['type'] == 'report'
                and message['sender'] == 'lab' and message['request_id'] == rid, 'Wrong report envelope')
        report = out['report'] = dict(observation_id=row['obs_id'], artifact=ref)
        if vals['valid'] is not True:
            out['report_status'] = 'invalid'
            report['problems'] = vals['problems']
            return
        body = message['body']
        require(body['schema'] == 'factory.lab-report/1' and body['request_id'] == rid and body['package_id'] == pid
                and body['lab_task_id'] == out['lab_task_id'] and body['contract']['id'] == out['contract_id']
                and body['contract']['sha256'] == out['contract_sha256'], 'Wrong report body')
        for field in ('outcome', 'results', 'checks', 'not_run'):
            require(body[field] == vals[field], f'Report observation differs from artifact: {field}')
        if out['release_digest']:
            receipt = body.get('admission') or {}
            expected = dict(request_id=rid, package_id=pid, release_digest=out['release_digest'],
                            decision='admitted', contract_sha256=out['contract_sha256'])
            require(all(receipt.get(k) == v for k, v in expected.items()), 'Wrong release admission receipt')
            require(receipt.get('admission_id') == vals.get('admission_id'), 'Admission ID differs from observation')
            launch = release_doc.get('launch', {}).get('digest')
            require(not launch or receipt.get('launch_digest') == launch, 'Admission launch differs from the sealed release')
            out['admitted_release_digest'] = receipt['release_digest']
            report['admission_id'] = receipt.get('admission_id')
            if self.include_results:
                pack = release_doc.get('pack')
                if pack:
                    pack_sha = document_digest(pack['members'])
                    require((receipt.get('pack') or {}).get('sha256') == pack_sha,
                            'Admission pack differs from the sealed release')
                    report['admitted_pack_sha256'] = pack_sha
                workload = release_doc.get('workload')
                if workload:
                    assets = [dict(name=item['name'], sha256=item['sha256']) for item in workload['assets']]
                    require(receipt.get('workload', assets) == assets, 'Admission workload differs from the sealed release')
                    report['admitted_workload_sha256'] = document_digest(assets)
        out['report_status'] = 'valid'
        report.update(outcome=body['outcome'], lab=body['lab'], limits=body['limits'], checks=body['checks'],
                      not_run=body['not_run'], files=[], trials=[])
        if self.include_results:
            report['setup'] = body.get('setup')
            report['builds'] = {subject: {key: build[key] for key in ('head_tree', 'executable_sha256', 'image_id')
                                         if key in build} for subject, build in (body.get('builds') or {}).items()}
            report['results'] = [dict(cell, report_pointer=f'/body/results/{i}') for i, cell in enumerate(body['results'])]
        else:
            report['result_count'] = len(body['results'])
        # QueueAdapter exports one result document per test/arm, including a single result for an A/B pair.
        attempts = {}
        if (body.get('setup') or {}).get('runner') == 'factory lab queue (jobq)':
            for test in lab_task['tests']:
                for arm in ([None] if 'compare' in test else test['arms']):
                    name = f"attempt-{test['id']}-{arm or 'ab'}.json"
                    require(name not in attempts, 'Ambiguous queue trial attachment name')
                    attempts[name] = (test['id'], arm)
        attached = {item['name']: item['sha256'] for item in message['files']}
        declared = {item['name']: item['sha256'] for item in body['files']}
        ingested = {item['name']: item['sha256'] for item in vals['files']}
        require(attached == ingested and all(attached.get(k) == v for k, v in declared.items()),
                'Report attachment lists differ')
        for item in vals['files']:
            name, sha = item['name'], item['sha256']
            aid = f'{rid}:file:{sha[:16]}:{name}'
            require(item['artifact_id'] == aid and aid in sources, 'Attachment identity mismatch')
            ref, result = self.artifact(aid, document=name in attempts)
            require(ref['sha256'] == sha, 'Attachment digest differs from report')
            report['files'].append(dict(ref, name=name))
            if name in attempts:
                test, arm = attempts[name]
                require(isinstance(result.get('attempt_id'), str) and result['attempt_id'], 'Missing queue attempt ID')
                key = f'{rid}:{test}' if arm is None else f'{rid}:{test}:{arm}'
                native = self.db.execute(
                    "SELECT attempt_id FROM attempts WHERE task_id=? AND kind='lab' AND attempt_id=? AND idem_key=?",
                    (self.task, result['attempt_id'], key)).fetchone()
                report['trials'].append(dict(attempt_id=result['attempt_id'], test_id=test, arm=arm,
                                             state=result.get('state'), outcome=result.get('execution_outcome'),
                                             evidence_id=aid, native_attempt_id=native[0] if native else None))

    def read(self):
        state = self.home / 'sessions' / (self.task + '.state.json')
        require(state.resolve() == state, 'Unexpected controller state path')
        if state.is_file():
            outcome = json.loads(state.read_bytes()).get('outcome')
            terminal = {'accept', 'reject', 'report_inconclusive', 'partial', 'stop_missing_prerequisite'}
        else:
            row = self.db.execute('SELECT action FROM decisions WHERE task_id=? ORDER BY rev DESC LIMIT 1',
                                  (self.task,)).fetchone()
            outcome = json.loads(row[0]).get('type') if row else None
            terminal = {'accept', 'reject', 'report_inconclusive', 'partial'}
        releases = {}
        for (aid,) in self.db.execute(
                "SELECT artifact_id FROM artifacts WHERE task_id=? AND artifact_id GLOB 'release:*' ORDER BY artifact_id",
                (self.task,)):
            sha = aid[len('release:'):]
            releases[sha] = self.release(sha)
        observations = self.db.execute(
            """SELECT obs_id, kind, "values", source_artifacts FROM observations
               WHERE task_id=? AND kind IN ('lab_request','lab_report') ORDER BY obs_id""", (self.task,))
        requests, reports = [], {}
        for row in observations:
            if row['kind'] == 'lab_request':
                requests.append(row)
            else:
                reports[row['obs_id']] = row
        links = []
        for row in requests:
            rid = json.loads(row['values'])['request_id']
            links.append(self.request(row, reports.pop(rid + ':report', None), releases))
        require(not reports, 'Report without matching request')
        native = []
        rows = self.db.execute(
            """SELECT a.attempt_id, a.state, o.obs_id, o.host_run, o.source_artifacts, o."values"
               FROM attempts a LEFT JOIN observations o ON o.task_id=a.task_id
               AND o.obs_id=a.attempt_id || ':observation' AND o.kind IN ('lab_result','ab_result')
               WHERE a.task_id=? AND a.kind='lab' ORDER BY a.attempt_id""", (self.task,))
        for row in rows:
            trial = dict(attempt_id=row['attempt_id'], state=row['state'], observation_id=row['obs_id'],
                         release_digest=None, evidence=[])
            if row['obs_id']:
                require(json.loads(row['host_run']).get('attempt_id') == row['attempt_id'], 'Wrong native attempt')
                values = json.loads(row['values'])
                for field in ('execution_outcome', 'evidence_completeness', 'image_id', 'ratio', 'gate'):
                    if field in values:
                        trial[field] = values[field]
                trial['evidence'] = [self.artifact(aid)[0] for aid in json.loads(row['source_artifacts'])]
            native.append(trial)
        return dict(schema='software-factory-rsi/run-trace/1', task_id=self.task, factory_outcome=outcome,
                    finished=outcome in terminal, releases=[dict(release_digest=k, artifact=v) for k, v in releases.items()],
                    requests=links, native_trials=native)

    def release(self, sha):
        ref, doc = self.artifact('release:' + sha, document=True)
        require(doc['schema'] == 'factory.release/1' and document_digest(doc) == sha, 'Invalid sealed release')
        return ref

    def observed_report(self, report_row, source_home):
        identity = re.fullmatch(r'(labreq-[0-9a-f]{24}):report', report_row['obs_id'])
        require(identity, 'Report observation identity mismatch')
        rid = identity[1]
        row = self.db.execute(
            """SELECT obs_id, "values", source_artifacts FROM observations
               WHERE task_id=? AND obs_id=? AND kind='lab_request'""", (self.task, rid + ':request')).fetchone()
        require(row, 'Report without matching request')
        sha = json.loads(row['values']).get('release_digest')
        request = self.request(row, report_row, {sha: self.release(sha)} if sha else {})
        report = request['report']
        result_count = report.get('result_count', 0)
        files = report.get('files', [])
        refs = [report['artifact'], request['package'], request['release'], *files[:64]]
        fields = ('artifact_id', 'sha256', 'size', 'location', 'verification')
        evidence = [{key: ref[key] for key in fields} for ref in refs if ref is not None]
        return dict(schema='software-factory-rsi/observed-report/1', run_id=factory_run_id(source_home, self.task),
                    source_home=source_home, task_id=self.task, request_id=rid, observation_id=report['observation_id'],
                    package_id=request['package_id'], lab_task_id=request['lab_task_id'],
                    contract_id=request['contract_id'], contract_sha256=request['contract_sha256'],
                    release_digest=request['release_digest'], admitted_release_digest=request['admitted_release_digest'],
                    report_status=request['report_status'], outcome=report.get('outcome'), artifact=evidence[0],
                    evidence=evidence, attachment_count=len(files),
                    result_count=result_count, result_pointers=[f'/body/results/{i}' for i in range(min(result_count, 64))])


def snapshot(home, destination):
    # As in M2's live monitor, copy the DB and its committed WAL together. SQLite may
    # create a shared-memory sidecar even for mode=ro. Open only the private copy.
    paths = [home / 'factory.sqlite', home / 'factory.sqlite-wal']

    def stamp(path):
        try:
            info = path.stat()
            return info.st_ino, info.st_size, info.st_mtime_ns
        except FileNotFoundError:
            return None

    for _ in range(5):
        before = [stamp(path) for path in paths]
        require(before[0], 'Factory database missing')
        require(all(path.resolve() == path for path in paths), 'Unexpected database path')
        try:
            for path, info in zip(paths, before):
                target = destination / path.name
                if info:
                    shutil.copyfile(path, target)
                elif target.exists():
                    target.unlink()
        except FileNotFoundError:
            continue
        if before == [stamp(path) for path in paths]:
            return
    raise ValueError('Factory database changed while copying; retry the lookup')


@contextmanager
def snapshot_db(home, prefix):
    with tempfile.TemporaryDirectory(prefix=prefix) as directory:
        snapshot(home, Path(directory))
        uri = (Path(directory) / 'factory.sqlite').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            yield db


def trace_run(home, run_id, origin_home=None, verify_files=False):
    require(re.fullmatch('[0-9a-f]{24}', run_id), 'Expected a 24-character Factory run ID')
    home = Path(home).expanduser().resolve(strict=True)
    with snapshot_db(home, 'rsi-trace-') as db:
        matches = [task for (task,) in db.execute('SELECT task_id FROM tasks')
                   if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', task)
                   and factory_run_id(origin_home or str(home), task) == run_id]
        require(len(matches) == 1, 'Factory run ID did not resolve uniquely in this home')
        return dict(run_id=run_id, **Trace(db, home, matches[0], verify_files).read())


def observe_reports(home, origin_home, task_cursor, report_cursor, retries):
    """Read a bounded page of runs and reports, plus independently retry failed reports."""
    home = Path(home).expanduser().resolve(strict=True)
    source_home = origin_home or str(home)
    with snapshot_db(home, 'rsi-observer-') as db:
        # Rowids are only watermarks inside this database generation. Report
        # identities are independently keyed by run, request and artifact digest.
        tasks = db.execute('SELECT rowid, task_id FROM tasks WHERE rowid>? ORDER BY rowid LIMIT 65',
                           (task_cursor,)).fetchall()
        observations = db.execute(
            "SELECT rowid, task_id, obs_id FROM observations WHERE rowid>? AND kind='lab_report' ORDER BY rowid LIMIT 9",
            (report_cursor,)).fetchall()
        runs = []
        for row in tasks[:64]:
            task_cursor, task = row['rowid'], row['task_id']
            if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', task):
                runs.append(dict(task_id=task, run_id=factory_run_id(source_home, task), source_home=source_home))
        page = [(row['task_id'], row['obs_id']) for row in observations[:8]]
        if len(observations) > 8:
            report_cursor = observations[7]['rowid']
        else:
            report_cursor = max(report_cursor, db.execute('SELECT max(rowid) FROM observations').fetchone()[0] or 0)
        rows = []
        for task, observation in dict.fromkeys([*page, *map(tuple, retries)]):
            entry = dict(task_id=task, observation_id=observation, run_id=factory_run_id(source_home, task))
            try:
                require(re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', task), 'Invalid Factory task ID')
                row = db.execute(
                    """SELECT obs_id, "values", source_artifacts FROM observations
                       WHERE task_id=? AND obs_id=? AND kind='lab_report'""", (task, observation)).fetchone()
                require(row, 'Report observation is unavailable')
                entry['packet'] = Trace(db, home, task, False, include_results=False).observed_report(row, source_home)
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
                entry['error'] = str(exc)[:1000]
            rows.append(entry)
        return dict(task_cursor=task_cursor, report_cursor=report_cursor,
                    more=len(observations) > 8 or len(tasks) > 64, runs=runs, rows=rows)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--run-id')
    mode.add_argument('--observer-cursor', type=int)
    parser.add_argument('--observer-task-cursor', type=int, default=0)
    parser.add_argument('--origin-home', help='Exact original Factory home path for a relocated snapshot')
    parser.add_argument('--verify-files', action='store_true', help='Also hash raw evidence attachments')
    parser.add_argument('--observer-retries', default='[]')
    args = parser.parse_args()
    try:
        if args.observer_cursor is None:
            result = trace_run(args.home, args.run_id, args.origin_home, args.verify_files)
        else:
            signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
            retries = json.loads(args.observer_retries)
            require(args.observer_cursor >= 0 and args.observer_task_cursor >= 0 and isinstance(retries, list) and len(retries) <= 4
                    and all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(value, str) for value in pair)
                            for pair in retries), 'Invalid observer cursor or retry list')
            result = observe_reports(args.home, args.origin_home, args.observer_task_cursor, args.observer_cursor, retries)
        print(json.dumps(result, allow_nan=False))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f'M2 trace failed: {exc}')
