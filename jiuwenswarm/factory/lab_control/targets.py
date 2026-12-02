"""In-process, non-preemptive leases for independently owned lab targets.

The registry is deliberately a small local coordinator, not a distributed lock
service. A host runs one coordinator and supplies a durable adapter if it needs
cross-process leases. A target is never released until cleanup is acknowledged.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import math
from threading import RLock
import time
from typing import Callable, Iterable, Mapping


PRIORITIES = {'fast_screening': 0, 'diagnostic_profiling': 1, 'acceptance_validation': 2}
FAILURES = {'none', 'build_failed', 'smoke_failed', 'test_failed', 'contaminated', 'infra_failed'}
TRANSITIONS = {
    'reserved': {'admitting_building', 'cleaning'},
    'admitting_building': {'running', 'cleaning'},
    'running': {'collecting', 'cleaning'},
    'collecting': {'cleaning'},
    'cleaning': set(),
}


@dataclass(frozen=True)
class Target:
    target_id: str
    team_id: str


@dataclass(frozen=True)
class Lease:
    run_id: str
    target_id: str
    request: dict


class TargetRegistry:
    """Serialize each Spark, prefer its owner, and age waiting work fairly."""

    def __init__(self, targets: Iterable[Target | Mapping], *, allow_spillover=False,
                 max_wait_s=3600, clock: Callable[[], float] = time.monotonic):
        if not math.isfinite(max_wait_s) or max_wait_s <= 0:
            raise ValueError('max_wait_s must be finite and positive')
        self.allow_spillover = allow_spillover
        self.max_wait_s, self.clock = max_wait_s, clock
        self._lock = RLock()
        self._targets, self._queue, self._idem = {}, {}, {}
        self._sequence = 0
        for supplied in targets:
            target = supplied if isinstance(supplied, Target) else Target(**supplied)
            if not target.target_id or not target.team_id or target.target_id in self._targets:
                raise ValueError('Targets need unique target_id and nonempty team_id')
            self._targets[target.target_id] = dict(target_id=target.target_id, team_id=target.team_id,
                                                  state='ready', run_id=None, failure_class='none')
        if not self._targets:
            raise ValueError('At least one target is required')

    @property
    def allow_spillover(self):
        return self._allow_spillover

    @allow_spillover.setter
    def allow_spillover(self, value):
        if type(value) is not bool:
            raise ValueError('allow_spillover must be an explicit boolean')
        self._allow_spillover = value

    def snapshot(self, target_id=None):
        with self._lock:
            if target_id is not None:
                return dict(self._targets[target_id])
            return {key: dict(value) for key, value in self._targets.items()}

    def enqueue(self, request):
        """Return the same run ID for identical retries, including completed runs."""
        supplied = request.to_dict() if hasattr(request, 'to_dict') else dict(request)
        encoded = json.dumps(supplied, sort_keys=True, separators=(',', ':'), allow_nan=False)
        payload = json.loads(encoded)
        for field in ('team_id', 'idem_key', 'proposal_id'):
            if not isinstance(payload.get(field), str) or not payload[field]:
                raise ValueError(f'{field} must be nonempty text')
        if payload.get('purpose') not in PRIORITIES:
            raise ValueError('Unknown test purpose')
        affinity = payload.get('target_affinity')
        if affinity is not None and affinity not in self._targets:
            raise ValueError('Unknown target affinity')
        owners = [t for t in self._targets.values() if t['team_id'] == payload['team_id']]
        if not owners:
            raise ValueError('Team has no registered target')
        if affinity and self._targets[affinity]['team_id'] != payload['team_id'] and not self.allow_spillover:
            raise ValueError('Cross-team target affinity is disabled')
        key = (payload['team_id'], payload['idem_key'])
        with self._lock:
            previous = self._idem.get(key)
            if previous:
                if previous['encoded'] != encoded:
                    raise ValueError('IDEMPOTENCY_CONFLICT: idem_key was used for a different request')
                return previous['run_id']
            run_id = 'labrun-' + hashlib.sha256(encoded.encode()).hexdigest()[:32]
            self._sequence += 1
            self._queue[run_id] = dict(request=payload, enqueued=self.clock(), sequence=self._sequence)
            self._idem[key] = dict(encoded=encoded, run_id=run_id)
            return run_id

    def _eligible(self, request):
        ready = [t for t in self._targets.values() if t['state'] == 'ready']
        affinity = request.get('target_affinity')
        own = [t for t in ready if t['team_id'] == request['team_id']
               and (affinity is None or t['target_id'] == affinity)]
        if own:
            return sorted(own, key=lambda t: t['target_id'])
        if not self.allow_spillover:
            return []
        # An affinity is the preferred physical target; spillover is explicit opt-in.
        return sorted(ready, key=lambda t: (t['target_id'] != affinity,
                                           t['team_id'] != request['team_id'], t['target_id']))

    def dispatch_next(self):
        with self._lock:
            now = self.clock()
            def priority(item):
                row = item[1]
                aged = now - row['enqueued'] >= self.max_wait_s
                # Once overdue, FIFO outranks every younger request, regardless of purpose.
                return (0, row['sequence']) if aged else (1, PRIORITIES[row['request']['purpose']], row['sequence'])
            for run_id, row in sorted(self._queue.items(), key=priority):
                available = self._eligible(row['request'])
                if not available:
                    continue
                target = available[0]
                target.update(state='reserved', run_id=run_id, failure_class='none')
                del self._queue[run_id]
                return Lease(run_id, target['target_id'], json.loads(json.dumps(row['request'])))
            return None

    def transition(self, target_id, run_id, state):
        with self._lock:
            target = self._owned(target_id, run_id)
            if state not in TRANSITIONS.get(target['state'], set()):
                raise ValueError(f"Invalid target transition: {target['state']} -> {state}")
            target['state'] = state
            return dict(target)

    def _owned(self, target_id, run_id):
        target = self._targets[target_id]
        if not run_id or target['run_id'] != run_id:
            raise ValueError('Lease owner mismatch')
        return target

    def finish(self, target_id, run_id, failure_class='none'):
        """Called only after the agent has acknowledged run-scoped teardown."""
        if failure_class not in FAILURES:
            raise ValueError('Unknown failure class')
        with self._lock:
            target = self._owned(target_id, run_id)
            if target['state'] != 'cleaning':
                raise ValueError('Cleanup must complete before releasing the target')
            target.update(state='quarantined' if failure_class == 'infra_failed' else 'ready',
                          run_id=None, failure_class=failure_class)
            return dict(target)

    def release_unstarted(self, target_id, run_id):
        """Roll back a reservation only before any work or admission was dispatched."""
        with self._lock:
            target = self._owned(target_id, run_id)
            if target['state'] != 'reserved':
                raise ValueError('Only an undispatched reservation may be rolled back')
            target.update(state='ready', run_id=None)

    def quarantine_cleanup(self, target_id, run_id):
        """Block scheduling and retain ownership until the exact run is reconciled."""
        with self._lock:
            target = self._owned(target_id, run_id)
            if target['state'] not in {'cleaning', 'quarantined'}:
                raise ValueError('Only a target awaiting teardown can be quarantined for cleanup')
            target.update(state='quarantined', failure_class='infra_failed')
            return dict(target)

    def unlock(self, target_id, *, readiness_verified, reason, run_id=None):
        if readiness_verified is not True or not isinstance(reason, str) or not reason.strip():
            raise ValueError('Unlock requires a successful readiness probe and a recorded reason')
        with self._lock:
            target = self._targets[target_id]
            if target['state'] != 'quarantined':
                raise ValueError('Only quarantined targets may be unlocked')
            if target['run_id'] != run_id:
                raise ValueError('Lease owner mismatch during reconciliation')
            target.update(state='ready', run_id=None, failure_class='none', unlock_reason=reason)
            return dict(target)

    def pending(self):
        with self._lock:
            return list(self._queue)
