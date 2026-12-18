"""Seeded negative-control and semantic verification tests for Contract IR C3/C4 hardening."""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_DIR = REPO_ROOT / 'system-ontology'
COMPILER_CLI = ONTO_DIR / 'compiler' / 'intent_compile.py'
SCRIPTS_DIR = ONTO_DIR / 'compiler' / 'scripts'
CHECK_CORE = SCRIPTS_DIR / 'check_core.py'
FIXTURES_DIR = REPO_ROOT / 'tests' / 'factory' / 'fixtures'
BLUEZONE_DECISION = FIXTURES_DIR / 'bluezone-source-only.decision.yaml'

BLUEZONE_TARGET = 'bluezone-sm89'
MIMO_TARGET = 'spec/mimo-mxfp4-on-dgx-spark/target'
QWEN_TARGET = 'spec/qwen-flash-on-pc/target'
PINNED_REPO = 'https://github.com/ggml-org/llama.cpp'
PINNED_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import assemble_core as asm  # noqa: E402

_CLI_ENV = {
    **os.environ,
    'PYTHONDONTWRITEBYTECODE': '1',
    'PYTHONIOENCODING': 'utf-8',
    'PYTHONUTF8': '1',
}


def _run_py(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-B', *args],
        cwd=str(REPO_ROOT),
        env=_CLI_ENV,
        capture_output=True,
        text=True,
        encoding='utf-8',
        timeout=120,
        check=False,
    )


def _run_check_core(req_path: Path, contract_path: Path, out_check: Path) -> subprocess.CompletedProcess[str]:
    return _run_py(
        str(CHECK_CORE),
        '--request', str(req_path),
        '--contract', str(contract_path),
        '--ontology', str(ONTO_DIR),
        '--out-check', str(out_check),
    )


def _load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _dump_yaml(path: Path, data: Any) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True), encoding='utf-8', newline='\n')


def _bluezone_decision(request_id: str, *, delivery: Any = ...) -> dict[str, Any]:
    dec = copy.deepcopy(_load_yaml(BLUEZONE_DECISION))
    dec['request_id'] = request_id
    # Use pinned revision inventory (9048bad8) by removing stale-revision N-desc dependency.
    dec['obligations'] = [o for o in dec['obligations'] if o['id'] != 'O1']
    for ob in dec['obligations']:
        if 'depends_on' in ob:
            deps = [d for d in ob['depends_on'] if d not in {'O1', 'N-desc'}]
            if deps:
                ob['depends_on'] = deps
            else:
                ob.pop('depends_on', None)
    if delivery is not ...:
        dec['delivery'] = delivery
    return dec


def _ground_bluezone(work: Path, req_id: str, *extra_flags: str) -> Path:
    proc = _run_py(
        str(COMPILER_CLI), 'ground',
        '--target', BLUEZONE_TARGET,
        '--text', 'Optimize Granite-4.0-H-Tiny Q2_K decode throughput on bluezone-sm89 while keeping f16 KV and 16376 MiB VRAM cap.',
        '--id', req_id,
        '--repo', PINNED_REPO,
        '--revision', PINNED_REV,
        *extra_flags,
        '--out-dir', str(work),
    )
    assert proc.returncode == 0, f'ground failed:\n{proc.stdout}\n{proc.stderr}'
    return work


