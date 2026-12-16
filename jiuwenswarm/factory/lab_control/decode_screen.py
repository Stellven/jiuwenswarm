"""Registered, correctness-only llama.cpp screen for prebuilt release arms."""
from __future__ import annotations

from copy import deepcopy
import re

from ..contract_v2 import arms_for
from ..lab_manager import PAIRED_VERIFICATION_EXTENSION, paired_stock_arm
from ..lab_screening import BIT_EXACT, gate_policy
from .history import canonical, digest
from .planning import EXTENSION, PlanBuilder

VERSION = 'llama-greedy-v1'
REQUIRED = ('candidate_activation', 'candidate_opt_out', 'greedy_token_parity')
ARTIFACT = 'activation-parity-prefix.json'


def _require(condition, detail):
    if not condition:
        raise ValueError('Decode screen: ' + detail)


def catalog(contract):
    """Register the Stage 1 checks as a smoke pass, including any mandatory prefix check."""
    checks = {row['id']: row for row in contract['correctness']['checks']}
    selected = set(REQUIRED) | {key for key, row in checks.items() if row.get('required', True)}
    _require(selected <= checks.keys() and selected <= {*REQUIRED, 'exact_prefix_reuse'},
             'missing activation, opt-out or parity, or unsupported mandatory check')
    ids = [row['id'] for row in contract['workload']['requests']]
    entries = {}
    for key in sorted(selected):
        check = checks[key]
        arms = arms_for(contract, check['applies_to'])
        test = dict(id=key, check=key, does=check['does'], arms=arms, requests=ids)
        entries[key] = dict(test=test, phase='smoke', profiled=False)
    return entries


class DecodeScreenPlan(PlanBuilder):
    """Both OCI images must already exist. Only the smoke command gets a GPU budget."""

    _prebuilt_screen = True

    def __init__(self, contract):
        entries = catalog(contract)
        policy = contract.get('extensions', {}).get(EXTENSION, {})
        screen = policy.get('decode_screen')
        _require(isinstance(screen, dict) and set(screen) == {'version', 'time_budget_s'}
                 and screen['version'] == VERSION, 'unknown version or settings')
        budget = screen['time_budget_s']
        _require(type(budget) is int and 0 < budget <= contract.get('limits', {}).get('wall_clock_s', budget),
                 'time budget must fit the contract')
        _require(policy.get('thresholds', {}) == {} and 'phase_caps' not in policy,
                 'this check-only plan uses exact token agreement and a single command budget')
        super().__init__(entries, dict(plan_version=VERSION, smoke_tests=list(entries), required_tests=list(entries),
                                      thresholds={}, phase_caps=dict(admit_build_s=0, smoke_s=budget,
                                                                     benchmark_s=0, profile_s=0)))


