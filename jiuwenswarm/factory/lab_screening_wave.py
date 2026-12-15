"""Prepare and run a three-stage Factory Lab screening campaign."""

import argparse
import hashlib
import json
import math
import re
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from statistics import median
from threading import Event, Lock

from . import contract_v2
from .contract import atomic_json
from .lab_mailbox import MailboxError
from .lab_manager import PAIRED_VERIFICATION_EXTENSION
from .lab_packaging import (PACKAGE_V2_SCHEMA, WAVE_COMPARISON_EXTENSION, build_v2_execution_package,
                            seal_lab_package_v2, validate_lab_package_v2)
from .lab_screening import BIT_EXACT, PERFORMANCE_METRICS, PERFORMANCE_STAGES, gate_policy, performance_panel
from .lab_stats import paired_bootstrap_ci, pareto_frontier
from .release import digest_of
from .store import FactoryError


STAGES = ('stage1', 'stage2a', 'stage2b')
TERMINAL = {'passed', 'rejected', 'failed', 'skipped'}
REQUEST_ID = re.compile(r'labreq-[a-f0-9]{16,64}')
SCREENING_ID = re.compile(r'screening-[a-f0-9]{64}')


def performance_packages(stage1, stock, panels, benchmark_sha256):
    """Seal performance packages from a pinned Stage 1 delivery and tokenized prompt panels."""
    verified = validate_lab_package_v2(stage1)
    contract = verified['contract']['document']
    fixture = contract.get('extensions', {}).get(PAIRED_VERIFICATION_EXTENSION)
    if verified['lab_profile'] != 'bluezone-sm89' or not isinstance(fixture, dict) or set(panels) != set(PERFORMANCE_STAGES):
        raise ValueError('Supply a Bluezone Stage 1 package and Stage 2A and 2B prompt panels')
    if (not isinstance(stock.get('id'), str) or stock['id'] == verified['arm']['id']
            or not re.fullmatch(r'[a-f0-9]{64}', stock.get('executable_sha256', ''))
            or not isinstance(stock.get('args'), list) or not isinstance(stock.get('env'), dict)):
        raise ValueError('Supply the pinned same-format stock arm ID, arguments, environment and executable SHA-256')
    policy = gate_policy(fixture)
    if fixture.get('baseline_image_id', f"sha256:{stock['executable_sha256']}") != f"sha256:{stock['executable_sha256']}":
        raise ValueError('The stock executable differs from Stage 1')
    result = {}
    for stage, (generated, repeats) in PERFORMANCE_STAGES.items():
        prompts = [row['prompt'] for row in panels[stage]]
        digest = digest_of(prompts)
        requests = [dict(id=f'{stage}-{index}', input=stage,
                         params=dict(prompt=row['prompt'], n_predict=generated, temperature=0, seed=42,
                                     stream=True, cache_prompt=False, ignore_eos=True),
                         expect=dict(rendered_prompt_tokens=row['tokens']))
                    for index, row in enumerate(panels[stage], start=1)]
        correctness = dict(equivalence='not_required', checks=[])
        if policy == BIT_EXACT:
            correctness.update(equivalence='bit_exact_tokens', reference={'arm': stock['id']})
        document = dict(schema='factory.contract/2', contract_id=f"{verified['contract']['id']}-{stage}", version=1,
                        title=f'Bluezone {stage} screening', purpose='Measure the candidate against same-format stock',
                        scope=dict(covers=['Paired performance panel'], excludes=['Model quality certification']),
                        target=contract['target'], subject=contract['subject'], execution=dict(by='lab_agent'),
                        arms=[dict(id=stock['id'], role='baseline', summary='Pinned same-format stock'),
                              dict(id=verified['arm']['id'], role='candidate', summary='Screened candidate')],
                        workload=dict(tool='llama-server', argv=stock['args'], requests=requests),
                        inputs={stage: dict(media_type='application/json', sha256=digest,
                                            size=len(json.dumps(prompts, ensure_ascii=False, separators=(',', ':')).encode()))},
                        correctness=correctness,
                        measurement=dict(primary='decode_tokens_per_second',
                                         metrics={name: dict(unit=unit, better='higher' if name.startswith('decode') else 'lower',
                                                             how='Measured on the same physical GPU with the pinned panel')
                                                  for name, unit in PERFORMANCE_METRICS.items()},
                                         protocol=dict(repeats=repeats, order='AB', discard_first_request=True,
                                                       cold_load='separate', confidence=dict(level=0.95, method='paired bootstrap'))))
        tests = [dict(id=stage, profiled=False, repeats=repeats,
                      workload=dict(ref=stage, sha256=digest),
                      benchmark=dict(ref='llama-server', sha256=benchmark_sha256))]
        performance_panel(document, tests, stage)
        contract_v2.validate(document)
        package = deepcopy(stage1)
        package['contract'] = dict(id=document['contract_id'], document=document, sha256=digest_of(document))
        task = package['lab_task']
        task['lab_task_id'] = f"{task['lab_task_id']}-{stage}"
        task['tests'] = tests
        task['arm']['env'][fixture['env_gate']] = '1'
        task.setdefault('extensions', {})[WAVE_COMPARISON_EXTENSION] = dict(
            baseline=stock, screening_stage=stage, gate_policy=policy)
        package = seal_lab_package_v2(package)
        validate_lab_package_v2(package)
        result[stage] = package
    return result


