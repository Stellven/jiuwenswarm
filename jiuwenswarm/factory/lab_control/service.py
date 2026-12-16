"""Local Scheduler/RSI facade over the unchanged M2 LabManager delivery spine.

One host coordinator owns the in-process registry. History and immutable source
intake are durable; deployment-level queue recovery belongs to the host adapter.
No constructor starts workers, opens ports, or contacts a remote target.
"""
from __future__ import annotations

from copy import deepcopy
from functools import wraps
import json
import sqlite3
import subprocess
from threading import RLock

from ..lab_mailbox import MailboxError, TERMINAL
from ..lab_manager import delivery_report_message
from ..lab_screening import decode_screen_enabled
from ..store import FactoryError, PersistenceFailed, ScopeDenied
from .history import canonical, compatibility_problems, digest, record_ingest
from .interfaces import CandidateLifecycleSignal, CodeReadySignal, ControlError, LabFeedback, LoopTestRequest, identifier
from .lifecycle import LifecycleController, emit_directive
from .source import freeze_source
from .verification import ReportVerifier, reported_candidate_image


def _boundary(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._lock:
            try:
                # A Python caller has the same isolation as a JSON transport:
                # editing a response cannot rewrite pinned source or run state.
                return deepcopy(method(self, *args, **kwargs))
            except ControlError as exc:
                return exc.to_dict()
            except FactoryError as exc:
                return dict(ack=False, error_code=exc.code, detail=str(exc))
            except (ValueError, KeyError, OSError, subprocess.SubprocessError, MailboxError) as exc:
                return dict(ack=False, error_code='CONTROL_REJECTED', detail=str(exc))
    return call


def _ack(**values):
    return dict(ack=True, error_code=None, detail='', **values)


def _ingested_manifest(feedback):
    return next((ref['sha256'] for ref in feedback['artifact_refs']
                 if ref['name'] == 'spark-manifest.json' and ref['ingest_ack'] is True), None)


def _teardown_disposition(run, data):
    """Read the lab's answer to this run's exact factory-authored question."""
    rejected = ControlError('CLEANUP_NOT_ACKNOWLEDGED',
                            'Agent reply must acknowledge this exact container teardown directive')
    spark = run['lab_task']['extensions'].get('spark.agent-v1')
    feedback = run.get('feedback') or {}
    # Earlier Spark workers answered a verified failed cleanup with an untyped NACK.
    # Only an independently validated infra-failure report makes that a quarantine decision.
    if (spark is not None and isinstance(data, dict) and set(data) == {'ack'} and data['ack'] is False
            and feedback.get('report_validity') == 'valid'
            and feedback.get('failure_class') == 'infra_failed'
            and feedback.get('machine_readiness') == 'quarantined'):
        return 'quarantined'
    if (not isinstance(data, dict) or data.get('idem_key') != run['cleanup_directive']['idem_key']
            or data.get('action') != 'teardown_container' or not isinstance(data.get('result'), dict)):
        raise rejected
    result = data['result']
    if spark is not None and ('cleanup_status' in result or run.get('terminal_without_report')):
        if (not spark.get('attempt_id') or result.get('attempt_id') != spark['attempt_id']
                or result.get('request_id') != run['request_id'] or result.get('package_id') != run['package_id']):
            raise rejected
        if result.get('cleanup_status') == 'uncertain' and data.get('ack') is False and result.get('ack') is False:
            return 'quarantined'
        if (not run.get('terminal_without_report') or result.get('cleanup_status') != 'not_started'
                or result.get('removed_container_ids') != []):
            raise rejected
    elif spark is not None:
        manifest = _ingested_manifest(feedback) if feedback else run.get('terminal_manifest_sha256')
        if (not manifest or result.get('manifest_sha256') != manifest or not spark.get('attempt_id')
                or result.get('attempt_id') != spark['attempt_id']):
            raise rejected
    elif data.get('ack') is False and result.get('ack') is False and result.get('cleanup_status') in {'uncertain', 'failed'}:
        return 'quarantined'
    if data.get('ack') is not True or result.get('ack') is not True:
        raise rejected
    return 'clean'


def _cleanup_state(run):
    if run.get('cleaned'):
        return 'completed'
    return 'quarantined' if 'cleanup_quarantine' in run else 'cleaning'


def _invalid_feedback(run, reason, *, failure_class, verdict, references):
    expected = run['lab_task']['extensions']['factory.lab-control']['expected_telemetry']
    return LabFeedback(
        version_id=run['version_id'], team_id=run['request']['team_id'], target_id=run['target_id'],
        proposal_id=run['request']['proposal_id'], purpose=run['request']['purpose'],
        report_validity='invalid', machine_readiness='quarantined' if failure_class == 'infra_failed' else 'degraded',
        acceptance_verdict=verdict, failure_class=failure_class, comparison_mode='none', baseline_deltas={},
        telemetry={name: dict(status='unavailable', value=None, reason=reason) for name in expected},
        artifact_refs=references).to_dict()


def _verify_baseline_subjects(contract, lab_task, baseline, manager, task_id):
    """A compatible history row must identify the actual A-side executable/source."""
    expected = baseline['engine']
    baseline_arms = {arm['id'] for arm in contract['arms'] if arm['role'] == 'baseline'}
    selected = baseline_arms & set(lab_task['arms'])
    for arm_id in selected:
        subject = lab_task['subjects'][lab_task['arms'][arm_id]['subject']]
        identity = subject['identity']
        if subject['kind'] == 'source':
            matches = bool(expected.get('source_head_tree')) and identity.get('head_tree') == expected['source_head_tree']
            if expected.get('source_base_commit'):
                matches = matches and identity.get('base_commit') == expected['source_base_commit']
            if expected.get('source_bundle_sha256'):
                artifact = manager.store.read_artifact(task_id, identity['artifact_id'])
                matches = matches and artifact['sha256'] == expected['source_bundle_sha256']
        elif subject['kind'] == 'container_image':
            matches = bool(expected.get('image_manifest_digest')) and identity.get('id') == expected['image_manifest_digest']
        elif subject['kind'] == 'native_build':
            matches = bool(expected.get('executable_sha256')) and identity.get('executable_sha256') == expected['executable_sha256']
        else:
            matches = False
        if not matches:
            raise ControlError('BASELINE_SUBJECT_MISMATCH',
                               f'Baseline arm {arm_id} does not execute the registered baseline engine')


class LabControl:
    """Explicit local interfaces; trusted host configuration is separate from RSI JSON.

    managers maps physical target_id to an existing LabManager. All managers must
    share a Factory Store and use the mailbox route. Host-supplied lineage,
    baseline subjects and release options are never taken from RSI commands.
    """

    def __init__(self, managers, registry, planner, history, *, shared_roots):
        self.managers = dict(managers)
        self.registry, self.planner, self.history = registry, planner, history
        self.shared_roots = tuple(shared_roots)
        if not self.managers or set(self.managers) != set(registry.snapshot()):
            raise ValueError('Every registered physical target needs its own LabManager route')
        self.manager = next(iter(self.managers.values()))
        if any(manager.store is not self.manager.store or manager.route != 'mailbox'
               for manager in self.managers.values()):
            raise ValueError('Control managers must share one Store and use the mailbox route')
        if not self.shared_roots:
            raise ValueError('At least one shared source root is required')
        self.lifecycle = LifecycleController(evidence_synced=self._evidence_synced,
                                             image_pinned=history.is_pinned_image, image_lookup=history.get_image)
        self.verifier = ReportVerifier(history)
        self._codes, self._pending, self._runs, self._versions = {}, {}, {}, {}
        self._dispatch_errors = {}
        self._lock = RLock()

    def _evidence_synced(self, version_id):
        """An older run's ACKs cannot authorize failed-image GC for a newer run."""
        run = self._runs.get(self._versions.get(version_id))
        references = (run or {}).get('feedback', {}).get('artifact_refs', [])
        return (bool(references) and self.history.all_artifacts_synced(version_id)
                and all(self.history.can_evict_evidence(version_id, row['sha256']) for row in references))

    def _emit_gc(self, directive):
        """Ask the request that actually admitted this image to remove it.

        A newer invalid source build must not authorize deletion of an older
        image that only a previous verified request can identify.
        """
        owners = [candidate for candidate in self._runs.values()
                  if candidate['version_id'] == directive['version_id']
                  and candidate['target_id'] == directive['target_id']
                  and candidate.get('image_digest') == directive['image_digest']
                  and candidate.get('request_id')]
        if not owners:
            raise ControlError('IMAGE_OWNER_UNKNOWN', 'No request binds the image selected for GC')
        owner = owners[-1]
        return emit_directive(self.managers[owner['target_id']], owner['task_id'], owner['request_id'], directive)

    @_boundary
    def code_ready(self, signal, *, release_options=None):
        signal = CodeReadySignal.from_dict(signal.to_dict() if isinstance(signal, CodeReadySignal) else signal)
        options = deepcopy(release_options or {})
        allowed = {'pack_manifest', 'pack_files', 'pack_root', 'engine', 'launch', 'workload', 'regenerate'}
        if set(options) - allowed:
            raise ValueError('Unknown host release options')
        payload = dict(signal=signal.to_dict(), release_options=options)
        namespace = 'code-ready:' + signal.team_id
        previous = self.history.idempotency_get(namespace, signal.idem_key, payload)
        if previous is not None:
            self._codes[previous['code_id']] = previous['record']
            return _ack(code_id=previous['code_id'], state='accepted', source=previous['record']['bundle'])
        contract, contract_sha = self.manager._contract(self.manager.store.get_task(signal.task_id), signal.contract_ref['id'])
        if contract.get('schema') != 'factory.contract/2' or contract_sha != signal.contract_ref['sha256']:
            raise ControlError('CONTRACT_PIN_MISMATCH', 'Code-ready must pin the exact format-2 task contract')
        bundle = freeze_source(self.manager, signal, self.shared_roots)
        release = self.manager.release(signal.task_id, source_artifact=bundle['artifact_id'],
                                       contract_id=signal.contract_ref['id'], **options)
        code_id = 'code-' + digest(payload)
        record = dict(signal=signal.to_dict(), bundle=bundle, release=release)
        self.history.idempotency_put(namespace, signal.idem_key, payload, dict(code_id=code_id, record=record))
        self._codes[code_id] = record
        return _ack(code_id=code_id, state='accepted', source=bundle)

    @_boundary
    def submit(self, code_id, request, *, lineage, arm_subjects, subjects=None, available_hooks=(), spark_plan=None):
        request = LoopTestRequest.from_dict(request.to_dict() if isinstance(request, LoopTestRequest) else request)
        code = self._codes[code_id]
        signal = code['signal']
        if request.team_id != signal['team_id']:
            raise ControlError('TEAM_MISMATCH', 'RSI request belongs to another code-ready team')
        supplied = deepcopy(subjects or {})
        if 'candidate' in supplied:
            raise ValueError('candidate subject is owned by the pinned code-ready signal')
        supplied['candidate'] = deepcopy(code['bundle']['subject'])
        contract, _ = self.manager._contract(self.manager.store.get_task(signal['task_id']), signal['contract_ref']['id'])
        if decode_screen_enabled(contract):
            if spark_plan is not None or request.baseline_ref is not None:
                raise ControlError('INVALID_PLAN', 'The decode screen uses the sealed release and its stock arm')
            engine = code['release']['document'].get('engine') or {}
            image = (engine.get('config') or {}).get('digest')
            if not image:
                raise ControlError('INVALID_PLAN', 'The decode screen requires a sealed OCI engine')
            supplied['candidate'] = dict(kind='container_image', identity=dict(id=image))
            if engine.get('build_attempt_id'):
                supplied['candidate']['build_attempt_id'] = engine['build_attempt_id']
        for arm in contract['arms']:
            if arm['id'] in arm_subjects and arm['role'] in {'candidate', 'combined'} and arm_subjects[arm['id']] != 'candidate':
                raise ValueError('Every candidate arm must use the pinned code-ready subject')
        lab_task = self.planner.build(self.manager, signal['task_id'], request, arm_subjects, supplied,
                                      contract_ref=signal['contract_ref'], available_hooks=available_hooks)
        if spark_plan is not None:
            # Host-side execution binding. It participates in both the request idempotency
            # check and package seal; the target still requires its own exact native grant.
            if not isinstance(spark_plan, dict) or 'spark.agent-v1' in lab_task['extensions']:
                raise ValueError('Expected one host-provided Spark execution plan')
            identifier(spark_plan.get('attempt_id'), 'spark_plan/attempt_id')
            lab_task['extensions']['spark.agent-v1'] = deepcopy(spark_plan)
        bound = dict(code_id=code_id, request=request.to_dict(), lineage=deepcopy(lineage), lab_task=lab_task)
        namespace = 'loop-request:' + request.team_id
        old = self.history.idempotency_get(namespace, request.idem_key, bound)
        if old is not None:
            if old['run_id'] in self._dispatch_errors:
                raise self._dispatch_errors[old['run_id']]
            if old['run_id'] not in self._pending and old['run_id'] not in self._runs:
                # Never silently resend a run after losing volatile host lease state.
                raise ControlError('HOST_RECOVERY_REQUIRED', 'Restore host queue/leases before replaying an accepted request')
            return old
        run_id = self.registry.enqueue(request)
        self._pending[run_id] = bound
        response = _ack(run_id=run_id, state='queued')
        self.history.idempotency_put(namespace, request.idem_key, bound, response)
        return response

    def _lineage(self, bound, code, target_id):
        line = deepcopy(bound['lineage'])
        release = code['release']
        document = release['document']
        source = document['source']
        line.update(team_id=code['signal']['team_id'], target_id=target_id,
                    plan_version=bound['lab_task']['extensions']['factory.lab-control']['plan_version'],
                    release_digest=release['release_digest'], contract_sha256=code['signal']['contract_ref']['sha256'])
        engine = document.get('engine') or {}
        line['engine'] = dict(source_base_commit=source['base_commit'], source_head_tree=source['head_tree'],
                              patch_sha256=source['patch']['sha256'],
                              source_bundle_sha256=source['bundle']['sha256'],
                              recipe_sha256=source['recipe']['sha256'],
                              image_manifest_digest=(engine.get('manifest') or {}).get('digest'),
                              executable_sha256=(engine.get('executable') or {}).get('sha256'))
        line.setdefault('runtime', {})['target_id'] = target_id
        if document.get('launch'):
            line['runtime']['launch_digest'] = document['launch']['digest']
        if document.get('pack'):
            if line['model']['pack_members_sha256'] != digest(document['pack']['members']):
                raise ValueError('Lineage model pack differs from the sealed release')
        return line

    @_boundary
    def dispatch_next(self):
        lease = self.registry.dispatch_next()
        if lease is None:
            return _ack(state='waiting')
        bound = self._pending[lease.run_id]
        code = self._codes[bound['code_id']]
        manager = self.managers[lease.target_id]
        sent = False
        prepared_version = None
        try:
            spark_plan = bound['lab_task']['extensions'].get('spark.agent-v1')
            if spark_plan is not None and spark_plan.get('target') != lease.target_id:
                raise ControlError('TARGET_MISMATCH', 'The Spark execution grant is for another physical target')
            line = self._lineage(bound, code, lease.target_id)
            baseline_ref = bound['request']['baseline_ref']
            baseline = None
            if baseline_ref:
                baseline = self.history.get_baseline(baseline_ref)
                problems = compatibility_problems(line, baseline,
                    paired=bound['request']['purpose'] == 'acceptance_validation')
                if problems:
                    raise ControlError('INCOMPATIBLE_BASELINE', '; '.join(problems))
                contract, _ = manager._contract(manager.store.get_task(code['signal']['task_id']),
                                                 code['signal']['contract_ref']['id'])
                _verify_baseline_subjects(contract, bound['lab_task'], baseline, manager, code['signal']['task_id'])
                self.lifecycle.register_candidate(baseline['version_id'], baseline['target_id'],
                    baseline['engine'].get('image_manifest_digest'), active_frontier=False, pinned_baseline=True)
            version = self.history.put_version(line)
            lab_task = deepcopy(bound['lab_task'])
            lab_task['extensions']['factory.lab-control']['context'] = dict(
                version_id=version, target_id=lease.target_id, proposal_id=bound['request']['proposal_id'], run_id=lease.run_id)
            if baseline is not None:
                lab_task['extensions']['factory.lab-control']['context'].update(
                    baseline_version_id=baseline['version_id'], baseline_release_digest=baseline['release_digest'])
            task_id = code['signal']['task_id']
            composed = manager.compose(task_id, lab_task, contract_id=code['signal']['contract_ref']['id'],
                                       node_id=code['signal']['node_id'], release=code['release']['release_digest'])
            image_manifest_digest = (line.get('engine') or {}).get('image_manifest_digest')
            run = dict(bound, task_id=task_id, version_id=version, target_id=lease.target_id,
                       package_id=composed['package_id'], lab_task=lab_task, failure_class='none',
                       image_digest=image_manifest_digest)
            self.lifecycle.register_candidate(version, lease.target_id, image_manifest_digest)
            self.lifecycle.start_run(version, lease.run_id)
            prepared_version = version
            self.registry.transition(lease.target_id, lease.run_id, 'admitting_building')
            self._runs[lease.run_id] = run
            self._versions[version] = lease.run_id
            # Mark ambiguous delivery before send: an HTTP timeout cannot release the lease.
            sent = True
            self._pending.pop(lease.run_id, None)
            result = manager.send(task_id, composed['package_id'], bound['request']['idem_key'])
            run['request_id'] = result['request_id']
            return _ack(run_id=lease.run_id, version_id=version, target_id=lease.target_id,
                        request_id=result['request_id'], package_id=composed['package_id'], state='dispatched')
        except Exception as exc:
            if not sent:
                self._dispatch_errors[lease.run_id] = exc
                state = self.registry.snapshot(lease.target_id)['state']
                if state == 'reserved':
                    self.registry.release_unstarted(lease.target_id, lease.run_id)
                    if prepared_version is not None:
                        self.lifecycle.abandon_unstarted(prepared_version, lease.run_id)
                    self._runs.pop(lease.run_id, None)
                    self._pending.pop(lease.run_id, None)
            raise

    @_boundary
    def retry_send(self, run_id):
        run = self._runs[run_id]
        if 'feedback' in run:
            raise ValueError('Completed runs cannot be resent')
        result = self.managers[run['target_id']].send(run['task_id'], run['package_id'], run['request']['idem_key'])
        run['request_id'] = result['request_id']
        return _ack(run_id=run_id, request_id=result['request_id'], state=result['state'])

    @_boundary
    def status(self, run_id):
        if run_id in self._dispatch_errors:
            raise self._dispatch_errors[run_id]
        run = self._runs[run_id]
        result = self.managers[run['target_id']].status(run['task_id'], run['request_id'])
        target = self.registry.snapshot(run['target_id'])
        if (target['run_id'] == run_id and result['state'] in {'running', 'reported'}
                and target['state'] == 'admitting_building'):
            self.registry.transition(run['target_id'], run_id, 'running')
        return _ack(**result, target=self.registry.snapshot(run['target_id']))

    @_boundary
    def collect(self, run_id):
        run = self._runs[run_id]
        if 'feedback' in run and 'cleanup_question' in run:
            return _ack(feedback=run['feedback'], cleanup_question=run['cleanup_question'],
                        state=_cleanup_state(run), problems=run.get('verification_problems', []))
        manager = self.managers[run['target_id']]
        thread = manager.mailbox.thread(run['request_id'])
        if thread.get('request_id') != run['request_id']:
            raise ScopeDenied('Mailbox returned a thread for another delivery')
        if thread['state'] != 'reported':
            raise ControlError('REPORT_NOT_READY', 'No final report; retain lease until a report or explicit failure cleanup')
        # Enter collection only for this run's published candidate. Once it
        # starts, an interrupted evidence transfer keeps the lease collecting.
        package = manager._package_for(run['task_id'], run['request_id'], delivered=True)
        delivery_report_message(run['request_id'], package, thread)
        target = self.registry.snapshot(run['target_id'])
        owns_lease = target['run_id'] == run_id
        if owns_lease:
            state = target['state']
            if state == 'admitting_building':
                self.registry.transition(run['target_id'], run_id, 'running')
                state = 'running'
            if state == 'running':
                self.registry.transition(run['target_id'], run_id, 'collecting')
        feedback = run.get('feedback')
        if feedback is None:
            try:
                feedback = self.verifier.verify(manager, run['task_id'], run['request_id'],
                                                version_id=run['version_id'], request=run['request'],
                                                plan=run['lab_task']['extensions']['factory.lab-control'],
                                                expected_image_digest=self.lifecycle.current_image(run['version_id']))
            except (OSError, MailboxError, PersistenceFailed, ScopeDenied):
                raise  # Keep the lease for the original report or a retried transfer.
            except sqlite3.OperationalError as exc:
                raise ControlError('COLLECTION_UNAVAILABLE', str(exc)) from exc
            except Exception as exc:
                # A final report that the verifier cannot interpret cannot score or authorize evidence GC.
                reason = f'Report verification failed ({type(exc).__name__}): {exc}'
                feedback = _invalid_feedback(run, reason, failure_class='none', verdict='inconclusive', references=[])
                diagnostic = dict(run_id=run_id, request_id=run['request_id'], package_id=run['package_id'], reason=reason)
                manager._record(run['task_id'], run['request_id'] + ':report-verification-error.json',
                                canonical(diagnostic).encode())
                self.history.put_feedback(run['version_id'], run['request']['proposal_id'], feedback,
                                          request_id=run['request_id'])
                self.verifier.last_problems = [reason]
            run['verification_problems'] = list(self.verifier.last_problems)
        run['feedback'], run['failure_class'] = feedback, feedback['failure_class']
        if feedback['report_validity'] == 'valid':
            report = json.loads(manager.store.artifact_bytes(run['task_id'], run['request_id'] + ':report.json'))['body']
            image_digest = reported_candidate_image(report)
            if image_digest:
                self.lifecycle.register_candidate(run['version_id'], run['target_id'], image_digest)
                run['image_digest'] = image_digest
        directive = self.lifecycle.finish_run(run['version_id'], run_id,
                         failure_class=feedback['failure_class'], report_validity=feedback['report_validity'])
        run.setdefault('cleanup_directive', directive)
        if run.get('cleaned'):
            for gc_directive in self.lifecycle.collect_failed(run['version_id']):
                self._emit_gc(gc_directive)
            return _ack(feedback=feedback, cleanup_question=run.get('cleanup_question'), state=_cleanup_state(run),
                        problems=run['verification_problems'])
        if owns_lease and self.registry.snapshot(run['target_id'])['state'] != 'cleaning':
            self.registry.transition(run['target_id'], run_id, 'cleaning')
        if 'cleanup_question' not in run:
            run['cleanup_question'] = emit_directive(manager, run['task_id'], run['request_id'], directive)['question']
        if ('spark.agent-v1' in run['lab_task']['extensions'] and feedback['report_validity'] == 'invalid'
                and not _ingested_manifest(feedback) and 'cleanup_quarantine' not in run):
            # No Agent reply can prove teardown against a manifest the Manager could not verify.
            self._quarantine_cleanup(run, run_id, _ack())
        return _ack(feedback=feedback, cleanup_question=run['cleanup_question'], state=_cleanup_state(run),
                    problems=run['verification_problems'])

    @_boundary
    def finish_failure(self, run_id, failure_class):
        """Persist no-report failure feedback, retaining the lease until teardown ACK.

        Without a valid report/readiness probe, non-infrastructure failures are
        degraded in feedback; cleanup can subsequently release the target ready.
        A known infrastructure failure quarantines only its physical target.
        """
        run = self._runs[run_id]
        manager = self.managers[run['target_id']]
        thread = manager.mailbox.thread(run['request_id'])
        if thread['state'] not in {'failed', 'rejected', 'cancelled'}:
            raise ValueError('Only a terminal failed/cancelled request can use failure cleanup')
        cancelled = thread['state'] == 'cancelled' and failure_class == 'none'
        if not cancelled and failure_class not in {'build_failed', 'smoke_failed', 'test_failed', 'contaminated', 'infra_failed'}:
            raise ValueError('An explicit failure attribution is required')
        if 'feedback' in run:
            if run['feedback']['failure_class'] != failure_class:
                raise ControlError('FAILURE_ATTRIBUTION_CONFLICT', 'A recorded terminal failure cannot be reclassified on retry')
            if 'cleanup_question' in run:
                return _ack(state=_cleanup_state(run),
                            cleanup_question=run['cleanup_question'], feedback=run['feedback'])
        else:
            ignored = {row['id'] for row in thread['ignored']}
            terminal = next(message for message in thread['messages']
                            if message['sender'] == 'lab' and message['type'] == thread['state']
                            and message['id'] not in ignored)
            references = []
            if terminal['files']:
                files = manager._ingest_files(run['task_id'], run['request_id'], terminal['files'])
                ingested = record_ingest(self.history, manager, run['task_id'], run['version_id'], files)
                current_digests = {row['sha256'] for row in files}
                references = [row for row in ingested if row['sha256'] in current_digests]
            reason = str(terminal['body'].get('reason') or terminal['body'].get('note') or thread['state'])
            feedback = _invalid_feedback(run, 'No final report: ' + reason, failure_class=failure_class,
                verdict='inconclusive' if cancelled or failure_class == 'contaminated' else 'fail', references=references)
            self.history.put_feedback(run['version_id'], run['request']['proposal_id'], feedback,
                                      request_id=run['request_id'])
            run['feedback'] = feedback
        target = self.registry.snapshot(run['target_id'])
        if target['run_id'] == run_id and target['state'] != 'cleaning' and not run.get('cleaned'):
            self.registry.transition(run['target_id'], run_id, 'cleaning')
        directive = self.lifecycle.finish_run(run['version_id'], run_id, failure_class=failure_class, report_validity='invalid')
        run.setdefault('cleanup_directive', directive)
        run['failure_class'] = failure_class
        run['terminal_without_report'] = True
        if 'cleanup_question' not in run:
            run['cleanup_question'] = emit_directive(manager, run['task_id'], run['request_id'], directive)['question']
        return _ack(state=_cleanup_state(run), cleanup_question=run['cleanup_question'], feedback=run['feedback'])

    def _begin_terminal_cleanup(self, run, run_id, *, failure_class=None):
        """Enter cleanup once the mailbox holds a durable terminal state, without requiring Factory collect()."""
        if run.get('cleaned'):
            return _ack(state='completed', cleanup_question=run.get('cleanup_question'), target=run['cleanup_target'])
        if 'cleanup_quarantine' in run:
            return run['cleanup_quarantine']
        if 'cleanup_question' in run:
            return _ack(state=_cleanup_state(run), cleanup_question=run['cleanup_question'])
        manager = self.managers[run['target_id']]
        thread = manager.mailbox.thread(run['request_id'])
        if thread['state'] not in TERMINAL:
            raise ControlError('RUN_NOT_TERMINAL',
                               'No durable terminal mailbox state; retain lease until terminal')
        if failure_class is None:
            failure_class = 'none' if thread['state'] in {'reported', 'cancelled'} else 'build_failed'
        if thread['state'] != 'reported':
            run['terminal_without_report'] = True
        else:
            ignored = {row['id'] for row in thread['ignored']}
            report_msg = next((m for m in thread['messages']
                               if m['sender'] == 'lab' and m['type'] == 'report' and m['id'] not in ignored), None)
            if report_msg:
                manifest_ref = next((ref for ref in report_msg.get('files', [])
                                     if ref.get('name') == 'spark-manifest.json'), None)
                if manifest_ref and manifest_ref.get('sha256'):
                    run['terminal_manifest_sha256'] = manifest_ref['sha256']
        target = self.registry.snapshot(run['target_id'])
        if target['run_id'] == run_id and target['state'] != 'cleaning':
            self.registry.transition(run['target_id'], run_id, 'cleaning')
        directive = self.lifecycle.finish_run(
            run['version_id'], run_id,
            failure_class=failure_class,
            report_validity='valid' if thread['state'] == 'reported' else 'invalid',
        )
        run['cleanup_directive'] = directive
        run['failure_class'] = failure_class
        run['cleanup_question'] = emit_directive(manager, run['task_id'], run['request_id'], directive)['question']
        return _ack(state='cleaning', cleanup_question=run['cleanup_question'])

    def _finish_cleanup(self, run, run_id):
        if run.get('cleaned'):
            return _ack(state='completed', target=run['cleanup_target'])
        if 'cleanup_quarantine' in run:
            return run['cleanup_quarantine']
        manager = self.managers[run['target_id']]
        reply = manager.reply(run['task_id'], run['request_id'], run['cleanup_question'])
        if reply['state'] != 'answered':
            return _ack(state='cleaning', cleanup_question=run['cleanup_question'])
        data = reply['answer'].get('data') or {}
        try:
            disposition = _teardown_disposition(run, data)
        except ControlError as exc:
            if 'spark.agent-v1' not in run['lab_task']['extensions']:
                raise
            # An answered mailbox question is immutable. Preserve the rejected answer
            # and its lease until a trusted host independently verifies this attempt.
            rejection = exc.to_dict()
            record = dict(run_id=run_id, request_id=run['request_id'], package_id=run['package_id'],
                          cleanup_question=run['cleanup_question'], answer_evidence=reply['evidence_id'],
                          error_code=exc.code, detail=exc.detail)
            manager._record(run['task_id'], run['request_id'] + ':teardown-rejection.json', canonical(record).encode())
            return self._quarantine_cleanup(run, run_id, rejection)
        if disposition == 'quarantined':
            return self._quarantine_cleanup(run, run_id, _ack())
        self._close_lifecycle(run, run_id, data)
        run['cleanup_target'] = self.registry.finish(run['target_id'], run_id, run['failure_class'])
        run['cleaned'] = True
        return _ack(state='completed', target=run['cleanup_target'])

    @_boundary
    def release_after_terminal(self, run_id, *, failure_class=None):
        """Begin or complete target cleanup once a run reaches a durable terminal mailbox state,
        even while Factory collect() / report ingestion is paused."""
        run = self._runs[run_id]
        started = self._begin_terminal_cleanup(run, run_id, failure_class=failure_class)
        if started.get('state') in {'completed', 'quarantined'}:
            return started
        return self._finish_cleanup(run, run_id)

    @_boundary
    def complete_cleanup(self, run_id):
        run = self._runs[run_id]
        if run.get('cleaned'):
            return _ack(state='completed', target=run['cleanup_target'])
        if 'cleanup_quarantine' in run:
            return run['cleanup_quarantine']
        if 'cleanup_question' not in run:
            started = self._begin_terminal_cleanup(run, run_id)
            if started.get('state') in {'completed', 'quarantined'}:
                return started
        return self._finish_cleanup(run, run_id)

    def _quarantine_cleanup(self, run, run_id, response):
        target = self.registry.quarantine_cleanup(run['target_id'], run_id)
        run['cleanup_quarantine'] = dict(response, state='quarantined', target=target)
        return run['cleanup_quarantine']

    def _close_lifecycle(self, run, run_id, evidence):
        if 'pending_gc' not in run:
            run['pending_gc'] = self.lifecycle.acknowledge_teardown(run['version_id'], run_id, acknowledgement=evidence)
            run['pending_gc'] += self.lifecycle.collect_failed(run['version_id'])
        for directive in run['pending_gc']:
            self._emit_gc(directive)

    @_boundary
    def reconcile_cleanup(self, run_id, *, readiness_verified, reason):
        """Trusted host confirms physical reconciliation of an uncertain Spark cleanup."""
        run = self._runs[run_id]
        if ('cleanup_quarantine' not in run or readiness_verified is not True
                or not isinstance(reason, str) or not reason.strip()):
            raise ControlError('RECONCILIATION_REQUIRED', 'Verify target readiness and document the held run cleanup')
        if run.get('cleaned'):
            if reason.strip() != run['cleanup_target']['unlock_reason']:
                raise ControlError('IDEMPOTENCY_CONFLICT', 'This run already has a different reconciliation record')
            return _ack(state='completed', target=run['cleanup_target'])
        target = self.registry.snapshot(run['target_id'])
        if target['state'] != 'quarantined' or target['run_id'] != run_id:
            raise ControlError('LEASE_MISMATCH', 'Only the quarantined run owner may be reconciled')
        # Keep the failed evidence immutable and separately record the trusted host's decision.
        record = dict(run_id=run_id, request_id=run['request_id'], package_id=run['package_id'],
                      attempt_id=(run['lab_task']['extensions'].get('spark.agent-v1') or {}).get('attempt_id'),
                      target_id=run['target_id'], readiness_verified=True, reason=reason.strip(),
                      cleanup_question=run['cleanup_question'])
        manager = self.managers[run['target_id']]
        manager._record(run['task_id'], run['request_id'] + ':cleanup-reconciliation.json',
                        canonical(record).encode())
        self._close_lifecycle(run, run_id, dict(ack=True, reconciliation=record))
        run['cleanup_target'] = self.registry.unlock(run['target_id'], run_id=run_id,
                                                     readiness_verified=True, reason=record['reason'])
        run['cleaned'] = True
        return _ack(state='completed', target=run['cleanup_target'])

    @_boundary
    def candidate_lifecycle(self, signal):
        signal = CandidateLifecycleSignal.from_dict(signal.to_dict() if isinstance(signal, CandidateLifecycleSignal) else signal)
        run = self._runs[self._versions[signal.version_id]]
        if self.history.is_pinned_baseline(signal.version_id):
            self.lifecycle.register_candidate(signal.version_id, run['target_id'],
                self.history.get_version(signal.version_id)['engine'].get('image_manifest_digest'), pinned_baseline=True)
            if signal.action == 'discard':
                raise ControlError('PINNED_BASELINE', 'Pinned baselines require explicit host retirement before discard')
        if signal.action == 'promote':
            verdict = self.history.get_feedback(signal.version_id)
            if not verdict or verdict['acceptance_verdict'] != 'pass' or verdict['purpose'] != 'acceptance_validation':
                raise ControlError('PROMOTION_REQUIRES_ACCEPTANCE', 'Only verified acceptance validation may promote')
        directives = self.lifecycle.lifecycle(signal.version_id, signal.action, reason=signal.reason, idem_key=signal.idem_key)
        if signal.action == 'promote':
            self.history.pin_baseline(signal.version_id, signal.version_id)
        questions = [self._emit_gc(directive) for directive in directives]
        return _ack(directives=directives, questions=questions)

    @_boundary
    def cancel(self, run_id, reason):
        run = self._runs[run_id]
        return _ack(**self.managers[run['target_id']].cancel(run['task_id'], run['request_id'], reason))

    @_boundary
    def ask(self, run_id, question, wants=None):
        run = self._runs[run_id]
        return _ack(**self.managers[run['target_id']].ask(run['task_id'], run['request_id'], question, wants))

    @_boundary
    def reply(self, run_id, question):
        run = self._runs[run_id]
        return _ack(**self.managers[run['target_id']].reply(run['task_id'], run['request_id'], question))