def _mimo_improve_decision(request_id: str, *, mem_rule: str = 'Peak charged memory is at most 108 GiB.',
                           mem_against: str | None = None,
                           ctx_rule: str = 'The engine supports at least 4096 tokens of context.',
                           ctx_against: str | None = None) -> dict[str, Any]:
    o7_bound: dict[str, Any] = {'relation': 'at_most', 'basis': 'absolute', 'quantity': 'memory_budget'}
    if mem_against is not None:
        o7_bound['against'] = mem_against
    o8_bound: dict[str, Any] = {'relation': 'at_least', 'basis': 'absolute', 'quantity': 'context_length'}
    if ctx_against is not None:
        o8_bound['against'] = ctx_against
    return {
        'schema': 'intent.decision/1',
        'request_id': request_id,
        'objective': {
            'kind': 'improve',
            'in_target_terms': {
                'requirements': ['c-decode'],
                'aims_at': 'c-decode',
                'relation': 'above_ref',
            },
            'because': ['M1'],
        },
        'scope': {'parts': []},
        'arms': {
            'list': [
                {'id': 'reference', 'settings': 'Unchanged engine at pinned revision with greedy sampling.'},
                {'id': 'changed', 'settings': 'Improved engine on identical workload and greedy sampling.'},
            ],
            'held_equal': ['Identical model weights, workload prompts, and hardware environment.'],
        },
        'not_observed': [
            {'requirement': 'c-ttft', 'because': 'Scoped out for focused bound verification.'},
            {'requirement': 'c-peak', 'because': 'Scoped out for focused bound verification.'},
        ],
        'obligations': [
            {
                'id': 'O1', 'form': 'provide',
                'statement': 'Declare changed engine node types.',
                'from': {'origin': 'kind', 'item': 'DECLARE'},
                'deliverable': {'kind': 'description'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Description names every changed component.', 'instrument': 'ontology validator'},
            },
            {
                'id': 'O2', 'form': 'provide',
                'statement': 'Provide source change against pinned revision.',
                'from': {'origin': 'kind', 'item': 'IMPLEMENT'},
                'deliverable': {'kind': 'source_change'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Source patch applies cleanly.', 'instrument': 'git apply'},
                'depends_on': ['O1'],
            },
            {
                'id': 'O3', 'form': 'provide',
                'statement': 'Build changed engine for target machine.',
                'from': {'origin': 'kind', 'item': 'BUILD'},
                'deliverable': {'kind': 'build'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Build succeeds and records digest.', 'instrument': 'build toolchain'},
                'depends_on': ['O2'],
            },
            {
                'id': 'O4', 'form': 'provide',
                'statement': 'Provide comparable per-arm evidence covering c-decode, c-mem, and c-context.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-decode', 'c-mem', 'c-context']},
                'arms': ['reference', 'changed'],
                'judged_by': 'inspection',
                'verdict': {'rule': 'Evidence records resolved settings and metrics.', 'instrument': 'evidence validator'},
                'depends_on': ['O3'],
            },
            {
                'id': 'O5', 'form': 'bound',
                'statement': 'Increase c-decode rate over reference.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-decode', 'as': 'aim'},
                'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'decode_rate', 'against': 'reference'},
                'observe': 'c-decode tokens per second across reference and changed arms',
                'arms': ['reference', 'changed'],
                'judged_by': 'measurement',
                'verdict': {'rule': 'Changed decode rate exceeds reference beyond repeat spread.', 'instrument': 'decode timer'},
                'depends_on': ['O4', 'N-baseline'],
            },
            {
                'id': 'O6', 'form': 'bound',
                'statement': 'Keep changed engine within target memory budget.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'guard'},
                'bound': o7_bound,
                'observe': 'peak cgroup memory for c-mem',
                'arms': ['changed'],
                'judged_by': 'measurement',
                'verdict': {'rule': mem_rule, 'instrument': 'cgroup memory monitor'},
                'depends_on': ['O4'],
            },
            {
                'id': 'O7', 'form': 'bound',
                'statement': 'Support target context length.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-context', 'as': 'guard'},
                'bound': o8_bound,
                'observe': 'supported context length for c-context',
                'arms': ['changed'],
                'judged_by': 'measurement',
                'verdict': {'rule': ctx_rule, 'instrument': 'context completion runner'},
                'depends_on': ['O4'],
            },
            {
                'id': 'O8', 'form': 'invariant',
                'statement': 'Preserve bit-exact greedy output tokens against reference.',
                'from': {'origin': 'output_level'},
                'level': 'bit_exact',
                'observe': 'greedy tokens across reference and changed arms',
                'arms': ['reference', 'changed'],
                'judged_by': 'comparison',
                'verdict': {'rule': 'Changed tokens match reference bit for bit.', 'instrument': 'token comparator'},
                'depends_on': ['O4', 'N-baseline'],
            },
        ],
    }