def _screened_out(candidates):
    rows = []
    for candidate in candidates.values():
        stage1, stage2a = (candidate['stages'][stage] for stage in ('stage1', 'stage2a'))
        if stage1['status'] == 'rejected' or stage2a['status'] == 'rejected':
            (slot, option), = [(slot, option) for slot, option in candidate['choices'].items() if option != 'stock']
            rejected = stage1 if stage1['status'] == 'rejected' else stage2a
            rows.append(dict(slot=slot, option=option, reason=rejected['reason'],
                             **candidate.get('screening_pins', {})))
    return sorted(rows, key=lambda row: (row['slot'], row['option']))


def _candidate_launch(record):
    arm = record['arm']
    return {'argv': arm.get('args') or [], 'env': arm.get('env') or {}}


def _ready(record):
    return (record and record.get('package_schema') == PACKAGE_V2_SCHEMA
            and record.get('target_profile') == 'bluezone-sm89'
            and all(record['stages'][name]['status'] == 'completed' for name in ('image_assembly', 'model_readiness'))
            and record.get('agent_request_id') and record.get('target_id'))


def _identity(record):
    assembly = record['assembly_receipt']
    return (record['candidate_id'], record['engine_id'], record['target_id'], record['role'],
            record['model']['pack_manifest_sha256'], assembly.get('builder_receipt_sha256'),
            assembly['executable']['sha256'])


def _check_compiled_receipt(row, record):
    if 'compiled_receipt' not in row:
        return
    receipt = row['compiled_receipt']
    if not isinstance(receipt, dict):
        raise ValueError('The handoff compiled receipt must identify the prepared Stage 1 build')
    assembly = record['assembly_receipt']
    build = {key: assembly.get(key) for key in ('archive_sha256', 'builder_receipt_sha256')}
    build.update(engine_id=record['engine_id'], binary_sha256=assembly['executable']['sha256'],
                 executable_sha256=assembly['executable']['sha256'])
    supplied = {key: receipt[key] for key in build.keys() & receipt.keys()}
    nested = {field: receipt[field].get('sha256') for field in ('compiled_engine', 'executable') if field in receipt}
    expected = {'compiled_engine': record['engine_id'], 'executable': assembly['executable']['sha256']}
    custody = {key: record.get(key) for key in ('candidate_id', 'task_id', 'request_id', 'package_id', 'run_id', 'node_id')}
    source = (record.get('build_receipt') or {}).get('document', {}).get('source')
    if (not (supplied or nested)
            or any(value is None or build[key] != value for key, value in supplied.items())
            or any(value is None or expected[key] != value for key, value in nested.items())
            or any(value is None or receipt[key] != value for key, value in custody.items() if key in receipt)
            or ('source' in receipt and receipt['source'] != source)):
        raise ValueError('Stage 1 compiled build differs from the receipt sealed for the handoff choice')


