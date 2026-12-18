"""Read M2 Factory traces and observer pages from SQLite and content-addressed files."""
import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import math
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


SCHEDULER = 'jiuwenswarm.factory.scheduler_actions'
CC_FACTORY = {'by': 'cc_factory', 'module': 'jiuwenswarm.factory.cc_factory'}
CC_REGISTRATION = {'by': 'cc_factory', 'module': 'cc_selection'}
CC_FACTORY_KINDS = ('cc_factory_job', 'cc_factory_stage', 'cc_factory_result',
                    'cc_factory_qualification', 'cc_factory_wait')
PATCH_POLICY = 'cc-factory-exact-patch/1'
CC_FACTORY_POLICIES = {'cc-factory-fixture/1', 'cc-factory-fixture/2', PATCH_POLICY}
CC_QUALIFICATION_KINDS = ('cc_unit_verification', 'cc_admission_assessment')
CC_REQUEST_KINDS = ('cc_request', 'cc_request_dispatch', 'cc_request_expired', 'cc_request_resolved')


def fields(value, names):
    return {key: value[key] for key in names.split() if key in value}


def is_digest(value):
    return isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value) is not None


def is_timestamp(value):
    return type(value) in (float, int) and math.isfinite(value) and value >= 0


def source_receipt(value):
    if value is None:
        return None
    require(isinstance(value, dict), 'Invalid CC Factory source receipt')
    receipt = {key: item for key, item in fields(value, 'kind locator revision license file symbol component '
                                                  'cc parent_release patch_artifact_id patch_sha256 check_profile proposal_id').items()
               if isinstance(item, str)}
    receipt['sha256'] = value['sha256'] if is_digest(value.get('sha256')) else None
    return receipt


