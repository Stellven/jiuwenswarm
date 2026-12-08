"""Real contract/draft/compose validation for the additive control policy."""
from copy import deepcopy
import hashlib
import json

import pytest

from jiuwenswarm.factory.lab_control.interfaces import (
    CandidateLifecycleSignal, CodeReadySignal, ControlError, LabFeedback, LoopTestRequest,
)
from jiuwenswarm.factory.lab_control.planning import EXTENSION, PlanBuilder
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import DELIVERY_ORIGIN, LabManager, task_problems
from jiuwenswarm.factory.scheduler_handoff import compute_run_id


def loop_request(**overrides):
    value = dict(proposal_id='p1', team_id='team-a', target_affinity='spark-team-a', purpose='fast_screening',
                 hypothesis_id='h1', changed_components=['cache'], requested_tests=['speed'], requested_telemetry=[],
                 baseline_ref=None, t3_policy='degrade_to_unavailable', time_budget_s=120, idem_key='loop-1')
    return LoopTestRequest.from_dict(value | overrides)


@pytest.fixture
def policy_setup(store, tmp_path):
    thresholds = {'speed': {'min': 0.1, 'min_speedup': 1.01}}
    contract = dict(
        schema='factory.contract/2', contract_id='control-policy', version=1, title='Offline control policy',
        purpose='Validate the control boundary', scope=dict(covers=['Offline validation'], excludes=['GPU execution']),
        target=dict(profile='spark-gb10'), subject=dict(engine=dict(name='fixture', revision='a' * 40)),
        workload=dict(tool='fixture-command-adapter', argv=[], requests=[dict(id='p', params={})]),
        arms=[dict(id='A', role='baseline', summary='Baseline'), dict(id='B', role='candidate', summary='Candidate')],
        measurement=dict(primary='speed', metrics=dict(speed=dict(unit='tokens/s', better='higher', how='Raw samples')),
                         protocol=dict(repeats=2, order='AB')),
        correctness=dict(equivalence='approximate', checks=[
            dict(id='smoke', does='Load and sanity checks', applies_to=['A', 'B']),
            dict(id='memory', does='Memory safety floor', applies_to=['A', 'B']),
        ]),
        execution=dict(by='lab_agent', lab_profile='spark-gb10'), limits=dict(wall_clock_s=120),
        extensions={EXTENSION: dict(thresholds=thresholds, thresholds_frozen=True)},
    )
    path = tmp_path / 'control-policy.json'
    path.write_text(json.dumps(contract), encoding='utf-8')
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    store.create_task(dict(task_id='control', objective='Control policy checks', contract_id=str(path)))
    manager = LabManager(store, Mailbox(tmp_path / 'mailbox'), route='mailbox')
    catalog = {
        'smoke': dict(test=dict(id='smoke', check='smoke', arms=['A', 'B']), phase='smoke'),
        'memory': dict(test=dict(id='memory', check='memory', arms=['A', 'B']), phase='smoke'),
        'speed': dict(test=dict(id='speed', measure=['speed'], requests=['p'], arms=['A', 'B']), phase='benchmark'),
        'profile': dict(test=dict(id='profile', measure=['speed'], requests=['p'], arms=['A', 'B']), phase='profile'),
        'unused_tool': dict(test=dict(id='unused_tool', measure=['speed'], arms=['A', 'B']), phase='benchmark'),
    }
    agreed = dict(plan_version='plan-1', required_tests=['smoke', 'memory', 'speed', 'profile'], smoke_tests=['smoke', 'memory'],
                  phase_caps=dict(admit_build_s=10, smoke_s=10, benchmark_s=60, profile_s=30), thresholds=thresholds)
    telemetry = {'expert_tier': dict(tier='T3', hooks=['expert-tier-events']), 'gpu_power': dict(tier='T1')}
    subjects = dict(base=dict(kind='stock', identity=dict(revision='base')),
                    candidate=dict(kind='stock', identity=dict(revision='candidate')))
    ref = dict(id=str(path), sha256=digest)
    return dict(manager=manager, catalog=catalog, agreed=agreed, telemetry=telemetry, subjects=subjects,
                ref=ref, contract=contract, path=path)


def build(fixture, request=None, *, catalog=None, agreed=None, hooks=()):
    builder = PlanBuilder(catalog or fixture['catalog'], agreed or fixture['agreed'], fixture['telemetry'])
    return builder.build(fixture['manager'], 'control', request or loop_request(), dict(A='base', B='candidate'),
                         fixture['subjects'], fixture['ref'], available_hooks=hooks)