def _stage1(manifest, row, record):
    from deploy.lab_agent.activation_parity_prefix import _fixture

    choices = row['choices']
    contract = record['contract']['document']
    settings = (contract.get('extensions') or {}).get(PAIRED_VERIFICATION_EXTENSION) or {}
    if (settings.get('handoff_manifest') != manifest or settings.get('handoff_choices') != choices
            or settings.get('promote_warmed_on_smoke_pass') is True
            or WAVE_COMPARISON_EXTENSION in record.get('extensions', {})):
        raise ValueError('Stage 1 must run the fast gate for the exact sealed handoff choice')
    policy = gate_policy(settings, launch=_candidate_launch(record))
    _check_compiled_receipt(row, record)
    release = record['release']
    assembly = record['assembly_receipt']
    package = build_v2_execution_package(
        rec=record, release_doc=release['document'], release_digest=release['digest'],
        container_entrypoint=assembly['container_entrypoint'], image_digest=assembly['image_digest'],
    )
    _, _, requests = _fixture(package, native=True)
    if any(not 16 <= request['params']['n_predict'] <= 32 for request in requests):
        raise ValueError('Stage 1 must pin two quick 16–32 token gate prompts')
    pack = record['release']['document']['pack']
    model_digest = manifest['model_sha256']
    if not (model_digest == record['model']['pack_manifest_sha256']
            or model_digest in {member['sha256'] for member in pack['members']}):
        raise ValueError('Stage 1 model pack differs from the model pinned in the handoff')
    return policy, settings['env_gate'], settings.get('baseline_image_id'), requests


def _reserve_candidate_id(seen, candidate_id):
    # The operator profile and published deliveries both use this as a join key.
    if not isinstance(candidate_id, str) or not candidate_id.strip() or candidate_id in seen:
        raise ValueError('Screening candidate IDs must be non-empty and unique within a campaign')
    seen.add(candidate_id)


