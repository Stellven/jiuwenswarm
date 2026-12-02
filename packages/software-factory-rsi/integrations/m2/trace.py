"""Read one M2 Factory run from its SQLite index and content-addressed files."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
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
    def __init__(self, db, home, task, verify_files):
        self.db = db
        self.home = home
        self.task = task
        self.verify_files = verify_files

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
        expected = digest(f"{self.task}\0{pid}\0{values['idem_key']}".encode())[:24]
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
        if release:
            release_ref = releases.get(sha)
            require(release_ref and document_digest(release['document']) == sha, 'Release document identity mismatch')
        arms = {}
        for arm, spec in lab_task['arms'].items():
            subject = package['subjects'][spec['subject']]
            arms[arm] = dict(subject=spec['subject'], kind=subject['kind'], identity=subject['identity'],
                             build_attempt_id=subject.get('build_attempt_id'))
        out = dict(request_id=rid, lab_task_id=values['lab_task_id'], package_id=pid, package=package_ref,
                   contract_id=contract['id'], contract_sha256=contract['sha256'], arms=arms,
                   release_digest=sha, release=release_ref, admitted_release_digest=None,
                   report_status='no_ingested_report', report=None)
        if report_row:
            self.report(out, report_row, lab_task)
        return out

    def report(self, out, row, lab_task):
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
            out['admitted_release_digest'] = receipt['release_digest']
            report['admission_id'] = receipt.get('admission_id')
        out['report_status'] = 'valid'
        report.update(outcome=body['outcome'], lab=body['lab'], limits=body['limits'], checks=body['checks'],
                      not_run=body['not_run'], files=[], trials=[], results=[
                          dict(cell, report_pointer=f'/body/results/{i}') for i, cell in enumerate(body['results'])])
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
            ref, doc = self.artifact(aid, document=True)
            sha = aid[len('release:'):]
            require(doc['schema'] == 'factory.release/1' and document_digest(doc) == sha, 'Invalid sealed release')
            releases[sha] = ref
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


def trace_run(home, run_id, origin_home=None, verify_files=False):
    require(re.fullmatch('[0-9a-f]{24}', run_id), 'Expected a 24-character Factory run ID')
    home = Path(home).expanduser().resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix='rsi-trace-') as directory:
        snapshot(home, Path(directory))
        uri = (Path(directory) / 'factory.sqlite').as_uri() + '?mode=ro'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA query_only=ON')
            db.execute('BEGIN')
            matches = [task for (task,) in db.execute('SELECT task_id FROM tasks')
                       if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', task)
                       and factory_run_id(origin_home or str(home), task) == run_id]
            require(len(matches) == 1, 'Factory run ID did not resolve uniquely in this home')
            return dict(run_id=run_id, **Trace(db, home, matches[0], verify_files).read())


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', required=True)
    parser.add_argument('--run-id', required=True)
    parser.add_argument('--origin-home', help='Exact original Factory home path for a relocated snapshot')
    parser.add_argument('--verify-files', action='store_true', help='Also hash raw evidence attachments')
    args = parser.parse_args()
    try:
        result = trace_run(args.home, args.run_id, args.origin_home, args.verify_files)
        print(json.dumps(result, allow_nan=False))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, AttributeError) as exc:
        sys.exit(f'M2 trace failed: {exc}')
