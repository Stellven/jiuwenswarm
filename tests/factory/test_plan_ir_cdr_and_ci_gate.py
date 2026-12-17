"""Local regression tests for C/D/R delivery expansion and static plan compatibility."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import yaml

from jiuwenswarm.factory import ai_planner, plan_catalog, plan_checks, plan_compile, plan_ir, plan_select
from jiuwenswarm.factory import requirements as req

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_ROOT = REPO_ROOT / 'system-ontology'
COMPILER_CLI = ONTO_ROOT / 'compiler' / 'intent_compile.py'
GRANITE_TARGET = 'spec/granite-4.0-h-tiny-on-bluezone-sm89/target'
STOCK_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'


def _run_py(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-B', *args], cwd=REPO_ROOT, capture_output=True, text=True,
        encoding='utf-8', env={**os.environ, 'PYTHONUTF8': '1', 'PYTHONDONTWRITEBYTECODE': '1'},
    )


def _cdr_contract(
    *,
    min_deliveries: int = 64,
    max_deliveries: int = 64,
    dimension_shape: Any = '4x4x4',
    mode: str = 'source_only',
    candidate_arms: list[str] | None = None,
) -> dict[str, Any]:
    cand_ids = list(candidate_arms or ['candidate'])
    arms = [
        {'id': 'stock', 'role': 'stock', 'settings': 'Unmodified baseline llama.cpp at 9048bad8.'},
        *[
            {'id': cid, 'role': 'candidate', 'settings': f'Candidate {cid} with opt-in CDR changes.'}
            for cid in cand_ids
        ],
    ]
    all_arm_ids = ['stock', *cand_ids]
    doc: dict[str, Any] = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'granite-bluezone-cdr-wave', 'version': 1, 'disposition': 'resolved', 'state': 'accepted'},
        'objective': {
            'kind': 'change',
            'request': 'Optimize Granite-4.0-H-Tiny on Bluezone (bluezone-sm89) across Compute, Data, and Runtime combinations.',
            'in_target_terms': {'changes': [{'part': 'prefix-reuse'}]},
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': STOCK_REV,
                'stock_revision': STOCK_REV,
            },
            'model': {'name': 'Granite-4.0-H-Tiny'},
            'machine': {
                'name': 'bluezone-sm89',
                'hardware': '2x RTX 4080 SUPER',
                'platform': {'cuda': '13.2', 'sm': 'sm_89', 'gpu_count': 2},
            },
        },
        'scope': {
            'means': 'named',
            'parts': [
                {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add opt-in prefix KV state reuse.'},
            ],
        },
        'delivery': {
            'mode': mode,
            'min_deliveries': min_deliveries,
            'max_deliveries': max_deliveries,
            'distinct': True,
        },
        'measurement': {
            'arms': arms,
            'observed': {
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'unit': 'tok/s'},
                'c-peak': {'quantity': 'peak_memory', 'kind': 'report', 'unit': 'GB'},
            },
        },
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Provide source patch adding opt-in prefix KV state reuse.',
                'from': {'origin': 'kind', 'item': 'SOURCE'},
                'deliverable': {'kind': 'source_change'},
                'arms': cand_ids,
                'judged_by': 'inspection',
                'verdict': {'rule': 'Patch applies cleanly.', 'instrument': 'git diff inspector'},
            },
            {
                'id': 'O2',
                'form': 'provide',
                'statement': 'Provide per-arm evidence covering c-decode and c-peak.',
                'from': {'origin': 'kind', 'item': 'EVIDENCE'},
                'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-decode', 'c-peak']},
                'arms': all_arm_ids,
                'judged_by': 'inspection',
                'verdict': {'rule': 'Evidence covers all arms.', 'instrument': 'evidence validator'},
                'depends_on': ['O1'],
            },
        ],
    }
    if dimension_shape is not None:
        doc['execution_constraints'] = {'dimension_shape': dimension_shape}
    return doc


def _single_deliver_ir(arm: str = 'candidate', *, built: bool = False) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect baseline llama.cpp.', 'depends_on': []},
        {
            'id': 'integrate_prefix',
            'kind': 'integrate',
            'parts': ['prefix-reuse'],
            'objective': 'Implement prefix KV state reuse.',
            'depends_on': ['inspect_engine'],
        },
    ]
    prev = 'integrate_prefix'
    if built:
        steps.append({
            'id': 'build_candidate',
            'kind': 'build',
            'objective': 'Build candidate binary for Bluezone.',
            'depends_on': [prev],
        })
        prev = 'build_candidate'
    steps.append({
        'id': 'deliver_wave',
        'kind': 'deliver',
        'arm': arm,
        'objective': 'Deliver matrix wave candidate.',
        'depends_on': [prev],
    })
    return {'format': plan_ir.FORMAT, 'steps': steps}


def _multi_deliver_ir(count: int, *, arms: list[str] | None = None) -> dict[str, Any]:
    steps: list[dict[str, Any]] = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect baseline llama.cpp.', 'depends_on': []},
        {
            'id': 'integrate_prefix',
            'kind': 'integrate',
            'parts': ['prefix-reuse'],
            'objective': 'Implement prefix KV state reuse.',
            'depends_on': ['inspect_engine'],
        },
    ]
    for idx in range(1, count + 1):
        step: dict[str, Any] = {
            'id': f'deliver_w{idx}',
            'kind': 'deliver',
            'objective': f'Deliver wave sink {idx}.',
            'depends_on': ['integrate_prefix'],
        }
        if arms and idx <= len(arms):
            step['arm'] = arms[idx - 1]
        steps.append(step)
    return {'format': plan_ir.FORMAT, 'steps': steps}


def _granite_target_req_ids() -> tuple[str, str, list[str]]:
    spec = yaml.safe_load((ONTO_ROOT / 'examples' / 'specs' / 'granite-4.0-h-tiny-on-bluezone-sm89.target.yaml').read_text(encoding='utf-8'))
    reqs = spec['contract']['requirements']
    decode_rid = next(r['id'] for r in reqs if r.get('quantity') == 'decode_rate')
    peak_rid = next(r['id'] for r in reqs if r.get('quantity') == 'peak_memory')
    other_rids = [r['id'] for r in reqs if r['id'] not in {decode_rid, peak_rid}]
    return decode_rid, peak_rid, other_rids


def _granite_compiler_decision(request_id: str, *, include_build: bool) -> dict[str, Any]:
    """Minimal valid role-tagged Granite-4.0-H-Tiny change decision with 1 candidate arm."""
    decode_rid, peak_rid, other_rids = _granite_target_req_ids()
    obs: list[dict[str, Any]] = [
        {
            'id': 'O1',
            'form': 'provide',
            'statement': 'Provide source patch adding opt-in prefix KV state reuse on baseline llama.cpp.',
            'from': {'origin': 'kind', 'item': 'SOURCE', 'quote': 'add prefix KV state reuse'},
            'deliverable': {'kind': 'source_change'},
            'arms': ['candidate'],
            'judged_by': 'inspection',
            'verdict': {'rule': 'Patch applies cleanly to baseline llama.cpp.', 'instrument': 'git diff inspector'},
        },
    ]
    ev_dep = 'O1'
    if include_build:
        obs.append({
            'id': 'O2',
            'form': 'provide',
            'statement': 'Build changed llama.cpp binary for bluezone-sm89 from O1.',
            'from': {'origin': 'kind', 'item': 'BUILD'},
            'deliverable': {'kind': 'build'},
            'arms': ['candidate'],
            'judged_by': 'inspection',
            'verdict': {'rule': 'Engine compiles and runs on bluezone-sm89.', 'instrument': 'cuda build toolchain'},
            'depends_on': ['O1'],
        })
        ev_dep = 'O2'
    ev_id = 'O3' if include_build else 'O2'
    acts_id = 'O4' if include_build else 'O3'
    lvl_id = 'O5' if include_build else 'O4'
    obs.extend([
        {
            'id': ev_id,
            'form': 'provide',
            'statement': f'Collect comparable per-arm evidence on bluezone-sm89 covering {decode_rid} and {peak_rid}.',
            'from': {'origin': 'kind', 'item': 'EVIDENCE'},
            'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': [decode_rid, peak_rid]},
            'arms': ['stock', 'candidate'],
            'judged_by': 'inspection',
            'verdict': {'rule': 'Per-arm evidence covers all arms and observed requirements.', 'instrument': 'evidence validator'},
            'depends_on': [ev_dep],
        },
        {
            'id': acts_id,
            'form': 'bound',
            'statement': f'Prefix KV state reuse activates on repeated prompts and improves {decode_rid} over stock.',
            'from': {'origin': 'kind', 'item': 'ACTS', 'quote': 'add prefix KV state reuse'},
            'observe': f'prefix reuse activation telemetry and {decode_rid} across stock and candidate',
            'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'decode_rate', 'against': 'stock'},
            'arms': ['candidate', 'stock'],
            'judged_by': 'comparison',
            'verdict': {'rule': 'Candidate activates prefix reuse over stock.', 'instrument': 'bluezone benchmark harness'},
            'depends_on': [ev_id],
        },
        {
            'id': lvl_id,
            'form': 'invariant',
            'statement': 'Greedy output tokens match baseline stock bit-for-bit on lossless f16 KV cache.',
            'from': {'origin': 'output_level'},
            'observe': 'greedy output tokens across stock and candidate arms',
            'arms': ['stock', 'candidate'],
            'level': 'bit_exact',
            'judged_by': 'comparison',
            'verdict': {'rule': 'Greedy tokens match stock bit-for-bit.', 'instrument': 'token comparator'},
            'depends_on': [ev_id],
        },
    ])
    return {
        'schema': 'intent.decision/1',
        'request_id': request_id,
        'written_by': {'agent': 'cdr-parity-test', 'instructions': 'SKILL.md'},
        'objective': {
            'kind': 'change',
            'in_target_terms': {'changes': [{'part': 'prefix-reuse'}], 'observed_by': decode_rid},
        },
        'scope': {
            'parts': [
                {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add opt-in prefix KV state reuse.'},
            ],
        },
        'arms': {
            'list': [
                {
                    'id': 'stock',
                    'role': 'stock',
                    'is': 'Baseline llama.cpp at 9048bad8 on bluezone-sm89.',
                    'settings': 'Unmodified baseline llama.cpp with greedy sampling on 2x RTX 4080 SUPER.',
                },
                {
                    'id': 'candidate',
                    'role': 'candidate',
                    'from': 'stock',
                    'is': 'Candidate llama.cpp with prefix KV state reuse across CDR matrix wave.',
                    'settings': 'Candidate llama.cpp with prefix KV state reuse and greedy sampling.',
                },
            ],
            'held_equal': ['Identical bluezone-sm89 hardware, Granite-4.0-H-Tiny checkpoint, and prompts.'],
        },
        'not_observed': [
            {'requirement': rid, 'because': 'Scoped out of this matrix wave parity test.'}
            for rid in other_rids
        ],
        'obligations': obs,
    }


@pytest.fixture(scope='module')
def catalog():
    return plan_catalog.load()


def _check_plan(doc, ir, catalog):
    admission = ai_planner.admit_contract(doc)
    assert admission['admitted'], admission
    sel = plan_select.context(doc, catalog)
    assert not plan_ir.problems(ir, sel, catalog=catalog)
    graph, plan, _, _ = plan_compile.compile_plan_with_resolution(ir, sel, doc, catalog=catalog)
    problems, warnings = plan_checks.run(graph, plan, doc, catalog, contract=doc)
    assert not problems and not warnings
    return graph


@pytest.mark.parametrize('mode', ['built', 'source_only'])
@pytest.mark.parametrize('width', [4, 16])
def test_compiler_to_plan_expands_one_delivery_sink(tmp_path, catalog, mode, width):
    shape = f'{width}x{width}x{width}'
    count = width ** 3
    case_id = f'{mode.replace("_", "-")}-{width}'
    work = tmp_path / case_id
    prompt = (
        'Optimize llama.cpp for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2x RTX 4080 SUPER) '
        'and add prefix KV state reuse across Compute, Data, and Runtime combinations.'
    )
    req_file = tmp_path / f'{case_id}_req.json'
    req_file.write_text(
        json.dumps({
            'origin': f'test-{case_id}',
            'description': prompt,
            'target': {'model': 'Granite-4.0-H-Tiny', 'hardware': 'Bluezone (bluezone-sm89, 2x RTX 4080 SUPER)'},
            'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': STOCK_REV},
        }),
        encoding='utf-8',
    )
    ground_args = [
        str(COMPILER_CLI), 'ground',
        '--input', str(req_file),
        '--id', f'granite-{case_id}',
        '--target', GRANITE_TARGET,
        '--delivery-mode', mode,
        '--min-deliveries', str(count),
        '--max-deliveries', str(count),
        '--stock-report-ref', json.dumps({'report_id': 'labreq-bluezone-stock-001', 'digest': '1' * 64}),
        '--shared-stock-policy', 'reuse_compatible_or_measure_once',
        '--out-dir', str(work),
    ]
    ground_args.extend(['--dimension-shape', shape])
    grd = _run_py(*ground_args)
    assert grd.returncode == 0, f'ground failed ({case_id}):\n{grd.stdout}\n{grd.stderr}'

    dec = _granite_compiler_decision(f'granite-{case_id}', include_build=(mode == 'built'))
    (work / 'decision.yaml').write_text(req.dump_yaml(dec), encoding='utf-8', newline='\n')
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    contract_path = work / 'contract.yaml'
    assert contract_path.is_file(), f'assemble did not produce contract.yaml:\n{ver.stdout}\n{ver.stderr}'
    doc = yaml.safe_load(contract_path.read_text(encoding='utf-8'))
    assert ver.returncode == 0 and '0 findings' in ver.stdout, ver.stdout + ver.stderr
    assert doc['delivery']['min_deliveries'] == doc['delivery']['max_deliveries'] == count
    assert req.delivery_info(doc)['matrix_wave']
    graph = _check_plan(doc, _single_deliver_ir(built=mode == 'built'), catalog)
    task = ai_planner._task_bundle(doc, {'node_contracts': graph}, work / 'c.json', work / 'p.json')
    assert task['constraints']['dimension_shape'] == dict.fromkeys('CDR', width)


@pytest.mark.parametrize('count', [1, 2, 3, 4])
@pytest.mark.parametrize('shape', [
    None, 'auto', '1x1x1', {'C': 1, 'D': 1, 'R': 1}, '2x2x2', '2x8', '16x16x16', '64x1x64',
])
def test_static_deliveries_do_not_depend_on_search_space(catalog, count, shape):
    arms = [f'arm{i}' for i in range(count)]
    doc = _cdr_contract(min_deliveries=count, max_deliveries=count, dimension_shape=shape, candidate_arms=arms)
    doc['measurement']['held_equal'] = ['Same device.']
    _check_plan(doc, _multi_deliver_ir(count, arms=arms), catalog)


@pytest.mark.parametrize('oversized', ['17x16x16', '20x20x20', '100x100x100'])
def test_oversized_search_space_is_rejected_at_admission(oversized):
    doc = _cdr_contract(min_deliveries=1, max_deliveries=1, dimension_shape=oversized, candidate_arms=['arm0'])
    doc['measurement']['held_equal'] = ['Same device.']
    probs = req.problems(doc)
    assert any('4096' in p for p in probs), probs
    res = ai_planner.admit_contract(doc)
    assert res['admitted'] is False
    assert any('4096' in p for p in res['problems']), res


@pytest.mark.parametrize('shape', [None, '1x1x1'])
def test_static_minimum_and_delivery_maximum_are_preserved(catalog, shape):
    arms = ['left', 'right']
    doc = _cdr_contract(min_deliveries=2, max_deliveries=2, dimension_shape=shape, candidate_arms=arms)
    for extra in ({}, {'matrix_wave': True, 'matrix_capacity': 64}):
        doc['delivery'].update(extra)
        sel = plan_select.context(doc, catalog)
        assert not plan_ir.problems(_multi_deliver_ir(2, arms=arms), sel, catalog=catalog)
        assert any('2..2' in msg for msg in plan_ir.problems(_single_deliver_ir('left'), sel, catalog=catalog))
    doc['execution_constraints'] = {'dimension_shape': '4x4x4'}
    sel = plan_select.context(doc, catalog)
    assert not plan_ir.problems(_single_deliver_ir('left'), sel, catalog=catalog)
    assert any('1..2' in msg for msg in plan_ir.problems(_multi_deliver_ir(3), sel, catalog=catalog))


@pytest.mark.parametrize('shape', ['4 4 4', '4' + ' ' * 80 + 'x4x4', {'compute': 4, 'data': 4, 'runtime': 4}])
def test_only_the_dimension_shape_enables_expansion(shape, catalog):
    doc = _cdr_contract(dimension_shape=shape)
    doc['execution_constraints'].update(matrix_wave=False, matrix_capacity=1)
    _check_plan(doc, _single_deliver_ir(), catalog)


@pytest.mark.parametrize('value', [123, 'text', [], {'allowed_effects': 3}, {'dimension_shape': []}])
def test_malformed_constraints_use_existing_schema_diagnostics(value):
    doc = _cdr_contract(min_deliveries=1, max_deliveries=1)
    doc['execution_constraints'] = value
    assert isinstance(req.delivery_info(doc), dict)
    result = ai_planner.admit_contract(doc)
    assert not result['admitted'] and result['reasons']
    json.dumps(result)


@pytest.mark.parametrize('sign', [-1, 1])
@pytest.mark.parametrize('exponent', [0, 13999, 14000, 14001, 14300])
def test_large_integers_keep_json_identity_and_schema_type(sign, exponent):
    n = sign * (1 << exponent)
    doc = _cdr_contract()
    doc['objective']['extension'] = n
    other = deepcopy(doc)
    other['objective']['extension'] = {'__bigint_hex__': hex(n)}
    digest = req.contract_digest(doc)['canonical_sha256']
    assert digest != req.contract_digest(other)['canonical_sha256']
    if exponent <= 14001 and (not sys.get_int_max_str_digits() or sys.get_int_max_str_digits() >= 4300):
        expected = json.dumps(doc, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()
        assert digest == hashlib.sha256(expected).hexdigest()
    assert not ai_planner.admit_contract(other, expected_contract_digest=digest)['admitted']
    doc['objective']['request'] = n
    assert not ai_planner.admit_contract(doc)['admitted']


def test_decimal_limit_does_not_crash_admission_or_change_the_digest():
    limit = sys.get_int_max_str_digits()
    if not limit:
        limit = 4300
    huge = 10**limit
    assert req._canonical_json_bytes({'n': huge}) == b'{"n":1' + b'0' * limit + b'}'
    assert req._canonical_json_bytes({1: huge}) == b'{"1":1' + b'0' * limit + b'}'
    for axis in 'CDR':
        doc = _cdr_contract(dimension_shape={**dict.fromkeys('CDR', 1), axis: 'huge'})
        raw = yaml.safe_dump(doc).replace('huge', hex(huge))
        doc = yaml.safe_load(raw)
        assert doc['execution_constraints']['dimension_shape'][axis] == huge
        for inline in (False, True):
            if inline:
                doc['contract']['digest'] = '0' * 64
            result = ai_planner.admit_contract(doc, raw_contract_yaml=raw)
            assert json.dumps(result)
            if sys.get_int_max_str_digits():
                assert not result['admitted']
    for shape in ('9' * (limit + 1) + 'x1x1', '9' * 2200 + 'x' + '9' * 2200 + 'x1'):
        result = ai_planner.admit_contract(_cdr_contract(dimension_shape=shape))
        assert json.dumps(result)
    for key in ('min_deliveries', 'max_deliveries', 'mode', 'distinct'):
        doc = _cdr_contract()
        doc['delivery'][key] = huge
        result = ai_planner.admit_contract(doc)
        assert not result['admitted'] and json.dumps(result)


def test_bad_dimension_diagnostics_survive_large_integers(monkeypatch):
    monkeypatch.syspath_prepend(str(COMPILER_CLI.parent / 'scripts'))
    from grounding_checks import dimension_shape_error

    huge = 10 ** (sys.get_int_max_str_digits() or 4300)
    for invalid in ({huge: 1, 'D': 1, 'R': 1}, {'C': -huge, 'D': 1, 'R': 1}):
        assert dimension_shape_error(invalid)
