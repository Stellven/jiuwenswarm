"""Run-scoped cleanup and digest-addressed candidate image retention.

Directives travel as typed JSON in the existing question/answer channel. An
ordinary lab agent leaves them unanswered; a host must explicitly install the
consumer and an executor. There is no implicit Docker invocation or shell input.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import json
from pathlib import Path
import re
from threading import RLock
import time
from typing import Callable

from ..lab_mailbox import canonical
from .targets import FAILURES


DIRECTIVE_SCHEMA = 'factory.lab-directive/1'
IMAGE_DIGEST = re.compile(r'^sha256:[0-9a-f]{64}$')


@dataclass
class CandidateImage:
    version_id: str
    target_id: str
    image_digest: str | None
    active_frontier: bool = True
    pinned_baseline: bool = False
    last_used: float = 0
    active_runs: set[str] = field(default_factory=set)
    failure_class: str = 'none'
    report_validity: str = 'valid'
    discarded: bool = False
    gc_issued: bool = False


def directive_key(directive):
    """Hash the directive's canonical mailbox bytes, excluding the key itself."""
    body = {key: value for key, value in directive.items() if key != 'idem_key'}
    return 'directive-' + hashlib.sha256(canonical(body).encode('utf-8')).hexdigest()


def _directive(action, version_id, target_id, reason, *, image_digest=None, run_id=None):
    body = dict(schema=DIRECTIVE_SCHEMA, action=action, version_id=version_id,
                target_id=target_id, reason=reason)
    if image_digest is not None:
        body['image_digest'] = image_digest
    if run_id is not None:
        body['run_id'] = run_id
    body['idem_key'] = directive_key(body)
    validate_directive(body)
    return body


def validate_directive(value):
    if not isinstance(value, dict) or value.get('schema') != DIRECTIVE_SCHEMA:
        raise ValueError('Unknown directive schema')
    fields = {'schema', 'action', 'version_id', 'target_id', 'reason', 'idem_key'}
    action = value.get('action')
    if action == 'gc_image':
        fields.add('image_digest')
        if not IMAGE_DIGEST.fullmatch(str(value.get('image_digest', ''))):
            raise ValueError('gc_image requires a SHA-256 image digest; tags and commands are forbidden')
    elif action == 'teardown_container':
        fields.add('run_id')
    else:
        raise ValueError('Unsupported lifecycle directive')
    if set(value) != fields or any(not isinstance(value.get(key), str) or not value[key].strip()
                                   for key in fields):
        raise ValueError('Incomplete or unexpected directive fields')
    return dict(value)