class Trace:
    def __init__(self, db, home, task, verify_files, *, include_results=True, max_document_bytes=None):
        self.db = db
        self.home = home
        self.task = task
        self.verify_files = verify_files
        self.include_results = include_results
        self.max_document_bytes = max_document_bytes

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
                    limit = self.max_document_bytes
                    data = source.read() if limit is None else source.read(limit + 1)
                    require(limit is None or len(data) <= limit, f'Artifact document exceeds the read limit: {artifact_id}')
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

    def capsule_release(self, release, cc):
        if release is None:
            return None
        require(is_digest(release), 'Invalid CC release digest')
        path = self.home / 'ccstore' / 'releases' / release / 'manifest.json'
        require(path.resolve() == path, f'Unexpected CC release manifest path: {release}')
        if not path.exists():
            return dict(release_digest=release, manifest=None, status='no_local_manifest')
        data = path.read_bytes()
        require(digest(data) == release, f'CC release manifest digest mismatch: {release}')
        manifest = json.loads(data)
        require(manifest['format'] == 'cc-release/2' and manifest['declaration']['id'] == cc,
                f'CC release manifest identity mismatch: {release}')
        summary = dict(location=path.relative_to(self.home).as_posix(), sha256=release,
                       version=manifest['declaration']['version'])
        if 'native_runner' in manifest:
            summary['native_runner'] = manifest['native_runner']
        return dict(release_digest=release, status='manifest_verified', manifest=summary)

    def planner_history(self, run_id):
        """Link the scheduler's account to the original graph and the actual graph mutation."""
        handoff = None
        requests = {}
        outcomes = []
        repins = {}
        rows = self.db.execute(
            """SELECT obs_id, kind, host_run, "values" FROM observations WHERE task_id=?
               AND kind IN ('release_contract','replan_request','replan_result','operator_contract_revision')
               ORDER BY rowid""",
            (self.task,))
        for ref, kind, host_json, data in rows:
            value, host = json.loads(data), json.loads(host_json)
            if kind == 'release_contract':
                entry = value.get('planner_handoff')
                if not entry or host != {'by': 'scheduler_handoff', 'module': 'jiuwenswarm.factory.run_record'}:
                    continue
                require(handoff is None and entry.get('run_id') == run_id, 'Ambiguous or unrelated planner handoff')
                expected = entry.get('outputs', {}).get('graph.json')
                graph = self.home / 'planner_handoff' / 'graph.json'
                require(is_digest(expected) and is_digest(entry.get('plan_record_sha256')), 'Invalid planner handoff')
                verified = graph.is_file() and graph.resolve() == graph and digest(graph.read_bytes()) == expected
                handoff = dict(observation_id=ref, source_plan_id=entry['source_plan_id'], graph_sha256=expected,
                               plan_record_sha256=entry['plan_record_sha256'], graph_verified=verified)
            elif kind == 'operator_contract_revision' and host == {'by': 'factory operator revise'}:
                key = (value.get('contract_file'), value.get('graph_rev_after'))
                repins.setdefault(key, []).append(dict(observation_id=ref, **fields(value,
                    'graph_rev_before graph_rev_after contract_sha256 previous_sha256 contract_file')))
            elif host.get('module') == SCHEDULER and kind == 'replan_request' and host.get('by'):
                requests[ref] = dict(request_id=ref, **fields(value, 'node_id reason graph_rev evidence_ids plan_patch'), results=[])
            elif kind == 'replan_result' and host == {'by': 'controller', 'module': SCHEDULER}:
                outcomes.append((ref, value))
        for ref, value in outcomes:
            request = requests.get(value.get('request_id'))
            if request is None:
                continue
            result = dict(observation_id=ref, **fields(value, 'outcome graph_rev contract_revision error stop_reason'))
            rev = value.get('graph_rev')
            if value.get('outcome') == 'revised' and type(rev) is int and rev >= 0:
                revisions = repins.get((str(value.get('contract_revision')) + '.json', rev), [])
                if len(revisions) == 1:
                    result['contract_repin'] = revisions[0]
                if revisions and (len(revisions) != 1 or revisions[0]['graph_rev_before'] == rev):
                    request['results'].append(result)
                    continue
                patch_id = f'{self.task}:plan:{rev}'
                row = self.db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? AND obs_id=?',
                                      (self.task, 'taskgraph_patch', patch_id)).fetchone()
                patch = json.loads(row[0]) if row else {}
                if (request.get('graph_rev') == rev - 1 and patch.get('task_id') == self.task and patch.get('rev') == rev and
                        patch.get('parent_rev') == rev - 1 and patch.get('patch', {}).get('revise')):
                    result['applied_patch'] = dict(observation_id=patch_id, **fields(patch, 'rev parent_rev patch'))
            request['results'].append(result)
        return dict(run_id=run_id, task_id=self.task, handoff=handoff, requests=list(requests.values()))

    def capsule_evidence(self):
        kinds = (*CC_REQUEST_KINDS, *CC_FACTORY_KINDS, *CC_QUALIFICATION_KINDS,
                 'cc_request_registration', 'node_check', 'node_dispatch_binding',
                 'replan_request', 'replan_result', 'cc_wave_finding', 'cc_roi_repair_nomination')
        rows = self.db.execute(f'SELECT * FROM observations WHERE task_id=? AND kind IN '
                               f'({",".join("?" for _ in kinds)}) ORDER BY rowid', (self.task, *kinds))
        records = {row['obs_id']: row for row in rows}
        requests, jobs, registrations, qualifications, bindings, findings = {}, {}, {}, {}, {}, []
        quarantines, repair_nominations = [], []

        def cited(row, names):
            return dict(observation_id=row['obs_id'], kind=row['kind'], recorded_at=row['created'],
                        provenance=json.loads(row['host_run']), limitations=row['limitations'],
                        evidence=[self.artifact(aid)[0] for aid in json.loads(row['source_artifacts'])],
                        values=fields(json.loads(row['values']), names))

        def lookup(ref, kind):
            row = records.get(ref)
            require(row is not None and row['kind'] == kind, f'Missing task-scoped {kind}: {ref}')
            return json.loads(row['values'])

        def request_for(value):
            key = value.get('request_id')
            require(key in requests, f'Missing task-scoped CC request: {key}')
            return requests[key]

        def verification_for(ref):
            value = lookup(ref, 'cc_unit_verification')
            require(value.get('evidence_task_id') == self.task, f'Wrong CC verification task: {ref}')
            source = self.db.execute('SELECT "values" FROM observations WHERE task_id=? AND obs_id=?',
                                     (self.task, value['evidence_id'])).fetchone()
            require(source, f'Missing task-scoped qualification evidence: {ref}')
            payload = json.dumps(json.loads(source[0]), ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
            require(digest(payload) == value['evidence_values_sha256'], f'Wrong qualification evidence digest: {ref}')
            return value

        def check_stage_links(value):
            for key, stage in (('checker_id', 'checker_author'), ('actor_id', 'actor_author'),
                               ('qualifier_id', 'qualifier'), ('defect_id', 'cc_defect')):
                if value.get(key):
                    evidence = lookup(value[key], 'cc_factory_stage')
                    require(all(evidence.get(field) == value.get(field) for field in ('job_id', 'request_id', 'target'))
                            and evidence['stage'] == stage, f'Wrong CC candidate stage: {value[key]}')

        for ref, row in records.items():
            kind, value, host = row['kind'], json.loads(row['values']), json.loads(row['host_run'])
            if kind in CC_REQUEST_KINDS:
                require(host.get('module') == SCHEDULER and host.get('by'), f'Wrong CC scheduler provenance: {ref}')
            elif kind in CC_FACTORY_KINDS:
                # Older rejected intake drafts omitted the redundant task ID in values.
                # Their immutable row, request, proposal, capsule and job are checked here and below.
                legacy_validation = (kind == 'cc_factory_stage' and value.get('stage') == 'intake_validation'
                                     and value.get('status') == 'rejected' and 'task_id' not in value
                                     and value.get('target') is not None)
                require(host == CC_FACTORY and row['task_id'] == self.task
                        and (value.get('task_id') == self.task or legacy_validation), f'Wrong CC Factory scope: {ref}')
            if kind == 'cc_roi_repair_nomination':
                origin = {'by': 'scheduler', 'module': 'jiuwenswarm.factory.cc_scorecard'}
                finding = records.get(value.get('finding_id'))
                require(host == origin and finding is not None and json.loads(finding['host_run']) == origin,
                        f'Invalid CC ROI repair nomination provenance: {ref}')
                source = lookup(value['finding_id'], 'cc_wave_finding')
                require(source.get('release') == value.get('parent_release') and source.get('cc_id') == value.get('cc')
                        and source.get('node_id') == value.get('node_id')
                        and (source.get('build_passed') is False or source.get('parity_passed') is False),
                        f'CC ROI repair nomination differs from the pinned finding: {ref}')
                repair_nominations.append(cited(row, 'node_id cc finding_id parent_release why'))
            elif kind == 'cc_request':
                cc = (value.get('target') or {}).get('cc')
                release = value.get('target_release')
                # Early scheduler requests could record only the capability, so an absent target remains explicit.
                require(release is None or cc, f'CC request pins a release without a target: {ref}')
                evidence_ids = value.get('evidence_ids', [])
                require(isinstance(evidence_ids, list) and all(isinstance(aid, str) for aid in evidence_ids),
                        f'Invalid CC request evidence: {ref}')
                request = cited(row, 'node_id kind capability why target target_version at deadline turn_id evidence_ids '
                                     'rsi_proposal_id')
                for aid in evidence_ids:
                    evidence = self.db.execute('SELECT type FROM evidence WHERE task_id=? AND id=? ORDER BY cursor LIMIT 1',
                                               (self.task, aid)).fetchone()
                    require(evidence, f'Missing task-scoped CC evidence: {aid}')
                    if evidence[0] == 'artifact' and not any(item['artifact_id'] == aid for item in request['evidence']):
                        request['evidence'].append(self.artifact(aid)[0])
                if proposal_id := value.get('rsi_proposal_id'):
                    proposal_row = self.db.execute(
                        'SELECT * FROM observations WHERE task_id=? AND obs_id=? AND kind=?',
                        (self.task, proposal_id, 'rsi_cc_proposal')).fetchone()
                    require(proposal_id in evidence_ids and proposal_row and json.loads(proposal_row['host_run'])
                            == {'by': 'rsi', 'module': 'rsi_cc_requests'}, f'Invalid RSI proposal: {proposal_id}')
                    proposal = cited(proposal_row, 'node_id cc mode finding_id rsi_finding_ref parent_release '
                                                   'patch_artifact_id patch_sha256 check_profile route_pin rsi_resolution_operation')
                    subject = proposal['values']
                    require(subject['node_id'] == value['node_id'] and subject['cc'] == cc
                            and subject['mode'] in ('new', 'indirect', 'direct')
                            and value['kind'] == ('new' if subject['mode'] == 'new' else 'fix')
                            and (not subject.get('parent_release') or subject['parent_release'] == release),
                            f'RSI proposal differs from the admitted request: {proposal_id}')
                    request['rsi_proposal'] = proposal
                current = self.capsule_release(release, cc)
                if current and current['manifest'] and value.get('target_version'):
                    require(current['manifest']['version'] == value['target_version'], f'Wrong current CC version: {ref}')
                requests[ref] = dict(request, request_id=ref, current_release=current,
                                     proposed_releases=[], actions=[], registration=None, factory_job_ids=[])
            elif kind == 'cc_factory_job':
                job_id = value['job_id']
                require(isinstance(job_id, str) and job_id and job_id not in jobs, f'Duplicate or invalid CC job: {ref}')
                job = cited(row, 'job_id request_id trigger targets deadline source previous_release started_at intake_sha256')
                job['values']['source'] = source_receipt(job['values'].get('source'))
                jobs[job_id] = dict(job, result=None, stages=[], waits=[])
            elif kind in CC_QUALIFICATION_KINDS:
                payload = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False).encode()
                require(ref == kind.replace('_', '-') + '-' + digest(payload), f'Wrong qualification identity: {ref}')
                qualifications[ref] = cited(row, 'identity evidence_id evidence_task_id evidence_values_sha256 unit '
                                            'verdict reasons observed tier checked_by policy_id policy_sha256 '
                                            'capabilities verification_ids claim_scope runtime_qualified scientific_benefit '
                                            'execution_authorized promotion_authorized')
                if kind == 'cc_unit_verification':
                    verification_for(ref)
                    findings.append(qualifications[ref])
                else:
                    for unit in value['verification_ids']:
                        if value.get('policy_id') in CC_FACTORY_POLICIES:
                            verification = lookup(unit, 'cc_factory_qualification')
                            identity = value['identity']
                            require(verification['release'] == identity['release']
                                    and verification['cc'] == identity['package_id'],
                                    f'Wrong Factory verification release: {unit}')
                        else:
                            verification = verification_for(unit)
                            require(verification['identity'] == value['identity'],
                                    f'Wrong CC verification release: {unit}')
            elif kind == 'node_dispatch_binding' and host:
                binding_key = (value['node_id'], value['digest'])
                require(binding_key not in bindings and value.get('task_id', self.task) == self.task,
                        f'Invalid CC checker binding: {ref}')
                bindings[binding_key] = value

        for job_id, job in jobs.items():
            if job['values'].get('request_id') is not None:
                request = request_for(job['values'])
                current = request['current_release'] or {}
                require(job['values'].get('previous_release') == current.get('release_digest'),
                        f'Wrong CC job previous release: {job_id}')
                request['factory_job_ids'].append(job_id)

        for ref, row in records.items():
            kind, value = row['kind'], json.loads(row['values'])
            if kind in CC_REQUEST_KINDS[1:]:
                request = request_for(value)
                require(value.get('node_id') == request['values'].get('node_id'), f'Wrong CC request node: {ref}')
                action = cited(row, 'request_id node_id to target capsule returncode deadline at how reason')
                if 'selected' in value:
                    selected = value['selected']
                    request_cc = (request['values'].get('target') or {}).get('cc')
                    require(selected['cc'] == request_cc, f'Wrong resolved capsule: {ref}')
                    if selected.get('registration'):
                        pin = lookup(selected['registration'], 'cc_request_registration')
                        require(selected['registration'] == 'cc-registration:' + request['request_id']
                                and pin['cc'] == selected['cc'] and pin['release'] == selected['release'],
                                f'Wrong selected registration: {ref}')
                    else:
                        request['proposed_releases'].append(dict(observation_id=ref, cc=request_cc,
                            **self.capsule_release(selected['release'], request_cc)))
                    action['values']['selected'] = fields(selected, 'cc version release capabilities registration')
                request['actions'].append(action)
            elif kind == 'cc_request_registration':
                request = request_for({'request_id': ref.removeprefix('cc-registration:')})
                target = request['values'].get('target') or {}
                proof = value['qualification']
                require(json.loads(row['host_run']) == CC_REGISTRATION and ref == 'cc-registration:' + request['request_id']
                        and proof['verdict'] == 'eligible' and value['cc'] == target.get('cc') == proof['identity']['package_id']
                        and value['release'] == proof['identity']['release'] and value['version'] == proof['identity']['version'],
                        f'Wrong CC registration identity: {ref}')
                for unit in proof['verification_ids']:
                    if proof['policy_id'] in CC_FACTORY_POLICIES:
                        verification = lookup(unit, 'cc_factory_qualification')
                        require(verification.get('policy_id', 'cc-factory-fixture/1') == proof['policy_id']
                                and verification['request_id'] == request['request_id'] and verification['verdict'] == 'passed'
                                and verification['cc'] == value['cc'] and verification['release'] == value['release'],
                                f'Wrong CC Factory registration receipt: {unit}')
                    else:
                        verification = verification_for(unit)
                        require(verification['identity'] == proof['identity'], f'Wrong CC verification release: {unit}')
                request['registration'] = registrations[ref] = cited(row, 'cc version release capabilities qualification')
                release = self.capsule_release(value['release'], value['cc'])
                require(release and (not release['manifest'] or release['manifest']['version'] == value['version']),
                        f'Wrong registered CC version: {ref}')
                request['proposed_releases'].append(dict(observation_id=ref, cc=value['cc'],
                                                        **release))
            elif kind in CC_FACTORY_KINDS[1:]:
                job = jobs.get(value.get('job_id'))
                request = request_for(value) if value.get('request_id') is not None else None
                if kind == 'cc_factory_wait' and value.get('job_id') is None:
                    require(request is not None, f'Unscoped CC wait: {ref}')
                    request['actions'].append(cited(row, 'request_id owner session_id status deadline at'))
                    continue
                require(job is not None and value.get('request_id') == job['values'].get('request_id'),
                        f'Wrong or missing CC job: {ref}')
                if kind == 'cc_factory_stage' and value['stage'] in ('intake_author', 'intake_validation'):
                    proposal = (request or {}).get('rsi_proposal') or {}
                    source = job['values'].get('source') or {}
                    require(source.get('kind') == 'rsi_proposal' and proposal.get('values', {}).get('mode') == 'new'
                            and source.get('proposal_id') == proposal['observation_id']
                            and value.get('target') in (None, proposal['values']['cc']),
                            f'Invalid request-scoped intake stage: {ref}')
                elif kind in ('cc_factory_stage', 'cc_factory_qualification'):
                    require(value['target'] in job['values']['targets'], f'Unknown CC Factory target: {ref}')
                if kind == 'cc_factory_stage':
                    stage = cited(row, 'job_id request_id target stage session_id status details started_at finished_at at')
                    job['stages'].append(stage)
                    if value['stage'] == 'cc_defect' and value['status'] == 'completed':
                        details = value['details']
                        current = (request or {}).get('current_release') or {}
                        require(is_digest(details.get('release')) and details['release'] ==
                                job['values']['previous_release'] == current.get('release_digest')
                                and 'expected' in details and 'actual' in details
                                and document_digest(details['expected']) != document_digest(details['actual']),
                                f'Invalid reproduced CC defect: {ref}')
                        quarantines.append(dict(
                            observation_id=ref, job_id=value['job_id'], request_id=value['request_id'],
                            release=details['release'], fixture=details['fixture'], call_key=details['call_key']))
                elif kind == 'cc_factory_wait':
                    job['waits'].append(cited(row, 'job_id request_id owner session_id status deadline at'))
                elif kind == 'cc_factory_qualification':
                    require(value['verdict'] in ('passed', 'failed') and value['release']
                            and value.get('previous_release') == job['values'].get('previous_release'),
                            f'Invalid CC qualification identity: {ref}')
                    if value.get('policy_id') == PATCH_POLICY:
                        proposal = (request or {}).get('rsi_proposal', {}).get('values', {})
                        require(proposal.get('mode') == 'direct' and value.get('operation') and value.get('route')
                                and value.get('scope') == 'exact_patch_operation'
                                and is_digest(value.get('profile_sha256')),
                                f'Missing patch verification profile: {ref}')
                        source = value['source']
                        patch = self.artifact(source['patch_artifact_id'])[0]
                        require(patch['sha256'] == source.get('patch_sha256') == source.get('sha256')
                                and all(source.get(k) == proposal.get(k) for k in
                                        ('cc', 'parent_release', 'patch_artifact_id', 'patch_sha256', 'check_profile'))
                                and source.get('parent_release') == value['previous_release'],
                                f'Patch or parent differs from the qualification: {ref}')
                    else:
                        require(value['scope'] == 'bounded_native_fixture'
                                and all(value[key] for key in ('checker_id', 'actor_id', 'qualifier_id')),
                                f'Invalid fixture qualification: {ref}')
                    check_stage_links(value)
                    qualification = cited(row, 'job_id request_id target cc release previous_release defect_id '
                                          'checker_id actor_id qualifier_id verdict checks scope source started_at finished_at at '
                                          'policy_id operation route native_runner_image profile_sha256 calls')
                    qualification['values']['source'] = source_receipt(value.get('source'))
                    require(qualification['values']['source'] == job['values']['source']
                            and is_digest((qualification['values']['source'] or {}).get('sha256')),
                            f'Wrong CC qualification source: {ref}')
                    qualification['release'] = self.capsule_release(value['release'], value['cc'])
                    if value.get('route') == 'ccv2-native-image':
                        manifest = qualification['release']['manifest'] or {}
                        require(isinstance(value.get('native_runner_image'), str)
                                and manifest.get('native_runner') == {
                                    'operation': value['operation'], 'image': value['native_runner_image']},
                                f'Qualification runner differs from the sealed CC release: {ref}')
                    qualifications[ref] = qualification
                    if value.get('checks'):
                        findings.append(dict(qualification, values=fields(qualification['values'],
                                             'job_id request_id target release checker_id qualifier_id verdict checks')))
                else:
                    require(job['result'] is None, f'Multiple CC Factory results for {value["job_id"]}')
                    job['result'] = cited(row, 'job_id request_id outcome reason candidates source started_at finished_at')

        factory_registrations = set()
        for job_id, job in jobs.items():
            result = job['result']
            if result is None:
                continue
            value = result['values']
            value['source'] = source_receipt(value.get('source'))
            require(value['source'] == job['values']['source'] and value.get('started_at') == job['values'].get('started_at'),
                    f'Wrong CC result source or start time: {job_id}')
            times = (value.get('started_at'), value.get('finished_at'))
            require(all(stamp is None or is_timestamp(stamp) for stamp in times), f'Invalid CC job timing: {job_id}')
            if None not in times:
                require(times[1] >= times[0], f'Invalid CC job timing sequence: {job_id}')
                value['elapsed_seconds'] = value['finished_at'] - value['started_at']
            request = request_for(value) if value.get('request_id') is not None else None
            value['candidates'] = [fields(candidate, 'target cc previous_release release status reasons source '
                                           'defect_id checker_id actor_id qualifier_id qualification_id registration_id')
                                   for candidate in value['candidates']]
            for candidate in value['candidates']:
                candidate['source'] = source_receipt(candidate.get('source'))
                refs = ('checker_id', 'actor_id', 'qualifier_id', 'defect_id')
                require(candidate['target'] in job['values']['targets'] and candidate['source'] == value['source']
                        and candidate.get('previous_release') == job['values'].get('previous_release'), 'Wrong CC candidate scope')
                check_stage_links(dict(candidate, job_id=job_id, request_id=value.get('request_id')))
                if candidate.get('qualification_id'):
                    receipt = lookup(candidate['qualification_id'], 'cc_factory_qualification')
                    require(receipt['job_id'] == job_id and all(receipt.get(key) == candidate.get(key)
                            for key in ('target', 'cc', 'release', 'previous_release', *refs)),
                            f'Wrong CC qualification: {candidate["qualification_id"]}')
                if candidate.get('registration_id'):
                    registration = registrations.get(candidate['registration_id'])
                    require(request and request['registration'] == registration and registration
                            and registration['values']['release'] == candidate['release']
                            and registration['values']['cc'] == candidate['cc'], 'Wrong CC candidate registration')
                    proof = registration['values']['qualification']
                    require(proof['policy_id'] in CC_FACTORY_POLICIES and value['outcome'] == 'experimental_admitted'
                            and proof['verification_ids'] == [candidate.get('qualification_id')],
                            'CC candidate registration differs from its terminal result')
                    factory_registrations.add(candidate['registration_id'])
                cc = candidate.get('cc')
                candidate['current_release'] = self.capsule_release(candidate.get('previous_release'), cc)
                candidate['proposed_release'] = self.capsule_release(candidate.get('release'), cc)
                if request and candidate['proposed_release']:
                    require(cc == (request['values'].get('target') or {}).get('cc'), 'Wrong CC proposal target')
                    request['proposed_releases'].append(dict(observation_id=result['observation_id'], cc=cc,
                                                             **candidate['proposed_release']))

        for ref, row in registrations.items():
            if row['values']['qualification']['policy_id'] in CC_FACTORY_POLICIES:
                require(ref in factory_registrations, f'No matching terminal CC Factory result for {ref}')

        for ref, row in records.items():
            if row['kind'] != 'node_check':
                continue
            value = json.loads(row['values'])
            output = value.get('output', '')
            if not (output.startswith('cc:') and 'subjects' in value and value.get('state') == 'finished'):
                continue
            require(ref.startswith(f'node-check:{value["node_id"]}:{output}:'), f'Wrong checker identity: {ref}')
            finding = cited(row, 'node_id output state passed outcome findings reason binding release session_id')
            cc = output.removeprefix('cc:')
            binding = bindings.get((value['node_id'], value.get('binding')))
            pin = (binding or {}).get('releases', {}).get(cc)
            require(pin and value.get('release', pin['release']) == pin['release'], f'Wrong checker release: {ref}')
            finding['values']['release'] = pin['release']
            finding['values']['rules'] = (value.get('agent_reply') or {}).get('rules', [])
            findings.append(finding)

        planner_advice = []
        for ref, row in records.items():
            if row['kind'] != 'replan_result':
                continue
            value = json.loads(row['values'])
            offered = value.get('capsule_advice')
            if not offered:
                continue
            require(isinstance(offered, list) and json.loads(row['host_run']) ==
                    {'by': 'controller', 'module': SCHEDULER}, f'Invalid planner advice provenance: {ref}')
            replan = lookup(value['request_id'], 'replan_request')
            replan_host = json.loads(records[value['request_id']]['host_run'])
            require(replan_host.get('module') == SCHEDULER and replan_host.get('by'),
                    f'Wrong planner request provenance: {ref}')
            pins = []
            for pin in offered:
                require(isinstance(pin, dict), f'Invalid planner advice pin: {ref}')
                request = request_for(pin)
                registration = request['registration']
                require(registration and pin.get('registration') == registration['observation_id']
                        and pin.get('node_id') == request['values']['node_id'] == replan['node_id']
                        and all(pin.get(key) == registration['values'].get(key)
                                for key in ('cc', 'release', 'version', 'capabilities')),
                        f'Planner advice differs from the task/node registration: {ref}')
                resolved = any(action['values'].get('selected', {}).get('registration') == pin['registration']
                               for action in request['actions'] if action['kind'] == 'cc_request_resolved')
                require(resolved, f'Planner advice capsule was not resolved: {ref}')
                proof_keys = 'claim_scope verification_ids runtime_qualified scientific_benefit'
                require(pin.get('qualification') == fields(registration['values']['qualification'], proof_keys),
                        f'Planner advice qualification differs from the registration: {ref}')
                pins.append(fields(pin, 'cc version release capabilities request_id registration node_id qualification'))
            result = cited(row, 'request_id outcome contract_revision graph_rev')
            planner_advice.append(dict(result, node_id=replan['node_id'], offered_capsules=pins))

        for job in jobs.values():
            result = job['result']
            if result is not None:
                times = result['values']
                started, ended = times.get('started_at'), times.get('finished_at')
                if is_timestamp(started) and is_timestamp(ended) and ended >= started:
                    times['elapsed_seconds'] = ended - started

        dispatches = []
        for ref, row in records.items():
            if row['kind'] != 'node_dispatch_binding':
                continue
            value = json.loads(row['values'])
            if (value.get('node_id'), value.get('digest')) not in bindings:
                continue
            sealed = {cc: fields(pin, 'release version') for cc, pin in value['releases'].items()}
            registrations_for_node = [
                registration['observation_id']
                for request in requests.values() if request['values']['node_id'] == value['node_id']
                if (registration := request['registration'])
                and sealed.get(registration['values']['cc']) == fields(registration['values'], 'release version')
            ]
            if registrations_for_node:
                dispatches.append(dict(cited(row, 'node_id digest final_digest generation'),
                                       releases=sealed, registration_ids=registrations_for_node))

        return dict(cc_requests=list(requests.values()), cc_factory_jobs=list(jobs.values()),
                    planner_capsule_advice=planner_advice, cc_dispatch_bindings=dispatches,
                    cc_release_quarantines=quarantines, cc_roi_repair_nominations=repair_nominations,
                    qualification_receipts=list(qualifications.values()), checker_findings=findings,
                    cc_evidence_unavailable=[label for values, label in (
                        (requests, 'no_recorded_cc_request'), (jobs, 'no_recorded_cc_factory_job'),
                        (qualifications, 'no_recorded_qualification_receipt'), (findings, 'no_recorded_checker_finding'),
                        (any((job['values']['source'] or {}).get('sha256') for job in jobs.values()),
                         'no_recorded_cc_source_digest'))
                        if not values])

    def request(self, request_row, report_row, releases):
        values = json.loads(request_row['values'])
        pid, rid = values['package_id'], values['request_id']
        idem_key = values['idem_key']
        require(isinstance(idem_key, str), 'Invalid native request idempotency key')
        package_id = 'lab-package:' + pid
        require(package_id in json.loads(request_row['source_artifacts']), 'Missing package reference')
        package_ref, package = self.artifact(package_id, document=True)
        unsigned = {k: v for k, v in package.items() if k != 'package_id'}
        require(package['schema'] == 'factory.lab-package/1' and package['origin']['task_id'] == self.task
                and package['package_id'] == pid == 'labpkg-' + document_digest(unsigned)[:32],
                'Sealed package identity mismatch')
        lab_task, contract = package['lab_task'], package['contract']
        # New senders enroll the sealed Factory run and retain the package digest.
        identity = pid
        if values.get('run_id') is not None:
            origin = (lab_task.get('extensions') or {}).get('factory.delivery-origin') or {}
            identity = origin.get('run_id')
            require(isinstance(identity, str) and identity and identity == values['run_id']
                    and values.get('package_sha256') == document_digest(package),
                    'Request differs from sealed run or package')
        expected = digest(f'{self.task}\0{identity}\0{idem_key}'.encode())[:24]
        require(rid == 'labreq-' + expected and request_row['obs_id'] == rid + ':request',
                'Request identity mismatch')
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
        out = self.sealed_request(package, package_ref, rid, sha, release_ref, release_doc,
                                  rsi_reproduction=idem_key.startswith('m2-reproduction/'))
        if report_row:
            self.report(out, report_row, lab_task, release_doc, package['origin'].get('node_id'))
        return out

    def compiled_request(self, row, releases=None):
        # The Lab Manager publishes the execution package and report under an
        # agent request derived from the v2 delivery. Its Factory store has no
        # scheduler lab_request observation for this separate Manager handoff.
        values = json.loads(row['values'])
        parent, rid, pid = values.get('v2_request_id'), values['request_id'], values['package_id']
        require(isinstance(parent, str) and parent and rid != parent and row['obs_id'] == rid + ':report',
                'Report without matching request or compiled delivery identity')
        package_ref, package = self.artifact('lab-package:' + pid, document=True)
        origin, lab_task, contract = package['origin'], package['lab_task'], package['contract']
        unsigned = {k: v for k, v in package.items() if k != 'package_id'}
        require(package['schema'] == 'factory.lab-package/1' and lab_task['schema'] == 'factory.lab-task/1'
                and origin['task_id'] == self.task and package['package_id'] == pid
                and pid == 'labpkg-' + document_digest(unsigned)[:32],
                'Compiled execution package identity mismatch')
        pins = lab_task['extensions']['factory.lab-package-v2']
        engine = values.get('engine_id')
        require(origin['v2_request_id'] == pins['v2_request_id'] == parent
                and origin['v2_package_id'] == pins['v2_package_id']
                and re.fullmatch(r'(?:labpkg-(?:[a-f0-9]{32}|[a-f0-9]{64})|[a-f0-9]{64})', pins['v2_package_id'])
                and pins.get('candidate_id') == origin.get('candidate_id')
                and is_digest(engine) and pins['engine_id'] == engine
                and any(subject['identity'].get('engine_id') == engine for subject in package['subjects'].values())
                and lab_task['subjects'] == package['subjects'],
                'Compiled package differs from its v2 delivery or engine')
        release = package['release']
        sha, release_doc = release['digest'], release['document']
        expected = digest(f'{parent}\0{sha}\0agent-exec'.encode())[:24]
        require(rid == 'labreq-' + expected and release_doc['schema'] == 'factory.release/1'
                and is_digest(sha) and document_digest(release_doc) == sha,
                'Compiled execution request or release identity mismatch')
        contract_doc = contract['document']
        target = contract_doc.get('target')
        profile = target.get('profile') if isinstance(target, dict) else target
        pin = dict(id=contract['id'], sha256=contract['sha256'])
        require(is_digest(contract['sha256'])
                and release_doc['contract'] == pin
                and lab_task['contract']['id'] == contract['id']
                and contract_doc.get('contract_id', contract['id']) == contract['id']
                and lab_task['constraints']['lab_profile'] == profile,
                'Compiled execution contract or profile mismatch')
        release_ref = (releases or {}).get(sha)
        out = self.sealed_request(package, package_ref, rid, sha, release_ref, release_doc)
        self.report(out, row, lab_task, release_doc, compiled=True)
        out.update(compiled_delivery=True, v2_request_id=parent, native_factory_run_id=origin.get('run_id'),
                   candidate_id=origin.get('candidate_id'), engine_id=engine, report_verdict=values.get('verdict'))
        return out

    def sealed_request(self, package, package_ref, rid, sha, release_ref, release_doc, *, rsi_reproduction=False):
        lab_task, contract = package['lab_task'], package['contract']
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
        out = dict(request_id=rid, lab_task_id=lab_task['lab_task_id'], package_id=package['package_id'], package=package_ref,
                   contract_id=contract['id'], contract_sha256=contract['sha256'], arms=arms,
                   lab_profile=lab_profile, rsi_reproduction=rsi_reproduction,
                   release_digest=sha, release=release_ref, admitted_release_digest=None,
                   report_status='no_ingested_report', report=None)
        if self.include_results:
            # Supply the orchestrator with declarations from the verified package. Keep
            # the immutable observer receipt and its on-disk identity unchanged.
            measurement = contract_doc.get('measurement') or {}
            model = (contract_doc.get('subject') or {}).get('model') or {}
            files = model.get('files') or []
            pinned_model = files and all(isinstance(f, dict) and re.fullmatch('[a-f0-9]{64}', f.get('sha256') or '') for f in files)
            out['comparison_plan'] = dict(
                primary=measurement.get('primary'),
                scope_sha256=document_digest(dict(target=target, model=model,
                    engine=contract_doc['subject'].get('engine', {}).get('name'), inputs=contract_doc.get('inputs', {}),
                    workload=contract_doc['workload'], protocol=measurement['protocol']))
                if (isinstance(target, dict) and target.get('profile') and pinned_model and
                    contract_doc.get('workload') and measurement.get('protocol')) else None,
                arms=contract_doc.get('arms'), metrics=measurement.get('metrics'),
                tests=[fields(test, 'id arms compare measure requests check') for test in lab_task.get('tests', [])])
        return out

    def report(self, out, row, lab_task, release_doc, node_id=None, *, compiled=False):
        rid, pid = out['request_id'], out['package_id']
        vals = json.loads(row['values'])
        sources = json.loads(row['source_artifacts'])
        report_id = rid + ':report.json'
        require(vals['request_id'] == rid and vals['package_id'] == pid and report_id in sources
                and (compiled or vals.get('release_digest') == out['release_digest']),
                'Report observation linkage mismatch')
        ref, message = self.artifact(report_id, document=True)
        require(message['schema'] == 'factory.lab-message/1' and message['type'] == 'report'
                and message['sender'] == 'lab' and message['request_id'] == rid, 'Wrong report envelope')
        if compiled:
            require(vals['report_sha256'] == ref['sha256'] and type(vals['valid']) is bool
                    and vals['outcome'] == message['body'].get('outcome')
                    and (not vals['problems'] if vals['valid'] else bool(vals['problems'])),
                    'Compiled report differs from the Manager validation')
        report = out['report'] = dict(observation_id=row['obs_id'], artifact=ref)
        if vals['valid'] is not True:
            out['report_status'] = 'invalid'
            report['problems'] = vals['problems']
            return
        body = message['body']
        require(body['schema'] == 'factory.lab-report/1' and body['request_id'] == rid and body['package_id'] == pid
                and body['lab_task_id'] == out['lab_task_id'] and body['contract']['id'] == out['contract_id']
                and body['contract']['sha256'] == out['contract_sha256'], 'Wrong report body')
        if not compiled:
            for field in ('outcome', 'results', 'checks', 'not_run'):
                require(body[field] == vals[field], f'Report observation differs from artifact: {field}')
        if out['release_digest']:
            receipt = body.get('admission') or {}
            expected = dict(request_id=rid, package_id=pid, release_digest=out['release_digest'],
                            decision='admitted', contract_sha256=out['contract_sha256'])
            require(all(receipt.get(k) == v for k, v in expected.items()), 'Wrong release admission receipt')
            if compiled:
                require(isinstance(receipt.get('admission_id'), str) and receipt['admission_id'],
                        'Missing compiled execution admission ID')
                engine = release_doc['engine']
                image = receipt.get('image') or {}
                for key, prefix in (('manifest_digest', 'manifest'), ('config_digest', 'config')):
                    pinned = (engine.get(prefix) or {}).get('digest')
                    require(not pinned or image.get(key) == pinned, 'Admission image differs from the sealed release')
                pinned = (engine.get('executable') or {}).get('sha256')
                require(not pinned or receipt.get('executable_sha256') == pinned,
                        'Admission executable differs from the sealed release')
            else:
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
            report['results'] = []
            for i, cell in enumerate(body['results']):
                result = dict(cell, report_pointer=f'/body/results/{i}')
                result.pop('capsule_execution', None)  # Only the Manager evaluation can supply this link.
                report['results'].append(result)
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
        if compiled:
            listed = {item['name']: item['size'] for item in body['files']}
            require(attached == declared and len(attached) == len(body['files']) == len(message['files'])
                    and all(listed.get(item['name']) == item['size'] for item in message['files']),
                    'Compiled report attachment lists differ')
            ingested_files = [dict(item, artifact_id=f"{rid}:file:{item['sha256'][:16]}:{item['name']}")
                              for item in message['files']]
        else:
            ingested_files = vals['files']
            ingested = {item['name']: item['sha256'] for item in ingested_files}
            require(attached == ingested and all(attached.get(k) == v for k, v in declared.items()),
                    'Report attachment lists differ')
        for item in ingested_files:
            name, sha = item['name'], item['sha256']
            aid = f'{rid}:file:{sha[:16]}:{name}'
            require(item['artifact_id'] == aid and aid in sources, 'Attachment identity mismatch')
            ref, result = self.artifact(aid, document=name in attempts)
            require(ref['sha256'] == sha and (not compiled or ref['size'] == item['size']),
                    'Attachment identity differs from report')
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
                if self.include_results and native and arm is not None and node_id and out['admitted_release_digest']:
                    self.queue_capsule_cell(out, node_id, test, arm, native[0])

    def queue_capsule_cell(self, out, node_id, test, arm, attempt):
        """Bind one scored per-arm queue execution to the immutable Manager evaluation."""
        row = self.db.execute(
            """SELECT a.request, a.result_refs, e.eval_id, e.inputs FROM attempts a JOIN evaluations e
               ON e.task_id=a.task_id AND e.eval_id=a.attempt_id || ':evaluation'
               WHERE a.task_id=? AND a.attempt_id=? AND a.state='succeeded' AND e.execution_outcome='ok'
               AND e.evidence_completeness='complete' AND e.correctness='pass'""", (self.task, attempt)).fetchone()
        if not row:
            return
        request, refs, eval_id, inputs = json.loads(row[0]), json.loads(row[1]), row[2], json.loads(row[3])
        pin = request.get('capsule_execution')
        if not pin or request.get('node_id') != node_id or eval_id not in refs or request.get('profile'):
            return
        image, command = pin['image'], pin['command']
        measured = inputs['run']
        observation = attempt + ':observation'
        if (inputs.get('observation_id') != observation or observation not in refs
                or measured.get('run_ref') != attempt or measured.get('image_id') != image
                or image != request['admission']['image']['id']
                or command != ['/app/' + request['contract']['workload']['tool'], *request['argv']]
                or pin['contract_sha256'] != out['contract_sha256']
                or request['contract']['contract_id'] != out['contract_id']
                or out['arms'][arm]['identity'].get('capsule_execution') != dict(release=pin['release'], operation=pin['operation'])):
            return
        raw_id = attempt + ':result.json'
        if raw_id not in inputs.get('source_artifacts', []) or raw_id not in refs:
            return
        raw_ref, raw = self.artifact(raw_id, document=True)
        if (raw.get('image') != image or raw.get('argv') != [request['contract']['workload']['tool'], *request['argv']]
                or raw.get('status') != 'ok' or raw.get('exit_code') != 0):
            return
        value = measured['details'].get('eval_ms_per_token')
        for cell in out['report']['results']:
            if (cell['test_id'] == test and cell['arm'] == arm and cell.get('request') is None
                    and cell['metric'] == 'decode_ms_per_token' and cell['unit'] == 'ms/token'
                    and cell.get('statistic') == 'single' and type(value) in (int, float) and value > 0
                    and cell.get('value') == value and cell.get('samples', [value]) == [value]):
                cell['capsule_execution'] = dict(cc=pin['cc'], release=pin['release'], operation=pin['operation'],
                                                 node_id=node_id, execution_sha256=document_digest([image, command]),
                                                 evaluation_id=eval_id, attempt_id=attempt, worker_result=raw_ref)

    def kernel_profiles(self, compiled_reports):
        """Return bounded, digest-verified diagnostics outside measurement cells and parity gates."""
        profiles = []
        rows = self.db.execute(
            """SELECT obs_id, "values", source_artifacts FROM observations
               WHERE task_id=? AND kind='kernel_profile' ORDER BY obs_id""", (self.task,))
        for row in rows:
            values = json.loads(row['values'])
            sources = json.loads(row['source_artifacts'])
            rid = values.get('diagnostic_request_id')
            aid = (rid or 'gui') + ':kernel-profile.json'
            require(aid in sources and row['obs_id'] == (rid + ':kernel-profile' if rid else 'gui-kernel-profile'),
                    'Missing linked kernel profile')
            ref, _ = self.artifact(aid)
            require(ref['size'] <= 512 * 1024, 'Oversize kernel profile')
            ref, doc = self.artifact(aid, document=True)
            context = values['context']
            require(doc['schema'] == 'factory.kernel-profile/1' and doc['context'] == context
                    and doc['status'] == values['status'] and doc['tier3b']['status'] == values['counters']
                    and is_digest(context['parent_sha256']), 'Kernel profile binding mismatch')
            if rid:
                parent = values['request_id']
                parent_id, child_id = parent + ':report.json', rid + ':report.json'
                require(parent_id in sources and child_id in sources, 'Missing diagnostic lineage')
                parent_ref, original = self.artifact(parent_id, document=True)
                _, child = self.artifact(child_id, document=True)
                require(parent_ref['sha256'] == context['parent_sha256'] and original['request_id'] == parent
                        and child['request_id'] == rid and child['sender'] == 'lab' and child['type'] == 'report'
                        and any(f['name'] == 'kernel-profile.json' and f['sha256'] == ref['sha256']
                                for f in child['files']), 'Unbound diagnostic artifact')
                delivery = compiled_reports.get(parent)
                if delivery is not None:
                    require(delivery['candidate_id'] == context['candidate_id']
                            and delivery['report_status'] == 'valid' and delivery['report_verdict'] == 'pass'
                            and delivery['report']['artifact']['sha256'] == parent_ref['sha256'],
                            'Invalid v2 diagnostic parent')
            if self.include_results:
                counters = doc['tier3b']
                measured = counters['status'] == 'completed'
                ratio = counters.get('arithmetic_intensity_ratio') if measured else None
                require(ratio == values.get('measured_ai_ratio'), 'Different diagnostic intensity')
                profiles.append(dict(artifact=ref, context=context, status=doc['status'],
                                     top_kernels=doc['tier3a']['top_kernels'][:5],
                                     launch_overhead_ms=doc['tier3a'].get('launch_overhead_ms'),
                                     counters=counters['status'], measured_ai_ratio=ratio,
                                     achieved_bw_gb_s=counters.get('achieved_bw_gb_s'),
                                     dram_bytes_read_per_tok=counters.get('dram_bytes_read_per_tok'),
                                     dram_bytes_write_per_tok=counters.get('dram_bytes_write_per_tok')))
        return profiles

    def read(self):
        state = self.home / 'sessions' / (self.task + '.state.json')
        require(state.resolve() == state, 'Unexpected controller state path')
        if state.is_file():
            outcome = json.loads(state.read_bytes()).get('outcome')
            terminal = {'accept', 'delivered', 'reject', 'report_inconclusive', 'partial', 'stop_missing_prerequisite'}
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
        compiled_reports = {}
        for row in reports.values():
            link = self.compiled_request(row, releases)
            compiled_reports[link['request_id']] = link
            links.append(link)
        profiles = self.kernel_profiles(compiled_reports)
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
                    requests=links, native_trials=native, **({'kernel_profiles': profiles} if profiles else {}),
                    **self.capsule_evidence())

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
        if row:
            sha = json.loads(row['values']).get('release_digest')
            request = self.request(row, report_row, {sha: self.release(sha)} if sha else {})
        else:
            request = self.compiled_request(report_row)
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


def trace_run(home, run_id, origin_home=None, verify_files=False, planner_only=False):
    require(re.fullmatch('[0-9a-f]{24}', run_id), 'Expected a 24-character Factory run ID')
    home = Path(home).expanduser().resolve(strict=True)
    with snapshot_db(home, 'rsi-trace-') as db:
        matches = [task for (task,) in db.execute('SELECT task_id FROM tasks')
                   if re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,199}', task)
                   and factory_run_id(origin_home or str(home), task) == run_id]
        require(len(matches) == 1, 'Factory run ID did not resolve uniquely in this home')
        reader = Trace(db, home, matches[0], verify_files)
        history = reader.planner_history(run_id)
        if planner_only:
            return history
        return dict(run_id=run_id, planner_history=history, **reader.read())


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
    parser.add_argument('--planner-only', action='store_true', help='Read scheduler corrections independently of Lab reports')
    parser.add_argument('--observer-retries', default='[]')
    args = parser.parse_args()
    try:
        if args.observer_cursor is None:
            result = trace_run(args.home, args.run_id, args.origin_home, args.verify_files, args.planner_only)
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