@pytest.mark.parametrize('purpose', ['acceptance_validation', 'diagnostic_profiling', 'fast_screening'])
def test_purposes_are_independent_and_compose_real_packages(policy_setup, purpose):
    request = loop_request(purpose=purpose, requested_tests=['profile'] if purpose == 'diagnostic_profiling' else ['speed'])
    plan = build(policy_setup, request)
    assert task_problems(plan, policy_setup['contract'], policy_setup['ref']['sha256']) == []
    composed = policy_setup['manager'].compose('control', plan)
    sent = policy_setup['manager'].send('control', composed['package_id'], purpose)
    assert sent['state'] == 'requested'
    manager = policy_setup['manager']
    package = manager.mailbox.package(sent['request_id'])
    assert DELIVERY_ORIGIN not in plan['extensions']
    origin = {DELIVERY_ORIGIN: dict(run_id=compute_run_id(manager.store.home, 'control'))}
    assert package['lab_task'] == dict(plan, extensions=plan['extensions'] | origin)
    ids = {row['id'] for row in plan['tests']}
    assert {'smoke', 'memory'} <= ids
    assert 'unused_tool' not in ids
    if purpose == 'acceptance_validation':
        assert ids == set(policy_setup['agreed']['required_tests'])
        speed = next(test for test in plan['tests'] if test['id'] == 'speed')
        assert speed['compare'] == dict(base='A', candidate='B', rounds=2)
        passes = plan['extensions'][EXTENSION]['passes']
        assert next(item for item in passes if item['id'] == 'scored')['profiled'] is False
        assert next(item for item in passes if item['id'] == 'profile')['profiled'] is True


def test_plan_is_deterministic_and_configuration_is_copied(policy_setup):
    builder = PlanBuilder(policy_setup['catalog'], policy_setup['agreed'], policy_setup['telemetry'])
    policy_setup['agreed']['thresholds']['speed']['min'] = -100
    arguments = (policy_setup['manager'], 'control', loop_request(), dict(A='base', B='candidate'), policy_setup['subjects'], policy_setup['ref'])
    assert builder.build(*arguments) == builder.build(*arguments)
    metadata = builder.build(*arguments)['extensions'][EXTENSION]
    assert metadata['thresholds']['speed']['min'] == 0.1
    assert metadata['phase_caps'] == dict(admit_build_s=10, smoke_s=10, benchmark_s=60, profile_s=0)
    assert metadata['smoke_gate']['early_abort'] is True


@pytest.mark.parametrize('configured_rounds,test_repeats,expected', [(7, 1, 7), (3, 9, 9)])
def test_acceptance_preserves_stricter_registered_repeat_requirements(policy_setup, configured_rounds, test_repeats, expected):
    catalog = deepcopy(policy_setup['catalog'])
    catalog['speed']['test'].update(compare=dict(base='A', candidate='B', rounds=configured_rounds), repeats=test_repeats)
    plan = build(policy_setup, loop_request(purpose='acceptance_validation'), catalog=catalog)
    speed = next(test for test in plan['tests'] if test['id'] == 'speed')
    assert speed['compare']['rounds'] == expected
    assert speed['repeats'] == expected


@pytest.mark.parametrize('changes, code', [
    ({'requested_tests': ['speed;rm-rf']}, 'INVALID_REQUEST'),
    ({'requested_tests': ['sh']}, 'UNKNOWN_TEST'),
    ({'requested_tests': [{'command': 'echo fabricated'}]}, 'INVALID_REQUEST'),
    ({'requested_telemetry': ['unregistered']}, 'UNKNOWN_TELEMETRY'),
    ({'time_budget_s': 10}, 'TIME_BUDGET_EXCEEDED'),
    ({'time_budget_s': True}, 'INVALID_REQUEST'),
    ({'purpose': 'acceptance'}, 'INVALID_REQUEST'),
])
def test_request_rejections(policy_setup, changes, code):
    with pytest.raises(ControlError) as error:
        build(policy_setup, loop_request(**changes))
    assert error.value.code == code