class LifecycleController:
    """Issue cleanup policy decisions; only an explicit lab executor removes data."""

    def __init__(self, *, evidence_synced: Callable[[str], bool], candidate_cap=3,
                 clock: Callable[[], float] = time.monotonic,
                 image_pinned: Callable[[str, str], bool] | None = None,
                 image_lookup: Callable[[str], str | None] | None = None):
        if isinstance(candidate_cap, bool) or not isinstance(candidate_cap, int) or candidate_cap < 0:
            raise ValueError('candidate_cap must be a nonnegative integer')
        self.evidence_synced, self.candidate_cap, self.clock = evidence_synced, candidate_cap, clock
        self.image_pinned = image_pinned if image_pinned is not None else lambda target_id, image_digest: False
        self.image_lookup = image_lookup
        if not callable(self.image_pinned):
            raise ValueError('image_pinned must be a callable persistent retention guard')
        self._images: dict[str, CandidateImage] = {}
        self._protected: set[tuple[str, str]] = set()
        self._idem, self._teardown, self._lock = {}, {}, RLock()

    def register_candidate(self, version_id, target_id, image_digest=None, *, active_frontier=True,
                           pinned_baseline=False):
        if not version_id or not target_id or (image_digest is not None and not IMAGE_DIGEST.fullmatch(str(image_digest))):
            raise ValueError('Candidate identity requires version, target, and SHA-256 image digest')
        with self._lock:
            if self.image_lookup is not None:
                bound = self.image_lookup(version_id)
                if bound is not None:
                    if image_digest is not None and bound != image_digest:
                        raise ValueError('Version identity cannot change target or image')
                    image_digest = bound
            previous = self._images.get(version_id)
            if previous:
                if previous.target_id != target_id or (previous.image_digest is not None and image_digest is not None
                                                       and previous.image_digest != image_digest):
                    raise ValueError('Version identity cannot change target or image')
                if image_digest is not None:
                    previous.image_digest = image_digest
                previous.pinned_baseline = previous.pinned_baseline or bool(pinned_baseline)
                return previous
            row = CandidateImage(version_id, target_id, image_digest, bool(active_frontier),
                                 bool(pinned_baseline), self.clock())
            self._images[version_id] = row
            return row

    def protect_resource(self, target_id, image_digest, *, kind):
        if kind not in {'base', 'cuda', 'warm_slot', 'model_pack'}:
            raise ValueError('Only shared base/CUDA layers, warm slots and model packs use this protection')
        if not target_id or not IMAGE_DIGEST.fullmatch(str(image_digest)):
            raise ValueError('Protected resources must be digest addressed')
        with self._lock:
            self._protected.add((target_id, image_digest))

    def current_image(self, version_id):
        """Return the admitted immutable image identity, without exposing state."""
        with self._lock:
            if self.image_lookup is not None:
                bound = self.image_lookup(version_id)
                if bound is not None or version_id not in self._images:
                    return bound
            return self._images[version_id].image_digest

    def start_run(self, version_id, run_id, *, target_id=None):
        if not run_id:
            raise ValueError('run_id is required')
        with self._lock:
            if version_id not in self._images and target_id:
                self.register_candidate(version_id, target_id)
            row = self._images[version_id]
            if row.gc_issued or row.discarded:
                raise ValueError('Discarded candidate must be rebuilt and registered before running')
            if (version_id, run_id) in self._teardown:
                raise ValueError('A finished run cannot be restarted')
            row.active_runs.add(run_id)
            row.last_used = self.clock()

    def abandon_unstarted(self, version_id, run_id):
        """Undo only host-side preparation before a request could reach the agent."""
        with self._lock:
            if (version_id, run_id) in self._teardown:
                raise ValueError('Cannot abandon a run that entered cleanup')
            self._images[version_id].active_runs.discard(run_id)

    def finish_run(self, version_id, run_id, *, failure_class='none', report_validity='valid', target_id=None):
        """Always return teardown, including failures; retain the active lease until ACK."""
        if failure_class not in FAILURES or report_validity not in {'valid', 'invalid'}:
            raise ValueError('Unknown failure class or report validity')
        with self._lock:
            if version_id not in self._images and target_id:
                self.start_run(version_id, run_id, target_id=target_id)
            row = self._images[version_id]
            key = (version_id, run_id)
            if key not in self._teardown and run_id not in row.active_runs:
                raise ValueError('Unknown active run')
            row.failure_class, row.report_validity = failure_class, report_validity
            self._teardown.setdefault(key, _directive('teardown_container', version_id, row.target_id,
                                                       'run completed; flush host evidence and tear down owned container',
                                                       run_id=run_id))
            return dict(self._teardown[key])

    def acknowledge_teardown(self, version_id, run_id, *, acknowledgement):
        with self._lock:
            if (version_id, run_id) not in self._teardown or acknowledgement.get('ack') is not True:
                raise ValueError('A successful teardown acknowledgement is required')
            self._images[version_id].active_runs.discard(run_id)
            return self.collect_failed(version_id)

    def _eligible(self, row):
        if row.image_digest is None or row.pinned_baseline or row.active_runs or row.gc_issued:
            return False
        if (row.target_id, row.image_digest) in self._protected:
            return False
        if self.image_pinned(row.target_id, row.image_digest):
            return False
        # Different versions may share a thin image; protect every live reference.
        return not any(other.version_id != row.version_id
                       and (other.target_id, other.image_digest) == (row.target_id, row.image_digest)
                       and (other.pinned_baseline or other.active_frontier or other.active_runs)
                       and not other.gc_issued for other in self._images.values())

    def _gc(self, row, reason):
        if not self._eligible(row):
            return []
        row.gc_issued = True
        return [_directive('gc_image', row.version_id, row.target_id, reason, image_digest=row.image_digest)]

    def lifecycle(self, version_id, action, *, reason, idem_key):
        """RSI keep/promote/discard, plus internal supersede after its successor exists."""
        if action not in {'keep', 'promote', 'discard', 'supersede'} or not reason or not idem_key:
            raise ValueError('Lifecycle signal requires a supported action, reason and idem_key')
        fingerprint = (version_id, action, reason)
        with self._lock:
            if idem_key in self._idem:
                old, result = self._idem[idem_key]
                if old != fingerprint:
                    raise ValueError('IDEMPOTENCY_CONFLICT: lifecycle key reused')
                return json.loads(json.dumps(result))
            row = self._images[version_id]
            if action in {'keep', 'promote'} and (row.discarded or row.gc_issued):
                raise ValueError('Cannot retain an already discarded candidate')
            if action == 'keep':
                row.active_frontier = True
            elif action == 'promote':
                row.pinned_baseline = True
                row.active_frontier = False
            else:
                row.discarded, row.active_frontier = True, False
            row.last_used = self.clock()
            result = self._gc(row, action + ': ' + reason) if row.discarded else []
            self._idem[idem_key] = (fingerprint, result)
            return json.loads(json.dumps(result))

    def collect_failed(self, version_id):
        """Re-evaluate after verified evidence ingestion or teardown completion."""
        with self._lock:
            row = self._images[version_id]
            if row.discarded:
                return self._gc(row, 'discarded candidate; run teardown completed')
            # A malformed/conflicting report cannot establish an engine failure.
            # In particular a new image for the same source identity needs host
            # lineage/build diagnosis, while run-scoped teardown still proceeds.
            failed = row.failure_class in {'build_failed', 'smoke_failed', 'test_failed'}
            if failed and self.evidence_synced(version_id):
                row.active_frontier = False
                return self._gc(row, 'failed verdict and Factory SHA-256 ingest acknowledged')
            return []

    def enforce_lru(self, target_id):
        with self._lock:
            rows = [r for r in self._images.values() if r.target_id == target_id and not r.gc_issued]
            overflow = max(0, len(rows) - self.candidate_cap)
            directives = []
            for row in sorted(rows, key=lambda r: (r.last_used, r.version_id)):
                if not overflow:
                    break
                if row.active_frontier or not self._eligible(row):
                    continue
                directives += self._gc(row, 'candidate image LRU cap')
                overflow -= 1
            return directives