def _admit(manager, plan):
    manifest, deliveries = plan['handoff_manifest'], plan['deliveries']
    if (manifest.get('target_profile', 'bluezone-sm89') != 'bluezone-sm89'
            or manifest.get('schema') != 'factory.lab-handoff-manifest/1'):
        raise ValueError('A Bluezone Factory screening handoff is required')
    rows = [row for row in manifest['screening_plan']['tier1_main_effects'] if row['order'] == 1]
    choices = {digest_of(row['choices']): row for row in rows}
    if (not choices or len(rows) != len(choices) or len(deliveries) != len(choices)
            or any(sum(option != 'stock' for option in row['choices'].values()) != 1 for row in rows)):
        raise ValueError('Provide exactly one screening delivery per single-slot handoff choice')
    screen_prompts, held_prompts = set(), set()
    candidates, request_ids, panels, stock_pins = {}, set(), {}, set()
    candidate_ids = set()
    option_pins = {}
    for slot in manifest['slots']:
        for option in slot['options']:
            selection = (slot['name'], option['name'])
            pin = option.get('option_sha256')
            if selection in option_pins or (pin is not None and not re.fullmatch(r'[a-f0-9]{64}', pin)):
                raise ValueError('Invalid or duplicate sealed screening slot option')
            option_pins[selection] = pin
    for delivery in deliveries:
        key = digest_of(delivery['choices'])
        requests = delivery['requests']
        if key not in choices or key in candidates or set(requests) != set(STAGES):
            raise ValueError('Each single-slot choice requires exactly the three screening stage requests')
        if not option_pins.keys() >= delivery['choices'].items():
            raise ValueError('Screening choices must match the declared slots and options')
        records = {}
        for stage in STAGES:
            request_id = requests[stage]
            if not REQUEST_ID.fullmatch(request_id) or request_id in request_ids:
                raise ValueError('Every screening stage requires a distinct v2 delivery request ID')
            request_ids.add(request_id)
            record = manager.deliveries.get(request_id)
            if not _ready(record) or record['role'] != 'candidate':
                raise ValueError(f'{request_id} must be a prepared Bluezone candidate delivery')
            if record['stages']['runtime_evaluation']['status'] != 'pending':
                raise ValueError(f'{request_id} has already been dispatched')
            records[stage] = record
        initial = records['stage1']
        _reserve_candidate_id(candidate_ids, initial['candidate_id'])
        policy, env_gate, stage1_stock, probes = _stage1(manifest, choices[key], initial)
        screen_prompts.update(row['params']['prompt'].strip() for row in probes)
        initial_launch = _candidate_launch(initial)
        initial_launch['env'] = {**initial_launch['env'], env_gate: '1'}
        snapshots = {}
        for stage, record in records.items():
            if _identity(record) != _identity(initial):
                raise ValueError('Every stage must use the same sealed candidate, model pack and target')
            if stage == 'stage1':
                continue
            compared = record['extensions'].get(WAVE_COMPARISON_EXTENSION) or {}
            stock = compared.get('baseline') or {}
            sha = stock.get('executable_sha256')
            if (compared.get('screening_stage') != stage or compared.get('gate_policy') != policy
                    or not isinstance(sha, str) or not re.fullmatch(r'[a-f0-9]{64}', sha)
                    or (stage1_stock is not None and stage1_stock != f'sha256:{sha}')
                    or _candidate_launch(record) != initial_launch):
                raise ValueError('Performance stages must preserve the Stage 1 candidate launch and same-pack stock pin')
            stock_pins.add(digest_of(stock))
            panel = performance_panel(record['contract']['document'], record['tests'], stage)
            prompts = {row['params']['prompt'].strip() for row in panel}
            (screen_prompts if stage == 'stage2a' else held_prompts).update(prompts)
            panel_pin = digest_of([{'params': row['params'], 'expect': row['expect']} for row in panel])
            if panels.setdefault(stage, panel_pin) != panel_pin:
                raise ValueError('All candidates in a screening campaign must use the same panels')
            snapshots[stage] = {'stock_arm': stock['id'], 'candidate_arm': record['arm']['id'],
                                'test': record['tests'][0]['id'], 'requests': [row['id'] for row in panel],
                                'input_tokens': [row['expect']['rendered_prompt_tokens'] for row in panel]}
        assembly = initial['assembly_receipt']
        candidates[key] = {'choices': delivery['choices'], 'candidate_id': initial['candidate_id'],
                           'build': dict(engine_id=initial['engine_id'], executable_sha256=assembly['executable']['sha256'],
                                         builder_receipt_sha256=assembly.get('builder_receipt_sha256')),
                           'target_id': initial['target_id'],
                           'gate_policy': policy, 'panels': snapshots,
                           'stages': {stage: {'request_id': requests[stage], 'status': 'waiting'} for stage in STAGES}}
        selection, = (item for item in delivery['choices'].items() if item[1] != 'stock')
        if option_pin := option_pins.get(selection):
            candidates[key]['screening_pins'] = dict(
                option_sha256=option_pin, base_commit=manifest['base_commit'],
                pack_manifest_sha256=initial['model']['pack_manifest_sha256'], target_profile=initial['target_profile'],
            )
        if policy != BIT_EXACT:
            candidates[key]['quality_gate'] = 'pending_held_out_non_inferiority'
    if screen_prompts & held_prompts:
        raise ValueError('Held-out prompts overlap the screening or gate prompts')
    if len(stock_pins) != 1:
        raise ValueError('Screening candidates must share one pinned stock launch for the same model pack')
    pack_ids = {manager.deliveries.get(row['requests']['stage1'])['model']['pack_manifest_sha256'] for row in deliveries}
    if len(pack_ids) != 1:
        raise ValueError('Screen each model pack in its own campaign')
    from .lab_quality_run import pin_screening
    for candidate in candidates.values():
        if candidate['gate_policy'] != BIT_EXACT:
            record = manager.deliveries.get(candidate['stages']['stage2b']['request_id'])
            pin_screening(manager, candidate, record, screen_prompts | held_prompts)
    return candidates


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _measure(stage, panel, evidence):
    benchmark = evidence['live']['compiled_tests'][panel['test']]['arms']
    contexts = evidence['execution']['compiled_tests'][panel['test']]['arms']
    output, repeats = PERFORMANCE_STAGES[stage]
    arm_ids = (panel['stock_arm'], panel['candidate_arm'])
    observations = {}
    gpu_ids = set()
    for arm in arm_ids:
        result, context = benchmark[arm], contexts[arm]
        gpu = (context.get('native_gpu') or {}).get('device_uuid')
        if not isinstance(gpu, str) or not gpu.startswith('GPU-'):
            raise ValueError('Performance evidence is missing its physical GPU UUID')
        gpu_ids.add(gpu)
        peak = result['peak_memory']
        if (result.get('peak_memory_boundary') != 'nvidia_smi_sampled_process_vram'
                or len(peak) != 1 or not _positive(peak[0])):
            raise ValueError('Performance evidence lacks sampled process VRAM')
        by_prompt = []
        for rid, expected_tokens in zip(panel['requests'], panel['input_tokens'], strict=True):
            samples = result['requests'][rid]['completions']
            if (len(samples) != repeats or [row['repeat'] for row in samples] != list(range(1, repeats + 1))
                    or any(row.get('tokens_predicted') != output or row.get('tokens_evaluated') != expected_tokens
                           or not _positive(row.get('decode_tokens_per_second'))
                           or not _positive(row.get('client_ttft_ms')) for row in samples)):
                raise ValueError('Performance evidence lacks a complete matched prompt and repeat panel')
            by_prompt.append(samples)
        observations[arm] = by_prompt, peak[0]
    if len(gpu_ids) != 1:
        raise ValueError('The stock and candidate measurements must use the same physical GPU')
    stock, candidate = (observations[arm][0] for arm in arm_ids)
    rates = [list(median(row['decode_tokens_per_second'] for row in prompt) for prompt in series)
             for series in (stock, candidate)]
    return dict(paired_bootstrap_ci=paired_bootstrap_ci(*rates), useful_decode_tok_s=median(rates[1]),
                libraries_sha256=contexts[arm_ids[1]].get('libraries_sha256'),
                ttft_ms=median(row['client_ttft_ms'] for prompt in candidate for row in prompt),
                peak_memory_bytes=observations[arm_ids[1]][1], gpu_uuid=next(iter(gpu_ids)))