def _qwen_improve_decision(request_id: str, *, mem_against: str = '12 GB',
                           mem_rule: str = 'Peak GPU memory is at most 12 GB.') -> dict[str, Any]:
    return {
        'schema': 'intent.decision/1',
        'request_id': request_id,
        'objective': {
            'kind': 'improve',
            'in_target_terms': {
                'requirements': ['c-mem'],
                'aims_at': 'c-mem',
                'relation': 'at_most',
            },
            'because': ['M1'],
        },
        'scope': {'parts': []},
        'arms': {
            'list': [
                {'id': 'reference', 'settings': 'Unchanged engine at pinned revision with greedy sampling.'},
                {'id': 'changed', 'settings': 'Improved engine on identical workload and greedy sampling.'},
            ],
            'held_equal': ['Identical checkpoint, prompts, and 12 GB GPU hardware.'],
        },
        'obligations': [
            {
                'id': 'O1', 'form': 'provide',
                'statement': 'Declare changed engine node types.',
                'from': {'origin': 'kind', 'item': 'DECLARE'},
                'deliverable': {'kind': 'description'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Description names every changed component.', 'instrument': 'ontology validator'},
            },
            {
                'id': 'O2', 'form': 'provide',
                'statement': 'Provide source change against pinned revision.',
                'from': {'origin': 'kind', 'item': 'IMPLEMENT'},
                'deliverable': {'kind': 'source_change'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Source patch applies cleanly.', 'instrument': 'git apply'},
                'depends_on': ['O1'],
            },
            {
                'id': 'O3', 'form': 'provide',
                'statement': 'Build changed engine for target machine.',
                'from': {'origin': 'kind', 'item': 'BUILD'},
                'deliverable': {'kind': 'build'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Build succeeds and records digest.', 'instrument': 'build toolchain'},
                'depends_on': ['O2'],
            },
            {
                'id': 'O4', 'form': 'provide',
                'statement': 'Provide per-arm evidence covering c-mem and c-equiv.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-mem', 'c-equiv']},
                'arms': ['reference', 'changed'],
                'judged_by': 'inspection',
                'verdict': {'rule': 'Evidence records resolved settings and metrics.', 'instrument': 'evidence validator'},
                'depends_on': ['O3'],
            },
            {
                'id': 'O5', 'form': 'bound',
                'statement': 'Keep GPU allocator memory within the target c-mem budget.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'aim'},
                'bound': {'relation': 'at_most', 'basis': 'absolute', 'quantity': 'memory_budget', 'against': mem_against},
                'observe': 'peak GPU allocator memory c-mem on changed arm',
                'arms': ['changed'],
                'judged_by': 'measurement',
                'verdict': {'rule': mem_rule, 'instrument': 'GPU allocator memory probe'},
                'depends_on': ['O4'],
            },
            {
                'id': 'O6', 'form': 'bound',
                'statement': 'Preserve behavioral equivalence c-equiv under placement changes.',
                'from': {'origin': 'target_requirement', 'requirement': 'c-equiv', 'as': 'guard'},
                'bound': {'relation': 'holds', 'basis': 'absolute'},
                'observe': 'c-equiv output equivalence across reference and changed arms',
                'arms': ['reference', 'changed'],
                'judged_by': 'comparison',
                'verdict': {'rule': 'Greedy output matches reference under weight placement changes.', 'instrument': 'output comparator'},
                'depends_on': ['O4', 'N-baseline'],
            },
            {
                'id': 'O7', 'form': 'invariant',
                'statement': 'Output equivalence stays within target allowed transformations.',
                'from': {'origin': 'output_level'},
                'observe': 'output equivalence across reference and changed arms',
                'arms': ['reference', 'changed'],
                'judged_by': 'comparison',
                'verdict': {'rule': 'Output stays within approximate equivalence floor.', 'instrument': 'output comparator'},
                'depends_on': ['O4', 'N-baseline'],
            },
        ],
    }


# ---------------------------------------------------------------------------
# C3 — Delivery Pinning & Cross-Check (assemble_core + check_core)
# ---------------------------------------------------------------------------

def test_c3_decision_cannot_overwrite_pinned_delivery_17_to_1(tmp_path: Path):
    """C3 seeded negative control: mutating decision.yaml delivery 17 -> 1 MUST fail [DELIVERY]."""
    work = _ground_bluezone(
        tmp_path / 'c3_17_to_1', 'bz-c3-17',
        '--delivery-count', '17', '--delivery-mode', 'source_only', '--dimension-shape', '5x1x4',
    )
    req = json.loads((work / 'request.json').read_text(encoding='utf-8'))
    assert req['delivery'] == {'min_deliveries': 17, 'max_deliveries': 17, 'distinct': True, 'mode': 'source_only'}

    mutated_dec = _bluezone_decision(
        'bz-c3-17',
        delivery={'min_deliveries': 1, 'max_deliveries': 1, 'distinct': True, 'mode': 'source_only'},
    )
    _dump_yaml(work / 'decision.yaml', mutated_dec)

    ok, errs = asm.assemble_contract(
        ONTO_DIR, BLUEZONE_TARGET, work / 'request.json', work / 'decision.yaml', work / 'contract.yaml'
    )
    assert not ok, f'assemble_contract silently overwrote pinned 17->1 delivery: {errs}'
    assert any('[DELIVERY]' in e for e in errs), errs
    assert not (work / 'contract.yaml').exists()

    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    combined = (ver.stdout or '') + '\n' + (ver.stderr or '')
    assert ver.returncode != 0, f'verify unexpectedly passed 17->1 mutation:\n{combined}'
    assert '[DELIVERY]' in combined, combined


@pytest.mark.parametrize(
    'bad_delivery',
    [
        {'min_deliveries': 1, 'max_deliveries': 17, 'mode': 'source_only', 'distinct': True},
        {'min_deliveries': 17, 'max_deliveries': 20, 'mode': 'source_only', 'distinct': True},
        {'min_deliveries': 17, 'max_deliveries': 17, 'mode': 'built', 'distinct': True},
        {'min_deliveries': 17, 'max_deliveries': 17, 'mode': 'source_only', 'distinct': False},
        {'min_deliveries': 1},
        {'max_deliveries': 1},
        {'mode': 'built'},
    ],
    ids=[
        'relax-min-17-to-1', 'relax-max-17-to-20', 'flip-mode-built',
        'weaken-distinct-false', 'partial-min-1', 'partial-max-1', 'partial-mode-built',
    ],
)
def test_c3_decision_cannot_weaken_or_flip_individual_delivery_pins(tmp_path: Path, bad_delivery: dict[str, Any]):
    work = _ground_bluezone(
        tmp_path / 'c3_relax', 'bz-c3-relax',
        '--delivery-count', '17', '--delivery-mode', 'source_only', '--dimension-shape', '5x1x4',
    )
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c3-relax', delivery=bad_delivery))

    ok, errs = asm.assemble_contract(
        ONTO_DIR, BLUEZONE_TARGET, work / 'request.json', work / 'decision.yaml', work / 'contract.yaml'
    )
    assert not ok, f'assemble_contract accepted weakened delivery {bad_delivery!r}: {errs}'
    assert any('[DELIVERY]' in e for e in errs), errs


@pytest.mark.parametrize(
    'mutation_name,mutator',
    [
        ('17-to-1', lambda c: c['delivery'].update(min_deliveries=1, max_deliveries=1)),
        ('relax-min', lambda c: c['delivery'].update(min_deliveries=1)),
        ('relax-max', lambda c: c['delivery'].update(max_deliveries=18)),
        ('flip-mode', lambda c: c['delivery'].update(mode='built')),
        ('weaken-distinct', lambda c: c['delivery'].update(distinct=False)),
        ('drop-mode', lambda c: c['delivery'].pop('mode')),
        ('drop-min', lambda c: c['delivery'].pop('min_deliveries')),
        ('drop-max', lambda c: c['delivery'].pop('max_deliveries')),
        ('drop-delivery-block', lambda c: c.pop('delivery')),
    ],
)
def test_c3_check_core_rejects_directly_tampered_contract_delivery(tmp_path: Path, mutation_name: str, mutator):
    work = _ground_bluezone(
        tmp_path / f'c3_tamper_{mutation_name}', 'bz-c3-tamper',
        '--delivery-count', '17', '--delivery-mode', 'source_only', '--dimension-shape', '5x1x4',
    )
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c3-tamper'))
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0 and '0 findings' in ver.stdout, ver.stdout + ver.stderr

    contract = _load_yaml(work / 'contract.yaml')
    mutator(contract)
    tampered = work / 'tampered.yaml'
    _dump_yaml(tampered, contract)

    chk = _run_check_core(work / 'request.json', tampered, work / 'tampered.check.txt')
    assert chk.returncode != 0, f'check_core accepted {mutation_name}:\n{chk.stdout}'
    assert '[DELIVERY]' in chk.stdout, chk.stdout


def test_c3_check_core_enforces_compile_options_and_grounding_only_delivery_pins(tmp_path: Path):
    work = _ground_bluezone(
        tmp_path / 'c3_sources', 'bz-c3-src',
        '--delivery-count', '17', '--delivery-mode', 'source_only', '--dimension-shape', '5x1x4',
    )
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c3-src'))
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0, ver.stdout + ver.stderr

    base_req = json.loads((work / 'request.json').read_text(encoding='utf-8'))
    for label, make_req in (
        (
            'grounding-only',
            lambda r: {k: v for k, v in r.items() if k != 'delivery'},
        ),
        (
            'compile-options-only',
            lambda r: {
                **{k: v for k, v in r.items() if k != 'delivery'},
                'grounding': {k: v for k, v in r['grounding'].items() if k != 'delivery'},
                'compile_options': {'delivery_count': 17, 'delivery_mode': 'source_only'},
            },
        ),
    ):
        sub = tmp_path / f'c3_{label}'
        sub.mkdir()
        req_p = sub / 'request.json'
        req_p.write_text(json.dumps(make_req(copy.deepcopy(base_req)), indent=2) + '\n', encoding='utf-8')
        dec_p = sub / 'decision.yaml'
        _dump_yaml(dec_p, _bluezone_decision('bz-c3-src'))
        con_p = sub / 'contract.yaml'
        ok, msg = asm.assemble_contract(ONTO_DIR, BLUEZONE_TARGET, req_p, dec_p, con_p)
        assert ok, (label, msg)

        tampered = _load_yaml(con_p)
        tampered['delivery']['min_deliveries'] = 1
        tampered['delivery']['max_deliveries'] = 1
        _dump_yaml(con_p, tampered)

        chk = _run_check_core(req_p, con_p, sub / 'check.txt')
        assert chk.returncode != 0 and '[DELIVERY]' in chk.stdout, (label, chk.stdout)


def test_c3_valid_delivery_range_narrowing_and_pin_inheritance_passes(tmp_path: Path):
    work = _ground_bluezone(
        tmp_path / 'c3_narrow', 'bz-c3-narrow',
        '--min-deliveries', '1', '--max-deliveries', '64',
        '--delivery-mode', 'source_only', '--dimension-shape', '4x4x4',
    )
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c3-narrow', delivery={'min_deliveries': 4, 'max_deliveries': 16}))

    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0 and '0 findings' in ver.stdout, ver.stdout + ver.stderr

    contract = _load_yaml(work / 'contract.yaml')
    assert contract['delivery'] == {'min_deliveries': 4, 'max_deliveries': 16, 'mode': 'source_only'}

    # Widening above pinned max_deliveries=64 still fails [DELIVERY].
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c3-narrow', delivery={'min_deliveries': 4, 'max_deliveries': 65}))
    ver_bad = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver_bad.returncode != 0 and '[DELIVERY]' in (ver_bad.stdout + ver_bad.stderr)


# ---------------------------------------------------------------------------
# C4 — Target Requirement Observed State & Absolute Bound Limit/Unit Verification
# ---------------------------------------------------------------------------

def test_c4_tampered_observed_state_and_status_rejected_as_source(tmp_path: Path):
    """C4 seeded negative control: mutating measurement.observed[rid].state (16376->524288 or MiB->GiB) MUST fail [SOURCE]."""
    work = _ground_bluezone(
        tmp_path / 'c4_obs', 'bz-c4-obs',
        '--delivery-count', '1', '--delivery-mode', 'source_only',
    )
    _dump_yaml(work / 'decision.yaml', _bluezone_decision('bz-c4-obs'))
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0 and '0 findings' in ver.stdout, ver.stdout + ver.stderr
    base = _load_yaml(work / 'contract.yaml')
    assert base['measurement']['observed']['c-mem']['state'] == {'value': 16376, 'unit': 'MiB'}

    for label, mutate in (
        ('value-524288', lambda c: c['measurement']['observed']['c-mem']['state'].update(value=524288)),
        ('unit-gib', lambda c: c['measurement']['observed']['c-mem']['state'].update(unit='GiB')),
        ('unit-tokens', lambda c: c['measurement']['observed']['c-mem']['state'].update(unit='tokens')),
        ('drop-state', lambda c: c['measurement']['observed']['c-mem'].pop('state')),
        ('mutate-status', lambda c: c['measurement']['observed']['c-mem'].update(status='proposed')),
    ):
        doc = copy.deepcopy(base)
        mutate(doc)
        p = work / f'tamper_{label}.yaml'
        _dump_yaml(p, doc)
        chk = _run_check_core(work / 'request.json', p, work / f'tamper_{label}.check.txt')
        assert chk.returncode != 0, f'check_core accepted observed mutation {label}:\n{chk.stdout}'
        assert '[SOURCE]' in chk.stdout and '/measurement/observed/c-mem/' in chk.stdout, (label, chk.stdout)


@pytest.mark.parametrize(
    'case_id,mutator',
    [
        (
            'both-524288-mib',
            lambda d: (
                next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='524288 MiB per GPU'),
                next(o for o in d['obligations'] if o['id'] == 'O7')['verdict'].update(
                    rule='The per-device high-water mark is at most 524288 MiB.'
                ),
            ),
        ),
        (
            'against-only-524288-mib',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='524288 MiB per GPU'),
        ),
        (
            'rule-only-524288-mib',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['verdict'].update(
                rule='The per-device high-water mark is at most 524288 MiB.'
            ),
        ),
        (
            'statement-only-524288-mib',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7').update(
                statement='Stay within 524288 MiB per GPU.'
            ),
        ),
        (
            'against-wrong-scale-gib',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='16376 GiB per GPU'),
        ),
        (
            'against-wrong-dim-tokens',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='16376 tokens'),
        ),
        (
            'against-wrong-dim-ms',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='16376 ms'),
        ),
        (
            'rule-wrong-dim-ms',
            lambda d: (
                next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].pop('against', None),
                next(o for o in d['obligations'] if o['id'] == 'O7')['verdict'].update(
                    rule='The per-device high-water mark is at most 16376 ms.'
                ),
            ),
        ),
        (
            'quality-threshold-relaxed',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O6')['bound'].update(against='0.5'),
        ),
        (
            'quality-threshold-wrong-unit',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O6')['bound'].update(against='1.0 MiB'),
        ),
        (
            'bound-quantity-mismatch',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(quantity='ttft'),
        ),
        (
            'against-comma-524288-mib',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='524,288 MiB per GPU'),
        ),
        (
            'against-nonfinite-overflow',
            lambda d: next(o for o in d['obligations'] if o['id'] == 'O7')['bound'].update(against='1e500 MiB per GPU'),
        ),
    ],
)
def test_c4_bluezone_relaxed_bound_limit_or_mismatched_unit_fails_verify(tmp_path: Path, case_id: str, mutator):
    work = _ground_bluezone(
        tmp_path / f'c4_{case_id}', f'bz-c4-{case_id}',
        '--delivery-count', '1', '--delivery-mode', 'source_only',
    )
    dec = _bluezone_decision(f'bz-c4-{case_id}')
    mutator(dec)
    _dump_yaml(work / 'decision.yaml', dec)

    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    combined = (ver.stdout or '') + '\n' + (ver.stderr or '')
    assert ver.returncode != 0, f'verify unexpectedly passed {case_id}:\n{combined}'
    assert '[SOURCE]' in combined, (case_id, combined)