def emit_directive(manager, task_id, request_id, directive):
    """Use the existing mailbox; identical retries return the original question."""
    value = validate_directive(directive)
    encoded = canonical(value)
    lock = manager.__dict__.setdefault('_control_directive_lock', RLock())
    with lock:
        for message in manager.mailbox.thread(request_id)['messages']:
            if message['sender'] != 'factory' or message['type'] != 'question':
                continue
            try:
                previous = json.loads(message['body']['text'])
            except (KeyError, TypeError, ValueError):
                continue
            if isinstance(previous, dict) and previous.get('idem_key') == value['idem_key']:
                if previous != value:
                    raise ValueError('IDEMPOTENCY_CONFLICT: directive key reused')
                return dict(request_id=request_id, question=message['id'])
        return manager.ask(task_id, request_id, encoded)


def _known_images(agent, package, request_id):
    """Only candidate images are eligible; a baseline arm is never a GC target."""
    from ..lab_manager import admission_problems, report_problems
    known = set()
    roles = {arm['id']: arm['role'] for arm in package['contract']['document']['arms']}
    candidates = {spec['subject'] for arm, spec in package['lab_task']['arms'].items()
                  if roles.get(arm) in {'candidate', 'combined'}}
    for name in candidates:
        subject = package['subjects'][name]
        if subject.get('kind') == 'container_image':
            known.add(subject.get('identity', {}).get('id'))
    engine = package.get('release', {}).get('document', {}).get('engine', {})
    known.update(engine.get(section, {}).get('digest') for section in ('manifest', 'config'))
    admission = agent.admission(request_id) or {}
    known.update(admission.get('image', {}).get(key) for key in ('manifest_digest', 'config_digest', 'id', 'local_id'))
    thread = agent.mailbox.thread(request_id)
    ignored = {row['id'] for row in thread['ignored']}
    for message in thread['messages']:
        if message['type'] != 'report' or message['id'] in ignored:
            continue
        report = message['body']
        if (report.get('request_id') != request_id or report_problems(report, package)
                or admission_problems(report, package, request_id)):
            continue
        for name in candidates:
            subject = package['subjects'][name]
            build = report.get('builds', {}).get(name, {})
            payload = subject.get('payload', {})
            if (subject.get('kind') == 'source' and payload.get('format') == 'source-bundle'
                    and build.get('head_tree') == payload.get('head_tree')):
                known.add(build.get('image_id'))
    return {value for value in known if isinstance(value, str) and IMAGE_DIGEST.fullmatch(value)}