def _failed_token_parity(stage, panel, evidence):
    test = panel['test']
    arms = evidence['live']['compiled_tests'][test]['arms']
    stock, candidate = (arms[panel[arm]]['requests'] for arm in ('stock_arm', 'candidate_arm'))
    output, repeats = PERFORMANCE_STAGES[stage]
    mismatch = False
    for request in panel['requests']:
        parity = []
        for base, tuned in zip(stock[request]['completions'], candidate[request]['completions'], strict=True):
            tokens = [sample['token_ids'] for sample in (base, tuned)]
            if any(not isinstance(ids, list) or len(ids) != output
                   or any(type(token) is not int or token < 0 for token in ids) for ids in tokens):
                raise ValueError('Exact parity requires both complete token sequences')
            parity.append(int(tokens[0] == tokens[1]))
        if stock[request]['bit_exact_parity'] != [1] * repeats or candidate[request]['bit_exact_parity'] != parity:
            raise ValueError('Stage 2 parity summary differs from the measured token sequences')
        mismatch |= not all(parity)
    return mismatch


def _finish(stage, candidate, report):
    if not report['valid']:
        return {'status': 'failed', 'reason': 'invalid_lab_report'}
    evidence, body = report['evidence'], report['body']
    if stage == 'stage1':
        required = {'candidate_activation', 'candidate_opt_out'}
        if candidate['gate_policy'] == BIT_EXACT:
            required.add('greedy_token_parity')
        proofs = evidence.get('checks') or {}
        if evidence.get('gate_policy') != candidate['gate_policy'] or evidence.get('diagnostic'):
            return {'status': 'failed', 'reason': 'unverified_stage1_gate'}
        if any(proofs.get(check, {}).get('verdict') == 'fail' for check in required):
            return {'status': 'rejected', 'reason': 'stage1_gate_failed'}
        if (not all(proofs.get(check, {}).get('verdict') == 'pass' for check in required)
                or body.get('outcome') not in {'completed', 'partial'}
                or (candidate['gate_policy'] == BIT_EXACT and body.get('outcome') != 'completed')):
            return {'status': 'failed', 'reason': 'unverified_stage1_gate'}
        return {'status': 'passed'}
    parity_rejection = (stage == 'stage2a' and candidate['gate_policy'] == BIT_EXACT
                        and report['verdict'] == 'fail' and body.get('outcome') == 'failed'
                        and not body.get('not_run'))
    if report['verdict'] != 'pass' and not parity_rejection:
        return {'status': 'failed', 'reason': 'unverified_performance_report'}
    panel = candidate['panels'][stage]
    metrics = _measure(stage, panel, evidence)
    if parity_rejection:
        execution = evidence['execution']['compiled_tests'][panel['test']]
        if (execution.get('status') == 'observed' and execution.get('gate_policy') == BIT_EXACT
                and _failed_token_parity(stage, panel, evidence)):
            return {'status': 'rejected', 'reason': 'stage2a_token_parity_failed', **metrics}
        return {'status': 'failed', 'reason': 'unverified_performance_report'}
    if stage == 'stage2a' and metrics['paired_bootstrap_ci']['point_ratio'] <= 1:
        return {'status': 'rejected', 'reason': 'no_positive_main_effect', **metrics}
    return {'status': 'passed', **metrics}