def test_c4_cross_target_unit_basis_and_context_bounds(tmp_path: Path):
    """Verify binary-vs-decimal unit conversions and at_least context bounds across multiple ontology targets."""
    # 1. MiMo MXFP4 target (c-mem: 108 GB binary, c-context: 4096 tokens)
    mimo_work = tmp_path / 'mimo_c4'
    g_mimo = _run_py(
        str(COMPILER_CLI), 'ground',
        '--target', MIMO_TARGET,
        '--text', 'Improve MiMo-V2.6-Flash-MOPD MXFP4 decode throughput on DGX Spark.',
        '--id', 'mimo-c4',
        '--revision', PINNED_REV,
        '--out-dir', str(mimo_work),
    )
    assert g_mimo.returncode == 0, g_mimo.stdout + g_mimo.stderr

    # Valid: 108 GiB == 108 GB (binary) and 110592 MiB == 108 GiB, and 8192 tokens >= 4096 tokens (stricter at_least)
    for label, kwargs in (
        ('exact-gib', {'mem_against': '108 GiB', 'mem_rule': 'Peak charged memory is at most 108 GiB.', 'ctx_rule': 'The engine supports at least 4096 tokens of context.'}),
        ('exact-mib', {'mem_against': '110592 MiB', 'mem_rule': 'Peak charged memory is at most 110592 MiB.', 'ctx_against': '8192 tokens', 'ctx_rule': 'The engine supports at least 8192 tokens of context.'}),
        ('stricter-1gib', {'mem_against': '1 GiB', 'mem_rule': 'Peak charged memory is at most 1 GiB.'}),
    ):
        _dump_yaml(mimo_work / 'decision.yaml', _mimo_improve_decision('mimo-c4', **kwargs))
        ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(mimo_work))
        assert ver.returncode == 0 and '0 findings' in ver.stdout, (label, ver.stdout + ver.stderr)

    # Invalid: relaxed memory (524288 MiB > 108 GiB) and relaxed context (512 tokens < 4096 tokens)
    for label, kwargs in (
        ('mem-524288-mib', {'mem_rule': 'Peak charged memory is at most 524288 MiB.'}),
        ('ctx-512-tokens', {'ctx_rule': 'The engine supports at least 512 tokens of context.'}),
        ('ctx-wrong-unit', {'ctx_against': '4096 ms'}),
    ):
        _dump_yaml(mimo_work / 'decision.yaml', _mimo_improve_decision('mimo-c4', **kwargs))
        ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(mimo_work))
        assert ver.returncode != 0 and '[SOURCE]' in (ver.stdout + ver.stderr), (label, ver.stdout + ver.stderr)

    # 2. Qwen PC target (c-mem: 12 GB decimal)
    qwen_work = tmp_path / 'qwen_c4'
    g_qwen = _run_py(
        str(COMPILER_CLI), 'ground',
        '--target', QWEN_TARGET,
        '--text', 'Keep GPU memory within 12 GB on PC while preserving c-equiv behavior.',
        '--id', 'qwen-c4',
        '--revision', PINNED_REV,
        '--out-dir', str(qwen_work),
    )
    assert g_qwen.returncode == 0, g_qwen.stdout + g_qwen.stderr

    # Valid decimal conversion (12000 MB == 12 GB decimal) and stricter binary (11.17 GiB < 12 GB decimal)
    for label, against, rule in (
        ('12000-mb', '12000 MB', 'Peak GPU memory is at most 12000 MB.'),
        ('11.17-gib', '11.17 GiB', 'Peak GPU memory is at most 11.17 GiB.'),
    ):
        _dump_yaml(qwen_work / 'decision.yaml', _qwen_improve_decision('qwen-c4', mem_against=against, mem_rule=rule))
        ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(qwen_work))
        assert ver.returncode == 0 and '0 findings' in ver.stdout, (label, ver.stdout + ver.stderr)

    # Invalid binary-vs-decimal relaxation: 12 GiB (12.885 GB) exceeds 12 GB decimal limit!
    _dump_yaml(
        qwen_work / 'decision.yaml',
        _qwen_improve_decision('qwen-c4', mem_against='12 GiB', mem_rule='Peak GPU memory is at most 12 GiB.'),
    )
    ver_gib = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(qwen_work))
    assert ver_gib.returncode != 0 and '[SOURCE]' in (ver_gib.stdout + ver_gib.stderr), ver_gib.stdout + ver_gib.stderr