def bind_task(task, contract, contract_sha256):
    """Derive the entire screen from the pinned contract, never from a Scheduler override."""
    from deploy.lab_agent.activation_parity_prefix import _fixture, PROMOTE_WARMED

    planner = PlanBuilder.for_decode_screen(contract)
    screen = contract['extensions'][EXTENSION]['decode_screen']
    budget = screen['time_budget_s']
    _require(task['purpose'] == 'fast_screening', 'only fast_screening can use this contract')
    _require(contract['target']['profile'] == 'spark-gb10' and contract['subject']['engine']['name'] == 'llama.cpp',
             'expected llama.cpp on spark-gb10')
    settings = contract['extensions'].get(PAIRED_VERIFICATION_EXTENSION)
    _require(isinstance(settings, dict) and settings.get('gate_policy') == BIT_EXACT
             and gate_policy(settings) == BIT_EXACT and not settings.get(PROMOTE_WARMED),
             'requires the bit_exact Stage 1 fixture without warmed promotion')
    _require('pinned_baseline' not in task['constraints'] and not contract['measurement'].get('pinned_baseline'),
             'requires a fresh stock arm')
    _require(not {'factory.sol-execbench', 'factory.kernel-profile'} & contract['extensions'].keys(),
             'incompatible runner settings')
    _require(all(test.get('check') in {row['id'] for row in contract['correctness']['checks']}
                 or test.get('id') == 'measure' for test in task['tests']),
             'cannot omit additional task checks')
    entries = planner.catalog
    task['tests'] = [entry['test'] for entry in entries.values()]
    task['constraints'].update(wall_clock_s=budget, max_gpu_launches=3)
    _, roles, requests = _fixture(dict(contract=dict(document=contract), lab_task=task))
    _require('baseline' in roles and paired_stock_arm(contract, task, task['subjects']) == roles['baseline'],
             'the stock subject must match the contract baseline')
    _require(all(roles['candidate'] in test['arms'] for test in task['tests']),
             'the candidate must be covered by every selected check')
    _require(all(16 <= row['params']['n_predict'] <= 32 for row in requests),
             'expected two Stage 1 windows of 16–32 tokens')
    candidate = task['subjects'].get(task['arms'][roles['candidate']]['subject'], {})
    image = candidate.get('identity', {}).get('id')
    _require(candidate.get('kind') == 'container_image' and isinstance(image, str)
             and re.fullmatch(r'sha256:[0-9a-f]{64}', image) and image != settings['baseline_image_id'],
             'expected a distinct immutable candidate image')
    pins = dict(screen, contract_sha256=contract_sha256, fixture_sha256=digest(settings),
                workload_sha256=digest(contract['workload']), candidate_image_id=image,
                baseline_image_id=settings['baseline_image_id'], numerical_check='bit_exact_tokens')
    plan = dict(schema='factory.lab-control-plan/1', plan_version=VERSION, purpose='fast_screening',
                decode_screen=pins, thresholds={}, expected_telemetry={},
                phase_caps=planner.agreed_plan['phase_caps'],
                smoke_gate=dict(tests=list(entries), early_abort=True),
                passes=[dict(id='smoke', test_ids=list(entries), profiled=False)])
    plan['plan_sha256'] = digest(plan)
    task.setdefault('extensions', {})[EXTENSION] = plan
    task['deliverables']['files'] = [dict(name=ARTIFACT, media_type='application/json')]
    return plan


def validate_task(task, contract, contract_sha256):
    """Rebuild before dispatch and execution, even if the caller recomputed the plan hash."""
    try:
        rebuilt = deepcopy(task)
        expected = bind_task(rebuilt, contract, contract_sha256)
        actual = task['extensions'][EXTENSION]
        # LabControl binds physical run identity separately at dispatch.
        if 'context' in actual:
            context = actual['context']
            _require(isinstance(context, dict) and set(context) == {'version_id', 'proposal_id', 'target_id', 'run_id'}
                     and all(isinstance(value, str) and value for value in context.values()), 'invalid run context')
            expected['context'] = context
        _require(canonical(actual) == canonical(expected)
                 and all(canonical(task[key]) == canonical(rebuilt[key])
                         for key in ('tests', 'constraints', 'deliverables')),
                 'the supplied task differs from the registered plan')
        return expected
    except (KeyError, TypeError, AttributeError, IndexError) as exc:
        raise ValueError('Decode screen: incomplete task or contract') from exc


def validate_release(task, contract, document):
    from deploy.lab_agent.activation_parity_prefix import _validate_launch
    from ..release import pack_identity

    fixture = contract['extensions'][PAIRED_VERIFICATION_EXTENSION]
    engine = (document or {}).get('engine') or {}
    image = task['extensions'][EXTENSION]['decode_screen']['candidate_image_id']
    _require((engine.get('config') or {}).get('digest') == image
             and (engine.get('manifest') or {}).get('digest')
             and (engine.get('requires') or {}).get('profile', 'spark-gb10') == 'spark-gb10',
             'candidate must name the sealed OCI engine')
    pack = pack_identity(document['pack']) if document.get('pack') else {}
    _require(pack.get('sha256') == fixture['pack_sha256'], 'the model pack differs from the pinned fixture')
    roles = {row['role']: row['id'] for row in contract['arms']}
    _validate_launch(document, task, contract, fixture, roles, pack['first'])