def _publish_results(directory, state):
    """Keep a separate engineering view of Stage 2B, including unsuccessful quality verdicts."""
    directory.mkdir(parents=True, exist_ok=True)
    results, deliveries = [], []
    candidate_ids = set()
    for candidate in state['candidates'].values():
        _reserve_candidate_id(candidate_ids, candidate['candidate_id'])
        stage = candidate['stages']['stage2b']
        if stage['status'] != 'passed':
            continue
        cid = candidate['candidate_id']
        delivery = dict(combo_id=cid, choices=candidate['choices'], gate_policy=candidate['gate_policy'],
                        stage2b_report_sha256=stage['report_sha256'], compiled_receipt=dict(candidate['build']))
        row = dict(id=cid, decode_tok_s=stage['useful_decode_tok_s'],
                   vram_peak_mib=stage['peak_memory_bytes'] / 2**20, gpu=stage['gpu_uuid'],
                   target_profile='bluezone-sm89')
        if 'stage1' in candidate['stages']:
            row['stage1_ok'] = candidate['stages']['stage1']['status'] == 'passed'
        if candidate['gate_policy'] != BIT_EXACT:
            delivery['quality_gate'] = candidate['quality_gate']
            if 'quality_receipt' in candidate:
                delivery['compiled_receipt'].update(quality_identity=candidate['quality_identity'])
                delivery['quality_receipt_sha256'] = candidate['quality_receipt']['sha256']
                row['quality_receipt'] = candidate['quality_receipt']
        deliveries.append(dict(delivery, sha256=digest_of(delivery)))
        results.append(row)
    bundle = dict(schema='factory.screening-results/1', campaign_id=state['screening_id'],
                  handoff_sha256=state['handoff_sha256'], target_profile='bluezone-sm89', deliveries=deliveries)
    atomic_json(directory / 'wave-handoff.json', dict(bundle, sha256=digest_of(bundle)))
    atomic_json(directory / 'stage2b-leaderboard.json', dict(results=results))


