"""Strict local JSON boundaries for the additive Lab Manager control plane."""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
import json
import re

PURPOSES = frozenset({'fast_screening', 'acceptance_validation', 'diagnostic_profiling'})
FAILURE_CLASSES = frozenset({'none', 'build_failed', 'smoke_failed', 'test_failed', 'contaminated', 'infra_failed'})
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')
_COMMIT = re.compile(r'(?:[a-f0-9]{40}|[a-f0-9]{64})\Z')


class ControlError(ValueError):
    """Stable machine-readable rejection; detail is safe to show to the caller."""

    def __init__(self, code, detail, **details):
        super().__init__(detail)
        self.code = code
        self.error_code = code
        self.detail = detail
        self.details = details

    def to_dict(self):
        return dict(ack=False, error_code=self.code, detail=self.detail, **self.details)


def _fail(detail):
    raise ControlError('INVALID_REQUEST', detail)


def identifier(value, name):
    if not isinstance(value, str) or not _ID.fullmatch(value):
        _fail(f'{name}: expected a catalog identifier, not a command')
    return value


def _text(value, name):
    if not isinstance(value, str) or not value.strip():
        _fail(f'{name}: nonempty text required')


def _ids(value, name):
    if not isinstance(value, (list, tuple)):
        _fail(f'{name}: expected an array of identifiers')
    for item in value:
        identifier(item, name)
    if len(value) != len(set(value)):
        _fail(f'{name}: duplicate identifiers')


def _object(value, name, required, optional=()):
    if not isinstance(value, dict) or set(value) - set(required) - set(optional) or set(required) - set(value):
        _fail(f'{name}: expected fields {sorted(required)}, optional {sorted(optional)}')


def _digest(value, name):
    if not isinstance(value, str) or not _SHA.fullmatch(value):
        _fail(f'{name}: expected a SHA-256 digest')


class JsonMessage:
    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, dict):
            _fail(f'{cls.__name__}: expected a JSON object')
        known = {field.name for field in fields(cls)}
        if set(value) - known:
            _fail(f'{cls.__name__}: unknown fields {sorted(set(value) - known)}')
        try:
            return cls(**value)
        except TypeError as exc:
            raise ControlError('INVALID_REQUEST', f'{cls.__name__}: {exc}') from None

    def to_dict(self):
        return json.loads(json.dumps(asdict(self), allow_nan=False))


@dataclass(frozen=True)
class CodeReadySignal(JsonMessage):
    task_id: str
    node_id: str
    source_ref: dict
    contract_ref: dict
    team_id: str
    idem_key: str

    def __post_init__(self):
        for key in ('task_id', 'node_id', 'team_id', 'idem_key'):
            identifier(getattr(self, key), key)
        _object(self.source_ref, 'source_ref', {'checkout', 'commit', 'recipe'}, {'base', 'repository'})
        _text(self.source_ref['checkout'], 'source_ref.checkout')
        identifier(self.source_ref['recipe'], 'source_ref.recipe')
        for key in ('commit', 'base'):
            if key in self.source_ref and (not isinstance(self.source_ref[key], str) or not _COMMIT.fullmatch(self.source_ref[key])):
                _fail(f'source_ref.{key}: a full immutable Git object ID is required')
        if 'repository' in self.source_ref:
            _text(self.source_ref['repository'], 'source_ref.repository')
        _object(self.contract_ref, 'contract_ref', {'id', 'sha256'})
        _text(self.contract_ref['id'], 'contract_ref.id')
        _digest(self.contract_ref['sha256'], 'contract_ref.sha256')


