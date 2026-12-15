"""Deterministic catalog-only plans, delegating wire validation to upstream M2."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import math

from jsonschema import Draft202012Validator

from ..contract_v2 import arms_for, problems as contract_problems, schema
from ..lab_manager import task_problems
from ..lab_mailbox import canonical
from .interfaces import ControlError, LoopTestRequest, identifier

EXTENSION = 'factory.lab-control'
PHASE_KEYS = ('admit_build_s', 'smoke_s', 'benchmark_s', 'profile_s')


def _reject(code, detail, **extra):
    raise ControlError(code, detail, **extra)


class PlanBuilder:
    """Catalog and agreed plan are trusted configuration, never RSI command input.

    A catalog entry is ``{test: <lab-task test>, phase: smoke|benchmark|profile,
    profiled: bool}``. The plan names required_tests and smoke_tests, a plan_version,
    frozen thresholds and four phase_caps. T3 catalog entries declare tier and hooks.
    """

    def __init__(self, catalog, agreed_plan, telemetry_catalog=None):
        self.catalog = deepcopy(catalog)
        self.agreed_plan = deepcopy(agreed_plan)
        self.telemetry_catalog = deepcopy({} if telemetry_catalog is None else telemetry_catalog)
        self._validate_config()

    @staticmethod
    def for_decode_screen(contract):
        """Register the prebuilt three-arm gate for the pinned llama.cpp contract."""
        from .decode_screen import DecodeScreenPlan
        return DecodeScreenPlan(contract)

    _prebuilt_screen = False

    def _validate_config(self):
        if not isinstance(self.catalog, dict) or not self.catalog:
            _reject('INVALID_CATALOG', 'A nonempty registered test catalog is required')
        validator = Draft202012Validator(schema('lab-task-1.schema.json'))
        test_schema = validator.schema['properties']['tests']['items']
        for key, row in self.catalog.items():
            identifier(key, 'catalog test')
            if not isinstance(row, dict) or set(row) - {'test', 'phase', 'profiled'}:
                _reject('INVALID_CATALOG', f'{key}: only structured test, phase and profiled fields are allowed')
            if row.get('phase') not in ('smoke', 'benchmark', 'profile') or not isinstance(row.get('test'), dict):
                _reject('INVALID_CATALOG', f'{key}: test and registered phase required')
            if row['test'].get('id') != key:
                _reject('INVALID_CATALOG', f'{key}: test ID must equal its catalog key')
            errors = sorted(validator.descend(row['test'], test_schema), key=lambda error: str(list(error.absolute_path)))
            if errors:
                _reject('INVALID_CATALOG', f'{key}: ' + '; '.join(error.message for error in errors))
            profiled = row.get('profiled', row['phase'] == 'profile')
            if type(profiled) is not bool or profiled != (row['phase'] == 'profile'):
                _reject('PROFILE_CONTAMINATION', f'{key}: profiled tests must have their own profile pass')

        required = {'plan_version', 'required_tests', 'smoke_tests', 'thresholds', 'phase_caps'}
        plan = self.agreed_plan
        if not isinstance(plan, dict) or set(plan) != required:
            _reject('INVALID_PLAN', f'Agreed plan requires exactly {sorted(required)}')
        identifier(plan['plan_version'], 'plan_version')
        for key in ('required_tests', 'smoke_tests'):
            items = plan[key]
            if not isinstance(items, list) or not items or any(not isinstance(item, str) for item in items):
                _reject('INVALID_PLAN', f'{key}: nonempty catalog ID array required')
            if len(items) != len(set(items)) or set(items) - set(self.catalog):
                _reject('UNKNOWN_TEST', f'{key}: duplicate or unregistered test IDs')
        if not set(plan['smoke_tests']) <= set(plan['required_tests']):
            _reject('MISSING_MANDATORY_GATE', 'Agreed plan must require its Smoke Gate')
        if any(self.catalog[key]['phase'] != 'smoke' or 'check' not in self.catalog[key]['test'] for key in plan['smoke_tests']):
            _reject('INVALID_PLAN', 'Smoke Gate IDs must name smoke-phase contract checks')
        caps = plan['phase_caps']
        if not isinstance(caps, dict) or set(caps) != set(PHASE_KEYS):
            _reject('INVALID_BUDGET', 'All four phase caps are required')
        if (any(type(value) is not int or value < 0 for value in caps.values())
                or (not self._prebuilt_screen and not caps['admit_build_s']) or not caps['smoke_s']):
            _reject('INVALID_BUDGET', 'Nonnegative phase caps and positive admission/smoke caps required')
        thresholds = plan['thresholds']
        if not isinstance(thresholds, dict):
            _reject('INVALID_THRESHOLDS', 'Thresholds must be a metric map')
        for metric, row in thresholds.items():
            identifier(metric, 'threshold metric')
            if not isinstance(row, dict) or not row or set(row) - {'min', 'max', 'min_speedup'}:
                _reject('INVALID_THRESHOLDS', f'{metric}: expected min, max or min_speedup')
            if any(isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) for value in row.values()):
                _reject('INVALID_THRESHOLDS', f'{metric}: finite numeric thresholds required')
            if row.get('min', -math.inf) > row.get('max', math.inf) or row.get('min_speedup', 1) <= 0:
                _reject('INVALID_THRESHOLDS', f'{metric}: inconsistent bounds')
        if not isinstance(self.telemetry_catalog, dict):
            _reject('INVALID_CATALOG', 'Telemetry catalog must be an object')
        for metric, row in self.telemetry_catalog.items():
            identifier(metric, 'telemetry ID')
            if not isinstance(row, dict) or set(row) - {'tier', 'hooks'} or row.get('tier') not in ('T1', 'T2', 'T3', 'CAL'):
                _reject('INVALID_CATALOG', f'{metric}: telemetry tier and hooks required')
            hooks = row.get('hooks', [])
            if not isinstance(hooks, list) or any(not isinstance(hook, str) or not hook for hook in hooks):
                _reject('INVALID_CATALOG', f'{metric}: hooks must be nonempty names')
            if row['tier'] == 'T3' and not hooks:
                _reject('INVALID_CATALOG', f'{metric}: T3 needs explicit hook specifications')

    def build(self, manager, task_id, request, arm_subjects, subjects, contract_ref=None, available_hooks=()):
        request = LoopTestRequest.from_dict(request.to_dict() if isinstance(request, LoopTestRequest) else request)
        # Revalidate snapshots at the boundary so later configuration mutation cannot relax policy.
        self._validate_config()
        if isinstance(available_hooks, (str, bytes, dict)):
            _reject('INVALID_HOOKS', 'Available hooks must be an iterable of nonempty names')
        try:
            available_hooks = tuple(available_hooks)
        except TypeError:
            _reject('INVALID_HOOKS', 'Available hooks must be an iterable of nonempty names')
        if any(not isinstance(hook, str) or not hook for hook in available_hooks):
            _reject('INVALID_HOOKS', 'Available hooks must be an iterable of nonempty names')
        available_hooks = frozenset(available_hooks)
        contract, digest = manager._contract(manager.store.get_task(task_id), (contract_ref or {}).get('id'))
        if contract.get('schema') != 'factory.contract/2' or contract_problems(contract):
            _reject('INVALID_CONTRACT', 'A valid pinned factory.contract/2 is required')
        if contract_ref is None or contract_ref.get('sha256') != digest:
            _reject('CONTRACT_PIN_MISMATCH', 'The requested contract digest differs from the task contract')
        declared_arms = {arm['id'] for arm in contract['arms']}
        if not isinstance(arm_subjects, dict) or not arm_subjects or set(arm_subjects) - declared_arms:
            _reject('INVALID_ARMS', 'Every selected arm must be declared by the pinned contract')
        if not any(arm['id'] in arm_subjects and arm['role'] in {'candidate', 'combined'} for arm in contract['arms']):
            _reject('INVALID_ARMS', 'A candidate arm is required')
        plan = self.agreed_plan
        policy = contract.get('extensions', {}).get(EXTENSION, {})
        if not isinstance(policy, dict):
            _reject('INVALID_CONTRACT_POLICY', 'The pinned control policy must be an object')
        for field in ('thresholds', 'phase_caps'):
            if not isinstance(policy.get(field, {}), dict):
                _reject('INVALID_CONTRACT_POLICY', f'The pinned control policy {field} must be an object')
        frozen = policy.get('thresholds', {})
        if canonical(plan['thresholds']) != canonical(frozen):
            _reject('THRESHOLD_MISMATCH', 'The agreed plan cannot alter pinned contract thresholds')
        if set(frozen) - set(contract['measurement']['metrics']):
            _reject('INVALID_THRESHOLDS', 'Thresholds name undeclared contract metrics')
        if request.purpose == 'acceptance_validation' and (not frozen or policy.get('thresholds_frozen') is not True):
            _reject('THRESHOLDS_NOT_FROZEN', 'Acceptance needs nonempty approved frozen thresholds')
        unknown = set(request.requested_tests) - set(self.catalog)
        if unknown:
            _reject('UNKNOWN_TEST', 'Only registered test IDs may be requested', test_ids=sorted(unknown))
        unknown = set(request.requested_telemetry) - set(self.telemetry_catalog)
        if unknown:
            _reject('UNKNOWN_TELEMETRY', 'Only registered telemetry IDs may be requested', metric_ids=sorted(unknown))
        mandatory = set(plan['smoke_tests'])
        for check in contract['correctness']['checks']:
            applies = set(arms_for(contract, check['applies_to'])) & set(arm_subjects)
            if not check.get('required', True) or not applies:
                continue
            matches = [key for key in plan['required_tests'] if self.catalog[key]['test'].get('check') == check['id']]
            covered = set().union(*(set(self.catalog[key]['test'].get('arms', [])) for key in matches))
            if not applies <= covered:
                _reject('MISSING_MANDATORY_GATE', f'Agreed plan omits required check {check["id"]} on {sorted(applies - covered)}')
            mandatory.update(matches)
        selected = mandatory | set(request.requested_tests)
        if request.purpose == 'acceptance_validation':
            selected.update(plan['required_tests'])
        expected = {}
        missing_hooks = set()
        for metric in sorted(request.requested_telemetry):
            spec = self.telemetry_catalog[metric]
            missing = sorted(set(spec.get('hooks', [])) - available_hooks) if spec['tier'] == 'T3' else []
            missing_hooks.update(missing)
            expected[metric] = dict(status='unavailable' if missing else 'ok', required_hooks=missing)
        if missing_hooks and request.t3_policy == 'require_diagnostic_build':
            _reject('NEEDS_DIAGNOSTIC_BUILD', 'Required T3 instrumentation is absent', required_hooks=sorted(missing_hooks))
        draft = manager.draft_task(task_id, arm_subjects, subjects, contract_id=contract_ref['id'],
                                   lab_task_id='control-' + hashlib.sha256(canonical(request.to_dict()).encode()).hexdigest()[:24],
                                   purpose=request.purpose)
        if draft['problems']:
            _reject('INVALID_LAB_TASK', '; '.join(draft['problems']))
        lab_task = deepcopy(draft['lab_task'])
        if self._prebuilt_screen or 'decode_screen' in policy:
            # draft_task already sealed this catalog against the task's immutable contract.
            sealed = lab_task.get('extensions', {}).get(EXTENSION, {})
            if (not self._prebuilt_screen or 'decode_screen' not in sealed or request.baseline_ref is not None or expected
                    or lab_task['tests'] != [self.catalog[key]['test'] for key in sorted(selected)]
                    or plan['phase_caps'] != sealed['phase_caps'] or plan['plan_version'] != sealed['plan_version']):
                _reject('INVALID_PLAN', 'Expected the registered decode screen and its pinned stock arm')
            if lab_task['constraints']['wall_clock_s'] > request.time_budget_s:
                _reject('TIME_BUDGET_EXCEEDED', 'Decode screen exceeds the request budget')
            return lab_task
        lab_task['tests'] = []
        passes = []
        for phase, pass_id in (('smoke', 'smoke'), ('benchmark', 'scored'), ('profile', 'profile')):
            ids = []
            for key in sorted(selected):
                if self.catalog[key]['phase'] != phase:
                    continue
                test = deepcopy(self.catalog[key]['test'])
                test['arms'] = [arm for arm in test.get('arms', []) if arm in arm_subjects]
                if not test['arms']:
                    _reject('INVALID_ARMS', f'{key}: no applicable test arm')
                if phase == 'benchmark' and request.purpose == 'acceptance_validation' and test.get('measure'):
                    roles = {arm['id']: arm['role'] for arm in contract['arms']}
                    base = [arm for arm in test['arms'] if roles[arm] == 'baseline']
                    candidate = [arm for arm in test['arms'] if roles[arm] in {'candidate', 'combined'}]
                    if len(base) != 1 or len(candidate) != 1:
                        _reject('PAIRED_BASELINE_REQUIRED', f'{key}: one baseline and one candidate arm required')
                    rounds = max(2, contract['measurement']['protocol']['repeats'], test.get('repeats', 1),
                                 test.get('compare', {}).get('rounds', 1))
                    test['compare'] = dict(test.get('compare', {}), base=base[0], candidate=candidate[0], rounds=rounds)
                    test['repeats'] = rounds
                lab_task['tests'].append(test)
                ids.append(key)
            if ids:
                passes.append(dict(id=pass_id, test_ids=ids, profiled=phase == 'profile'))
        caps = deepcopy(plan['phase_caps'])
        for phase, pass_id in (('benchmark_s', 'scored'), ('profile_s', 'profile')):
            if not any(row['id'] == pass_id for row in passes):
                caps[phase] = 0
            elif caps[phase] < 1:
                _reject('INVALID_BUDGET', f'{phase}: selected tests need a positive cap')
        total = sum(caps.values())
        maximum = min(request.time_budget_s, contract.get('limits', {}).get('wall_clock_s', request.time_budget_s))
        if total > maximum:
            _reject('TIME_BUDGET_EXCEEDED', f'Phase caps total {total}s exceeds the allowed {maximum}s')
        for key, cap in policy.get('phase_caps', {}).items():
            if key not in caps or type(cap) is not int or cap < 0 or caps[key] > cap:
                _reject('INVALID_BUDGET', f'{key}: phase cap exceeds the pinned contract policy')
        metadata = dict(schema='factory.lab-control-plan/1', plan_version=plan['plan_version'], purpose=request.purpose,
                        thresholds=deepcopy(frozen), phase_caps=caps, smoke_gate=dict(tests=plan['smoke_tests'][:], early_abort=True),
                        passes=passes, expected_telemetry=expected)
        metadata['plan_sha256'] = hashlib.sha256(canonical(metadata).encode()).hexdigest()
        lab_task.setdefault('extensions', {})[EXTENSION] = metadata
        lab_task.setdefault('deliverables', {})['files'] = [dict(name='control-evidence.json', media_type='application/json',
                                                               description='Control provenance, paired samples and three-state telemetry.')]
        lab_task['deliverables']['raw_samples'] = True
        lab_task['constraints']['wall_clock_s'] = total
        found = task_problems(lab_task, contract, digest)
        if found:
            _reject('INVALID_LAB_TASK', '; '.join(found))
        return lab_task