class LabScreenings:
    """Persist campaigns and resume idempotent dispatch after a Manager restart."""

    def __init__(self, manager, directory):
        self.manager = manager
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self._lock = Lock()
        self._owners = {}
        self._quality_workers = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lab-quality')
        self._quality_jobs = {}
        self._stopping = Event()
        self._dispatch_lock = Lock()
        for path in self.directory.glob('screening-*.json'):
            state = self.get(path.stem)
            for candidate in state['candidates'].values():
                for stage in candidate['stages'].values():
                    self._owners[stage['request_id']] = state['screening_id']

    def close(self):
        """Stop dispatch and leave unfinished work in the persisted screening for recovery."""
        with self._dispatch_lock:
            self._stopping.set()
        self._quality_workers.shutdown(wait=True, cancel_futures=True)

    def get(self, screening_id):
        if not SCREENING_ID.fullmatch(screening_id):
            raise ValueError('Invalid screening ID')
        path = self.directory / f'{screening_id}.json'
        return json.loads(path.read_bytes()) if path.is_file() else None

    def owner(self, request_id):
        with self._lock:
            return self._owners.get(request_id)

    def register(self, plan):
        if not isinstance(plan, dict) or set(plan) != {'handoff_manifest', 'deliveries'}:
            raise ValueError('Submit the sealed screening handoff and its candidate deliveries')
        screening_id = 'screening-' + digest_of(plan)
        with self._lock:
            if existing := self.get(screening_id):
                return existing
            try:
                candidates = _admit(self.manager, plan)
            except (AttributeError, KeyError, TypeError) as exc:
                raise ValueError('Malformed screening handoff or delivery plan') from exc
            requests = {row['request_id'] for candidate in candidates.values() for row in candidate['stages'].values()}
            if requests & self._owners.keys():
                raise ValueError('A delivery is already owned by a different screening campaign')
            state = dict(schema='factory.lab-screening/1', screening_id=screening_id, state='registered',
                         handoff_sha256=plan['handoff_manifest']['manifest_sha256'], candidates=candidates,
                         finalists=None, matrix_applicability=plan['handoff_manifest'].get('matrix_applicability', {}))
            self._save(state)
            self._owners.update(dict.fromkeys(requests, screening_id))
            return state

    def _save(self, state):
        atomic_json(self.directory / f"{state['screening_id']}.json", state)

    def _advance(self, state, candidate, stage):
        entry = candidate['stages'][stage]
        if entry['status'] in TERMINAL:
            return
        rid = entry['request_id']
        try:
            if entry['status'] == 'waiting':
                self.manager.dispatch_v2_delivery(rid, screening_id=state['screening_id'])
                entry.update(status='queued')
                entry.pop('retry_error', None)
                self._save(state)
                return
            report = self.manager.screening_report(rid, stage)
            if report['state'] in {'cancelled', 'failed', 'rejected'}:
                entry.update(status='failed', reason=f"lab_request_{report['state']}")
            elif report['state'] == 'reported':
                try:
                    entry.update(_finish(stage, candidate, report), report_sha256=report['report_sha256'])
                except (KeyError, TypeError, ValueError) as exc:
                    entry.update(status='failed', reason='invalid_screening_evidence', detail=str(exc),
                                 report_sha256=report['report_sha256'])
            entry.pop('retry_error', None)
        except (MailboxError, OSError, RuntimeError) as exc:
            entry['retry_error'] = str(exc)
        except (FactoryError, ValueError) as exc:
            entry.pop('retry_error', None)
            entry.update(status='failed', reason='screening_delivery_invalid', detail=str(exc))

    def _quality(self, state, candidate):
        """Return True while the host worker is busy. Keep performance and quality independent."""
        from .lab_quality_run import run_screening

        stage = candidate['stages']['stage2b']
        if (candidate['gate_policy'] == BIT_EXACT or stage['status'] != 'passed'
                or candidate.get('quality_gate') in {'pass', 'fail', 'inconclusive'}):
            return False
        if 'quality_profile_sha256' not in candidate:
            candidate.update(quality_gate='inconclusive', quality_reason='no_pinned_quality_profile')
            return False
        key = stage['request_id']
        with self._dispatch_lock:
            if self._stopping.is_set():
                return True
            if key not in self._quality_jobs:
                self._quality_jobs[key] = self._quality_workers.submit(
                    run_screening, self.manager, state['screening_id'], deepcopy(candidate), stop=self._stopping)
                candidate['quality_gate'] = 'running'
                return True
        job = self._quality_jobs[key]
        if self._stopping.is_set() or not job.done():
            return True
        del self._quality_jobs[key]
        try:
            candidate.update(job.result())
            candidate.pop('quality_reason', None)
        except Exception as exc:
            if self._stopping.is_set():
                return True
            # Prevent a failed external scorer from stopping the Manager's other screenings.
            if isinstance(exc, RuntimeError) and 'Bluezone GPU is already reserved' in str(exc):
                candidate.update(quality_gate='waiting', quality_reason='gpu_reserved')
                return True
            candidate.update(quality_gate='inconclusive', quality_reason='quality_run_failed',
                             quality_error=type(exc).__name__)
        return False

    def _step(self, state):
        if state['state'] in {'completed', 'completed_with_errors'}:
            return
        state.setdefault('started_at', datetime.now(timezone.utc).isoformat())
        state['state'] = 'running'
        self._save(state)
        for candidate in state['candidates'].values():
            stages = candidate['stages']
            self._advance(state, candidate, 'stage1')
            if stages['stage1']['status'] == 'passed':
                self._advance(state, candidate, 'stage2a')
            elif stages['stage1']['status'] in TERMINAL:
                stages['stage2a']['status'] = 'skipped'
        candidates = state['candidates']
        if state['finalists'] is None and all(row['stages']['stage2a']['status'] in TERMINAL for row in candidates.values()):
            eligible = [dict(row['stages']['stage2a'], key=key) for key, row in candidates.items()
                        if row['stages']['stage2a']['status'] == 'passed']
            ranked = sorted(pareto_frontier(eligible), key=lambda item: (
                -item['useful_decode_tok_s'], item['ttft_ms'], item['peak_memory_bytes'], item['key']))
            state['finalists'] = [item['key'] for item in ranked[:3]]
            state['screened_out'] = _screened_out(candidates)
            seconds = (datetime.now(timezone.utc) - datetime.fromisoformat(state['started_at'])).total_seconds()
            complete = all(row['stages']['stage1']['status'] != 'failed' and
                           row['stages']['stage2a']['status'] != 'failed' for row in candidates.values())
            state['screening_timing'] = dict(seconds=seconds, single_slot_candidates=len(candidates),
                                            complete=complete, meets_target=complete and 10 <= len(candidates) <= 15
                                            and 0 <= seconds < 1800)
            self._save(state)
        if state['finalists'] is not None:
            self._advance_finalists(state)
        self._save(state)

    def _advance_finalists(self, state):
        """Collect Stage 2B and start or recover the quality runs for eligible finalists."""
        candidates = state['candidates']
        for key, candidate in candidates.items():
            if key in state['finalists']:
                self._advance(state, candidate, 'stage2b')
            else:
                candidate['stages']['stage2b']['status'] = 'skipped'
        if all(row['stages']['stage2b']['status'] in TERMINAL for row in candidates.values()):
            pending = [self._quality(state, row) for row in candidates.values()]
            if not any(pending):
                failed = any(entry['status'] == 'failed' for row in candidates.values()
                             for entry in row['stages'].values())
                failed |= any(row.get('quality_reason') == 'quality_run_failed' for row in candidates.values())
                state['state'] = 'completed_with_errors' if failed else 'completed'
                if any(row['gate_policy'] != BIT_EXACT for row in candidates.values()):
                    _publish_results(self.directory / state['screening_id'], state)

    def tick(self):
        for path in sorted(self.directory.glob('screening-*.json')):
            if self._stopping.is_set():
                return
            self._step(self.get(path.stem))