def test_missing_mandatory_gate_is_rejected_even_when_rsi_did_not_request_it(policy_setup):
    plan = deepcopy(policy_setup['agreed'])
    plan['required_tests'].remove('memory')
    plan['smoke_tests'].remove('memory')
    with pytest.raises(ControlError, match='required check memory') as error:
        build(policy_setup, agreed=plan)
    assert error.value.code == 'MISSING_MANDATORY_GATE'


def test_mandatory_check_must_cover_every_applicable_arm(policy_setup):
    catalog = deepcopy(policy_setup['catalog'])
    catalog['memory']['test']['arms'] = ['A']
    with pytest.raises(ControlError, match='required check memory'):
        build(policy_setup, catalog=catalog)


def test_relaxed_threshold_and_wrong_contract_pin_are_rejected(policy_setup):
    plan = deepcopy(policy_setup['agreed'])
    plan['thresholds']['speed']['min_speedup'] = 0.1
    with pytest.raises(ControlError) as error:
        build(policy_setup, agreed=plan)
    assert error.value.code == 'THRESHOLD_MISMATCH'
    policy_setup['ref']['sha256'] = 'f' * 64
    with pytest.raises(ControlError) as error:
        build(policy_setup)
    assert error.value.code == 'CONTRACT_PIN_MISMATCH'


def test_acceptance_rejects_unapproved_thresholds(policy_setup):
    policy_setup['contract']['extensions'][EXTENSION]['thresholds_frozen'] = False
    policy_setup['path'].write_text(json.dumps(policy_setup['contract']), encoding='utf-8')
    policy_setup['ref']['sha256'] = hashlib.sha256(policy_setup['path'].read_bytes()).hexdigest()
    with pytest.raises(ControlError) as error:
        build(policy_setup, loop_request(purpose='acceptance_validation'))
    assert error.value.code == 'THRESHOLDS_NOT_FROZEN'
    assert build(policy_setup)['purpose'] == 'fast_screening'


@pytest.mark.parametrize('field', ['policy', 'thresholds', 'phase_caps'])
@pytest.mark.parametrize('value', [None, [], 'invalid', 1, False])
def test_malformed_contract_policy_objects_are_explicitly_rejected(policy_setup, field, value):
    if field == 'policy':
        policy_setup['contract']['extensions'][EXTENSION] = value
    else:
        policy_setup['contract']['extensions'][EXTENSION][field] = value
    policy_setup['path'].write_text(json.dumps(policy_setup['contract']), encoding='utf-8')
    policy_setup['ref']['sha256'] = hashlib.sha256(policy_setup['path'].read_bytes()).hexdigest()
    with pytest.raises(ControlError) as error:
        build(policy_setup)
    assert error.value.code == 'INVALID_CONTRACT_POLICY'


def test_t3_degrades_without_zero_and_diagnostic_requirement_returns_hooks(policy_setup):
    request = loop_request(requested_telemetry=['expert_tier', 'gpu_power'])
    metadata = build(policy_setup, request)['extensions'][EXTENSION]
    assert metadata['expected_telemetry']['expert_tier'] == dict(status='unavailable', required_hooks=['expert-tier-events'])
    assert metadata['expected_telemetry']['gpu_power']['status'] == 'ok'
    request = loop_request(requested_telemetry=['expert_tier'], t3_policy='require_diagnostic_build')
    with pytest.raises(ControlError) as error:
        build(policy_setup, request)
    assert error.value.to_dict()['required_hooks'] == ['expert-tier-events']
    assert error.value.code == 'NEEDS_DIAGNOSTIC_BUILD'
    assert build(policy_setup, request, hooks=['expert-tier-events'])['extensions'][EXTENSION]['expected_telemetry']['expert_tier']['status'] == 'ok'


def test_t3_hook_iterator_is_shared_across_all_requested_metrics(policy_setup):
    policy_setup['telemetry']['tier_latency'] = dict(tier='T3', hooks=['expert-tier-events'])
    request = loop_request(requested_telemetry=['expert_tier', 'tier_latency'], t3_policy='require_diagnostic_build')
    metadata = build(policy_setup, request, hooks=iter(['expert-tier-events']))['extensions'][EXTENSION]
    assert metadata['expected_telemetry'] == {
        'expert_tier': dict(status='ok', required_hooks=[]),
        'tier_latency': dict(status='ok', required_hooks=[]),
    }


@pytest.mark.parametrize('hooks', ['expert-tier-events', None, [['expert-tier-events']], [1]])
def test_malformed_available_hooks_are_explicitly_rejected(policy_setup, hooks):
    with pytest.raises(ControlError) as error:
        build(policy_setup, hooks=hooks)
    assert error.value.code == 'INVALID_HOOKS'