@pytest.mark.parametrize(
    'case_id,against,rule',
    [
        ('exact-mib', '16376 MiB per GPU', 'The per-device high-water mark is at most 16376 MiB.'),
        ('exact-comma-mib', '16,376 MiB per GPU', 'The per-device high-water mark is at most 16,376 MiB.'),
        ('exact-gib', '15.9921875 GiB per GPU', 'The per-device high-water mark is at most 15.9921875 GiB.'),
        ('exact-bytes', '17171480576 bytes per GPU', 'The per-device high-water mark is at most 17171480576 B.'),
        ('decimal-gb-stricter', '16 GB per GPU', 'The per-device high-water mark is at most 16 GB.'),
        ('narrowed-mib', '12000 MiB per GPU', 'The per-device high-water mark is at most 12000 MiB.'),
        (
            'prose-with-incidental-numbers',
            '16376 MiB per GPU',
            'Across 2 GPUs (RTX 4080 SUPER) with at least 4096 tokens and seed 42, per-device VRAM is at most 16376 MiB.',
        ),
    ],
)
def test_c4_bluezone_valid_unit_conversions_and_narrowing_pass(tmp_path: Path, case_id: str, against: str, rule: str):
    work = _ground_bluezone(
        tmp_path / f'c4_ok_{case_id}', f'bz-c4-ok-{case_id}',
        '--delivery-count', '1', '--delivery-mode', 'source_only',
    )
    dec = _bluezone_decision(f'bz-c4-ok-{case_id}')
    o7 = next(o for o in dec['obligations'] if o['id'] == 'O7')
    o7['bound']['against'] = against
    o7['verdict']['rule'] = rule
    _dump_yaml(work / 'decision.yaml', dec)

    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0 and '0 findings' in ver.stdout, (case_id, ver.stdout + ver.stderr)
