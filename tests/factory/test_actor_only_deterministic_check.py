"""Slice 1 tests: CE-01 / CC-05 deterministic actor-only checks, SC-04 error_kind, VE-01/VE-02 promotion."""
import json
import subprocess

import pytest

from jiuwenswarm.factory import acceptance, node_check, scheduler_actions as actions, telemetry
from jiuwenswarm.factory.store import Store


def test_ve01_ve02_promotion_rejects_custody_smoke_and_mismatched_attempt(tmp_path):
    store = Store(tmp_path / 'home')
    store.create_task(dict(task_id='t-promo', objective='MiMo perf', contract_id='mimo'))

    # 1. Custody receipt alone (delivered) MUST NEVER authorize promotion
    store.append_observation('t-promo', dict(
        obs_id='labreq-1:request', kind='lab_request',
        values=dict(request_id='labreq-1', package_id='labpkg-1', state='requested'),
        source_artifacts=[], limitations='none', host_run={'by': 'test'},
    ))
    with pytest.raises(ValueError, match='custody/delivered'):
        acceptance.validate_promotion(store, 't-promo')

    # 2. Smoke/screening report MUST NEVER authorize promotion
    store.append_observation('t-promo', dict(
        obs_id='labreq-1:report', kind='lab_report',
        values=dict(request_id='labreq-1', scope='smoke', valid=True,
                    report=dict(verdict='pass', checks=[dict(id='smoke', verdict='pass')])),
        source_artifacts=[], limitations='none', host_run={'by': 'test'},
    ))
    with pytest.raises(ValueError, match='Screening/smoke'):
        acceptance.validate_promotion(store, 't-promo', report_obs_id='labreq-1:report')

    # 3. Full acceptance report requires matching acceptance_attempt_id
    attempt = store.create_attempt('t-promo', dict(
        attempt_id='att-accept-1', kind='lab', idem_key='accept-1', fingerprint='fp-1',
        request=dict(kind='lab'),
    ))
    att_id = attempt['attempt_id']
    store.transition_attempt('t-promo', att_id, 'running')
    store.transition_attempt('t-promo', att_id, 'succeeded')
    store.append_observation('t-promo', dict(
        obs_id='labreq-2:report', kind='lab_report',
        values=dict(request_id='labreq-2', attempt_id=att_id, scope='acceptance', valid=True,
                    report=dict(verdict='pass', metrics=dict(ttft_ms=120.0),
                                checks=[dict(id='greedy', verdict='pass')])),
        source_artifacts=[], limitations='none', host_run={'by': 'test'},
    ))
    with pytest.raises(ValueError, match='not found'):
        acceptance.validate_promotion(store, 't-promo', acceptance_attempt_id='att-wrong', report_obs_id='labreq-2:report')

    ok = acceptance.validate_promotion(store, 't-promo', acceptance_attempt_id=att_id, report_obs_id='labreq-2:report')
    assert ok['promoted'] is True and ok['attempt_id'] == att_id


def test_sc04_error_kind_classification_and_zero_cant_tell_retries(tmp_path):
    assert node_check._classify_error_kind(node_check.TransientTransportError('503')) == 'transient_transport'
    assert node_check._classify_error_kind(subprocess.TimeoutExpired(['x'], 5)) == 'transient_transport'
    assert node_check._classify_error_kind(node_check.ExecutionError('Reviewer command exited 1: temporary')) == 'transient_transport'
    assert node_check._classify_error_kind(node_check.InconclusiveDecision('checker', {})) == 'missing_input'
    assert node_check._classify_error_kind(node_check.CheckError('missing ref')) == 'missing_input'
    assert node_check._classify_error_kind(node_check.ExecutionError('Node review exceeds 200000 bytes')) == 'stable_defect'
    assert node_check._classify_error_kind(RuntimeError('bug')) == 'stable_defect'

    # _role_decision stops immediately on first cant_tell (1 call, 0 retries)
    calls = []
    class CantTellReviewer:
        identity = 'fake:cant-tell'
        def __call__(self, prompt, *, role='checker', workspace=None):
            calls.append(role)
            return json.dumps(dict(
                verdict='cant_tell',
                rules=[dict(rule='r1', status='cant_tell', evidence='missing receipt')],
                findings=[],
            ))
    with pytest.raises(node_check.InconclusiveDecision) as exc_info:
        node_check._role_decision(CantTellReviewer(), 'checker', {'outputs': {}}, tmp_path)
    assert len(calls) == 1
    assert 'cant_tell' in str(exc_info.value) and 'twice' not in str(exc_info.value)


def test_deterministic_only_helper_and_host_judgment():
    assert node_check._is_deterministic_only({'ccs': [], 'verifier': {'review': False}}) is True
    assert node_check._is_deterministic_only({'ccs': [], 'verifier': {'review': True}}) is False
    assert node_check._has_agent_judgment({
        'decided_by': 'host', 'deterministic': True, 'reviewer': 'host:deterministic', 'session_id': 'abc',
    }) is True
    # Non-deterministic row still strictly requires agent_reply
    assert node_check._has_agent_judgment({
        'decided_by': 'reviewer', 'reviewer': 'cmd:x', 'session_id': 'abc', 'agent_reply': None,
    }) is False