@pytest.mark.parametrize('mutation', ['profile', 'command'])
def test_catalog_cannot_smuggle_commands_or_profile_scored_runs(policy_setup, mutation):
    catalog = deepcopy(policy_setup['catalog'])
    if mutation == 'profile':
        catalog['speed']['profiled'] = True
    else:
        catalog['speed']['test']['command'] = 'echo forged-speed'
    with pytest.raises(ControlError) as error:
        build(policy_setup, catalog=catalog)
    assert error.value.code == ('PROFILE_CONTAMINATION' if mutation == 'profile' else 'INVALID_CATALOG')


@pytest.mark.parametrize('field,value', [
    ('arms', None), ('arms', 2), ('arms', [['A']]), ('arms', []),
    ('check', []), ('measure', 'speed'), ('requests', [1]), ('repeats', True),
    ('compare', {'base': 'A', 'candidate': 'B', 'rounds': 0}),
])
@pytest.mark.parametrize('mutate_after_registration', [False, True])
def test_malformed_catalog_test_is_rejected_before_planning(policy_setup, field, value, mutate_after_registration):
    catalog = deepcopy(policy_setup['catalog'])
    if mutate_after_registration:
        builder = PlanBuilder(catalog, policy_setup['agreed'], policy_setup['telemetry'])
        builder.catalog['memory']['test'][field] = value
    else:
        catalog['memory']['test'][field] = value
    with pytest.raises(ControlError) as error:
        if mutate_after_registration:
            builder.build(policy_setup['manager'], 'control', loop_request(), dict(A='base', B='candidate'),
                          policy_setup['subjects'], policy_setup['ref'])
        else:
            PlanBuilder(catalog, policy_setup['agreed'], policy_setup['telemetry'])
    assert error.value.code == 'INVALID_CATALOG'


@pytest.mark.parametrize('field', ['phase', 'telemetry_tier', 'telemetry_catalog'])
def test_malformed_catalog_metadata_is_explicitly_rejected(policy_setup, field):
    catalog = deepcopy(policy_setup['catalog'])
    telemetry = deepcopy(policy_setup['telemetry'])
    if field == 'phase':
        catalog['speed']['phase'] = []
    elif field == 'telemetry_tier':
        telemetry['expert_tier']['tier'] = []
    else:
        telemetry = []
    with pytest.raises(ControlError) as error:
        PlanBuilder(catalog, policy_setup['agreed'], telemetry)
    assert error.value.code == 'INVALID_CATALOG'


def test_interfaces_reject_unknown_fields_mutable_refs_and_false_promotion():
    signal = dict(task_id='t', node_id='n', team_id='team-a', idem_key='code-1',
                  source_ref=dict(checkout='shared/engine', commit='a' * 40, recipe='llama-cpu-smoke'),
                  contract_ref=dict(id='contract', sha256='b' * 64))
    assert CodeReadySignal.from_dict(signal).to_dict() == signal
    signal['source_ref']['commit'] = 'main'
    with pytest.raises(ControlError, match='immutable Git'):
        CodeReadySignal.from_dict(signal)
    with pytest.raises(ControlError, match='unknown fields'):
        LoopTestRequest.from_dict(loop_request().to_dict() | {'shell': 'echo bypass'})
    assert CandidateLifecycleSignal.from_dict(dict(version_id='ver-1', action='discard', reason='RSI rejected hypothesis', idem_key='gc-1')).action == 'discard'
    feedback = dict(version_id='ver-1', team_id='team-a', target_id='spark-team-a', proposal_id='p1', purpose='fast_screening',
                    report_validity='valid', machine_readiness='ready', acceptance_verdict='screening_pass', failure_class='none',
                    comparison_mode='historical', baseline_deltas={}, telemetry={'t3': dict(status='unavailable', value=None)}, artifact_refs=[])
    assert LabFeedback.from_dict(feedback).to_dict()['schema'] == 'factory.lab-feedback/1'
    with pytest.raises(ControlError, match='promotion pass'):
        LabFeedback.from_dict(feedback | {'acceptance_verdict': 'pass'})
    feedback['telemetry']['t3']['value'] = 0
    with pytest.raises(ControlError, match='must not contain a numeric value'):
        LabFeedback.from_dict(feedback)