def main():
    parser = argparse.ArgumentParser(description='Seal Stage 2 Lab packages for one prepared Stage 1 delivery.')
    parser.add_argument('stage1', type=Path, help='sealed Stage 1 factory.lab-package/2 JSON')
    parser.add_argument('stock', type=Path, help='same-format stock launch JSON')
    parser.add_argument('panels', type=Path, help='JSON prompt panels with Granite tokenizer counts')
    parser.add_argument('--runner', type=Path, required=True, help='deployed spark_command_adapter.py')
    parser.add_argument('--out', type=Path, required=True)
    args = parser.parse_args()
    try:
        runner_sha256 = hashlib.sha256(args.runner.read_bytes()).hexdigest()
        documents = [json.loads(path.read_bytes()) for path in (args.stage1, args.stock, args.panels)]
        packages = performance_packages(*documents, runner_sha256)
        for stage, package in packages.items():
            path = args.out / f"{package['package_id']}-{stage}.json"
            if path.exists() and json.loads(path.read_bytes()) != package:
                raise ValueError(f'Existing file has conflicting bytes: {path}')
            atomic_json(path, package)
            print(path)
    except (KeyError, TypeError, ValueError, OSError) as exc:
        parser.exit(2, f'{exc}\n')


if __name__ == '__main__':
    main()