def consume_directives(agent, request_id, executor, *, target_id=None):
    """Execute typed cleanup operations through an explicit, idempotent host adapter.

    Successful results are persisted before answering when ``agent.state`` is set.
    Executors must themselves tolerate repeated removal after a crash between the
    side effect and receipt write. Unsupported or failed directives never ACK.
    """
    from ..lab_agent import accepted_by
    if not callable(executor):
        raise ValueError('An explicit lifecycle executor is required')
    lock = agent.__dict__.setdefault('_control_directive_lock', RLock())
    agent.__dict__.setdefault('_control_directive_results', {})
    with lock:
        thread = agent.mailbox.thread(request_id)
        owner = accepted_by(thread)
        if owner is not None and owner != agent.name:
            raise ValueError('This agent does not own the lab request')
        target_id = target_id or agent.name
        package = agent.mailbox.package(request_id)
        completed = []
        for message in thread['messages']:
            if message['id'] not in thread['open_questions'] or message['sender'] != 'factory':
                continue
            try:
                directive = json.loads(message['body'].get('text', ''))
            except (TypeError, ValueError):
                continue
            if not isinstance(directive, dict) or directive.get('schema') != DIRECTIVE_SCHEMA:
                continue
            validate_directive(directive)
            if thread['state'] not in {'reported', 'failed', 'rejected', 'cancelled'}:
                raise ValueError('Run must be terminal before lifecycle cleanup')
            if directive['target_id'] != target_id:
                raise ValueError('Directive targets another physical machine')
            context = package.get('lab_task', {}).get('extensions', {}).get('factory.lab-control', {}).get('context')
            if (not isinstance(context, dict)
                    or any(not isinstance(context.get(key), str) or not context[key]
                           for key in ('version_id', 'run_id', 'target_id'))
                    or directive['version_id'] != context['version_id']
                    or directive['target_id'] != context['target_id']
                    or (directive['action'] == 'teardown_container' and directive['run_id'] != context['run_id'])):
                raise ValueError('Directive differs from the sealed execution context')
            if directive['action'] == 'gc_image' and directive['image_digest'] not in _known_images(agent, package, request_id):
                raise ValueError('GC image is not bound to this request or its admission')
            key = hashlib.sha256((request_id + '\0' + directive['idem_key']).encode()).hexdigest()
            path = Path(agent.state) / 'control-directives' / (key + '.json') if agent.state else None
            receipt = agent._control_directive_results.get(key)
            if receipt is None and path and path.is_file():
                receipt = json.loads(path.read_text(encoding='utf-8'))
            if receipt is not None and receipt['directive'] != directive:
                raise ValueError('IDEMPOTENCY_CONFLICT: persisted directive differs')
            if receipt is None:
                result = executor(dict(directive))
                if not isinstance(result, dict) or result.get('ack') is not True:
                    raise ValueError('Lifecycle executor did not acknowledge completion')
                receipt = dict(directive=directive, result=result)
                if path:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    temporary = path.with_suffix('.tmp')
                    temporary.write_text(canonical(receipt), encoding='utf-8')
                    temporary.replace(path)
                agent._control_directive_results[key] = receipt
            agent.answer(request_id, message['id'], 'Lifecycle directive completed.',
                         data=dict(ack=True, idem_key=directive['idem_key'], action=directive['action'],
                                   result=receipt['result']))
            completed.append(message['id'])
        return completed