@dataclass(frozen=True)
class LoopTestRequest(JsonMessage):
    proposal_id: str
    team_id: str
    target_affinity: str | None
    purpose: str
    hypothesis_id: str
    changed_components: list[str]
    requested_tests: list[str]
    requested_telemetry: list[str]
    baseline_ref: str | None
    t3_policy: str
    time_budget_s: int
    idem_key: str

    profile_tier: str | None = None
    kernel_profile: bool | None = None

    def to_dict(self):
        # Preserve the identity of already persisted requests without profiling fields.
        payload = super().to_dict()
        for key in ("profile_tier", "kernel_profile"):
            if payload[key] is None:
                del payload[key]
        return payload

    def __post_init__(self):
        for key in ('proposal_id', 'team_id', 'hypothesis_id', 'idem_key'):
            identifier(getattr(self, key), key)
        for key in ('target_affinity', 'baseline_ref'):
            if getattr(self, key) is not None:
                identifier(getattr(self, key), key)
        for key in ('changed_components', 'requested_tests', 'requested_telemetry'):
            _ids(getattr(self, key), key)
        from ..kernel_profiler import profile_tier

        try:
            profile_tier(self.to_dict())
        except ValueError as exc:
            _fail(str(exc))
        if self.purpose not in PURPOSES:
            _fail('purpose: unknown test purpose')
        if self.t3_policy not in {'degrade_to_unavailable', 'require_diagnostic_build'}:
            _fail('t3_policy: unknown policy')
        if type(self.time_budget_s) is not int or self.time_budget_s < 1:
            _fail('time_budget_s: positive integer required')


@dataclass(frozen=True)
class CandidateLifecycleSignal(JsonMessage):
    version_id: str
    action: str
    reason: str
    idem_key: str

    def __post_init__(self):
        identifier(self.version_id, 'version_id')
        identifier(self.idem_key, 'idem_key')
        if self.action not in {'keep', 'promote', 'discard'}:
            _fail('action: expected keep, promote or discard')
        _text(self.reason, 'reason')


@dataclass(frozen=True)
class LabFeedback(JsonMessage):
    version_id: str
    team_id: str
    target_id: str
    proposal_id: str
    purpose: str
    report_validity: str
    machine_readiness: str
    acceptance_verdict: str
    failure_class: str
    comparison_mode: str
    baseline_deltas: dict
    telemetry: dict
    artifact_refs: list[dict]
    schema: str = 'factory.lab-feedback/1'

    def __post_init__(self):
        for key in ('version_id', 'team_id', 'target_id', 'proposal_id'):
            identifier(getattr(self, key), key)
        options = {
            'schema': {'factory.lab-feedback/1'}, 'purpose': PURPOSES,
            'report_validity': {'valid', 'invalid'},
            'machine_readiness': {'ready', 'degraded', 'quarantined'},
            'acceptance_verdict': {'pass', 'fail', 'screening_pass', 'inconclusive', 'diagnostic_only'},
            'failure_class': FAILURE_CLASSES,
            'comparison_mode': {'none', 'historical', 'paired_ab'},
        }
        for key, allowed in options.items():
            if getattr(self, key) not in allowed:
                _fail(f'{key}: invalid value')
        if self.acceptance_verdict == 'pass' and self.purpose != 'acceptance_validation':
            _fail('Only acceptance_validation may emit a promotion pass')
        if not isinstance(self.baseline_deltas, dict) or not isinstance(self.telemetry, dict):
            _fail('baseline_deltas and telemetry must be objects')
        for metric, row in self.telemetry.items():
            identifier(metric, 'telemetry metric')
            if not isinstance(row, dict) or row.get('status') not in {'ok', 'unavailable', 'not_applicable'}:
                _fail(f'telemetry.{metric}: explicit three-state status required')
            value = row.get('value')
            if row['status'] == 'ok':
                if value is None:
                    _fail(f'telemetry.{metric}: ok requires an explicit non-null JSON value')
            elif value is not None:
                _fail(f'telemetry.{metric}: unavailable/not_applicable must not contain a numeric value')
        if not isinstance(self.artifact_refs, list):
            _fail('artifact_refs: expected an array')
        for row in self.artifact_refs:
            if not isinstance(row, dict):
                _fail('artifact_refs: expected artifact objects')
            _digest(row.get('sha256'), 'artifact_refs.sha256')
        try:
            json.dumps(asdict(self), allow_nan=False)
        except (TypeError, ValueError):
            _fail('feedback must contain finite JSON values')
