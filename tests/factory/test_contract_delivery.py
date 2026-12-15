"""Behavioral tests for optional top-level ``delivery`` contract fields (Issue #115)."""
from __future__ import annotations

import copy
import json
import runpy
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import jsonschema
import pytest
import yaml

from jiuwenswarm.factory import ai_planner, requirements as req

REPO_ROOT = Path(__file__).resolve().parents[2]
ONTO_DIR = REPO_ROOT / 'system-ontology'
COMPILER_DIR = ONTO_DIR / 'compiler'
COMPILER_CLI = COMPILER_DIR / 'intent_compile.py'
SCRIPTS_DIR = COMPILER_DIR / 'scripts'
CHECK_CORE = SCRIPTS_DIR / 'check_core.py'
PRELOAD = COMPILER_DIR / 'examples' / 'muse-nvfp4-preload'
MUSE_TARGET = 'spec/muse-spark-open-on-dgx-spark/target'
MUSE_REQS = ('c-mem', 'c-context', 'c-quality', 'c-ttft', 'c-decode', 'c-peak')

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import assemble_core as asm  # noqa: E402
import sheet_core as sheet  # noqa: E402


_CLI_ENV = {**os.environ, 'PYTHONDONTWRITEBYTECODE': '1', 'PYTHONIOENCODING': 'utf-8', 'PYTHONUTF8': '1'}
def _load_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding='utf-8'))


def _write_yaml(path: Path, data: Any) -> None:
    path.write_text(req.dump_yaml(data), encoding='utf-8', newline='\n')


_PRELOAD_DECISION = _load_yaml(PRELOAD / 'decision.yaml')


def _obs_by_item(decision: dict[str, Any], item: str) -> list[dict[str, Any]]:
    return [o for o in decision['obligations'] if o['from'].get('item') == item]


def _ob_by_item(decision: dict[str, Any], item: str) -> dict[str, Any]:
    return _obs_by_item(decision, item)[0]


def _strip_o_deps(ob: dict[str, Any]) -> None:
    deps = [d for d in ob.get('depends_on', []) if not d.startswith('O')]
    if deps:
        ob['depends_on'] = deps
    else:
        ob.pop('depends_on', None)


def _run_py(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, '-B', *args], cwd=str(REPO_ROOT), env=_CLI_ENV,
        capture_output=True, text=True, encoding='utf-8', timeout=120, check=False,
    )


def _run_check_core(req_path: Path, contract_path: Path, out_check: Path) -> subprocess.CompletedProcess[str]:
    return _run_py(
        str(CHECK_CORE), '--request', str(req_path), '--contract', str(contract_path),
        '--ontology', str(ONTO_DIR), '--out-check', str(out_check),
    )


def _stage_work(tmp_path: Path, name: str, decision: dict[str, Any]) -> tuple[Path, Path, Path, Path, Path]:
    work = tmp_path / name
    work.mkdir(parents=True, exist_ok=True)
    req_path = work / 'request.json'
    shutil.copy2(PRELOAD / 'request.json', req_path)
    dec_path = work / 'decision.yaml'
    _write_yaml(dec_path, decision)
    return work, req_path, dec_path, work / 'contract.yaml', work / 'check.txt'


def _assemble_and_check(tmp_path: Path, name: str, decision: dict[str, Any]) -> tuple[dict[str, Any], subprocess.CompletedProcess[str]]:
    _, req_path, dec_path, con_path, chk_path = _stage_work(tmp_path, name, decision)
    ok, msg = asm.assemble_contract(ONTO_DIR, MUSE_TARGET, req_path, dec_path, con_path)
    assert ok, msg
    return _load_yaml(con_path), _run_check_core(req_path, con_path, chk_path)


def _change_decision(*, include_build: bool = True, delivery: Any = ...) -> dict[str, Any]:
    dec = copy.deepcopy(_PRELOAD_DECISION)
    if not include_build:
        src_id = _ob_by_item(dec, 'SOURCE')['id']
        bld_id = _ob_by_item(dec, 'BUILD')['id']
        dec['obligations'] = [o for o in dec['obligations'] if o['id'] != bld_id]
        for o in dec['obligations']:
            if 'depends_on' in o:
                o['depends_on'] = [src_id if d == bld_id else d for d in o['depends_on']]
    if delivery is not ...:
        dec['delivery'] = delivery
    return dec


def _ob(
    oid: str, form: str, statement: str, origin: dict[str, Any],
    *, judged_by: str = 'inspection', rule: str = '', instrument: str = '',
    verdict: dict[str, Any] | None = None, deps: list[str] | None = None, **extra: Any,
) -> dict[str, Any]:
    ob: dict[str, Any] = {
        'id': oid, 'form': form, 'statement': statement, 'from': origin,
        'judged_by': judged_by,
        'verdict': verdict or {'rule': rule, 'instrument': instrument},
        **extra,
    }
    if deps:
        ob['depends_on'] = deps
    return ob


def _decision(kind: str, *, include_build: bool = True, delivery: Any = ...) -> dict[str, Any]:
    if kind == 'change':
        return _change_decision(include_build=include_build, delivery=delivery)
    if kind not in ('enable', 'improve'):
        raise ValueError(f'unsupported kind: {kind!r}')
    is_improve = kind == 'improve'
    ev_parent = 'O3' if include_build else 'O2'
    obligations = [
        _ob('O1', 'provide', f'Declare which engine node types were changed for the {kind} objective.',
            {'origin': 'kind', 'item': 'DECLARE'}, deliverable={'kind': 'description'},
            rule='Change description passes ontology validation and names every touched engine component.',
            instrument='ontology validator'),
        _ob('O2', 'provide', f'Provide the {kind} source change against the pinned revision.',
            {'origin': 'kind', 'item': 'IMPLEMENT'}, deliverable={'kind': 'source_change'},
            rule='Patch applies cleanly to the pinned revision and passes existing unit tests.',
            instrument='git apply and engine unit test suite', deps=['O1']),
    ]
    if include_build:
        obligations.append(
            _ob('O3', 'provide', 'Build the changed engine for the target machine from the pinned revision plus O2.',
                {'origin': 'kind', 'item': 'BUILD'}, deliverable={'kind': 'build'},
                rule='Engine builds cleanly, starts on the target machine, and records an immutable build digest.',
                instrument='target build toolchain and version probe', deps=['O2']),
        )
    arms_ids = ['reference', 'changed'] if is_improve else ['changed']
    cmp_arms = ['changed', 'reference'] if is_improve else ['changed']
    tail_deps = ['O4', 'N-baseline'] if is_improve else ['O4']
    obligations.extend([
        _ob('O4', 'provide',
            'Collect comparable per-arm evidence files covering c-ttft.' if is_improve
            else 'Collect ontology evidence for arm changed recording workload completion.',
            {'origin': 'kind', 'item': 'EVIDENCE'},
            deliverable={'kind': 'evidence', 'per_arm': True, 'verifies': ['c-ttft']} if is_improve
            else {'kind': 'evidence', 'verifies': []},
            arms=arms_ids,
            rule='Evidence files pass ontology validation and record required outcomes and resolved settings.',
            instrument='ontology validator and bench harness', deps=[ev_parent]),
        _ob('O5', 'bound',
            'Arm changed achieves strictly lower c-ttft than arm reference beyond repeatability spread.' if is_improve
            else 'The changed engine loads the checkpoint and completes the target workload on the machine.',
            {'origin': 'target_requirement', 'requirement': 'c-ttft', 'as': 'aim'} if is_improve
            else {'origin': 'kind', 'item': 'ENABLE-RUN'},
            bound={'relation': 'below_ref', 'basis': 'relative_to_ref', 'quantity': 'ttft', 'against': 'arm reference c-ttft'}
            if is_improve else {'relation': 'holds', 'basis': 'absolute'},
            observe='steady-state c-ttft across arms changed and reference' if is_improve
            else 'checkpoint loading and workload completion status on arm changed',
            arms=cmp_arms, judged_by='measurement' if is_improve else 'inspection',
            rule='Arm changed c-ttft is strictly below arm reference beyond measured repeatability spread.' if is_improve
            else 'Arm changed loads the checkpoint without fatal error and finishes the target workload.',
            instrument='bench engine-timed TTFT harness' if is_improve else 'bench workload completion harness',
            deps=tail_deps),
        _ob('O6', 'invariant',
            'Output equivalence stays within the target allowed transformations floor.',
            {'origin': 'output_level'},
            observe='output comparison against target allowed transformations floor',
            arms=cmp_arms, judged_by='comparison' if is_improve else 'inspection',
            verdict={
                'withheld': 'U-allowed', 'until_then': 'report',
                'rule_once_decided': 'Observed output equivalence satisfies the target allowed transformations floor.',
                'instrument': 'deterministic output comparator',
            },
            deps=tail_deps),
    ])
    dec: dict[str, Any] = {
        'schema': 'intent.decision/1',
        'request_id': f'{kind}-delivery-test',
        'written_by': {'agent': 'delivery-test-suite', 'instructions': 'SKILL.md'},
        'objective': {
            'kind': kind,
            'in_target_terms': (
                {'requirements': ['c-ttft'], 'aims_at': 'c-ttft', 'relation': 'below_ref'} if is_improve
                else {'capability': 'startup expert preloading execution on target machine'}
            ),
            'because': ['M1'],
        },
        'scope': {'parts': []},
        'arms': (
            {
                'list': [
                    {'id': 'reference', 'settings': 'Unchanged engine at the pinned revision with greedy sampling.'},
                    {'id': 'changed', 'settings': 'Changed engine with c-ttft optimization active and greedy sampling.'},
                ],
                'held_equal': ['target hardware and runtime environment', 'model checkpoint and greedy sampling settings'],
            } if is_improve else {
                'list': [{'id': 'changed', 'settings': 'Changed engine with enabling support active at greedy sampling.'}],
            }
        ),
        'not_observed': [
            {'requirement': rid, 'because': 'Scoped out of this minimal delivery contract test.'}
            for rid in MUSE_REQS if not (is_improve and rid == 'c-ttft')
        ],
        'obligations': obligations,
    }
    if delivery is not ...:
        dec['delivery'] = delivery
    return dec


@pytest.fixture(scope='module')
def baseline_contract(tmp_path_factory) -> tuple[Path, dict[str, Any]]:
    _, req_path, dec_path, con_path, _ = _stage_work(tmp_path_factory.mktemp('delivery_base'), 'base', _change_decision())
    ok, msg = asm.assemble_contract(ONTO_DIR, MUSE_TARGET, req_path, dec_path, con_path)
    assert ok, msg
    return req_path, _load_yaml(con_path)


def test_omitted_delivery_backward_compatible(tmp_path):
    contract, res = _assemble_and_check(tmp_path, 'omit', _change_decision())
    assert 'delivery' not in contract
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout
    assert req.problems(contract) == []


@pytest.mark.parametrize('delivery', [
    {'min_deliveries': 4, 'max_deliveries': 4, 'mode': 'source_only', 'distinct': True},
    {'min_deliveries': 2, 'max_deliveries': 4},
    {'min_deliveries': 1, 'max_deliveries': 1},
    {'min_deliveries': 1, 'max_deliveries': 64},
    {'min_deliveries': 4096, 'max_deliveries': 4096},
    {'min_deliveries': 4}, {'max_deliveries': 4},
    {'mode': 'source_only'}, {'mode': 'built'}, {'distinct': True}, {'distinct': False},
], ids=[
    'fixed-4-source-only-distinct', 'range-2-4', 'boundary-1-1', 'range-1-64', 'boundary-4096-4096',
    'min-only-4', 'max-only-4', 'mode-source-only', 'mode-built', 'distinct-true', 'distinct-false',
])
def test_valid_delivery_shapes_end_to_end(tmp_path, delivery):
    dec = _change_decision(include_build=delivery.get('mode') != 'source_only', delivery=delivery)
    contract, res = _assemble_and_check(tmp_path, 'valid', dec)
    assert contract['delivery'] == delivery
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout
    assert req.problems(contract) == []


def test_full_cli_verify_and_sheet_render_for_source_only_without_build(tmp_path):
    delivery = {'min_deliveries': 4, 'max_deliveries': 4, 'mode': 'source_only', 'distinct': True}
    work, _, _, con_path, _ = _stage_work(tmp_path, 'cli-verify', _change_decision(include_build=False, delivery=delivery))
    proc = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work), '--ontology', str(ONTO_DIR), '--target', MUSE_TARGET)
    assert proc.returncode == 0, f'stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}'
    assert '0 findings' in proc.stdout and 'CONTRACT READY' in proc.stdout

    contract = _load_yaml(con_path)
    assert contract['delivery'] == delivery
    assert all((o.get('deliverable') or {}).get('kind') != 'build' for o in contract['obligations'])
    assert req.problems(contract) == []

    sheet_text = (work / 'sheet.txt').read_text(encoding='utf-8')
    assert len(sheet_text.splitlines()) > 10
    assert 'CONTRACT muse-nvfp4-preload' in sheet_text
    assert 'Delivery: count=4, mode=source_only, distinct=true' in sheet_text.splitlines()
    assert 'deliverable=source_change' in sheet_text
    assert 'deliverable=evidence' in sheet_text
    assert 'deliverable=build' not in sheet_text


def _assert_compiler_rejects_delivery(tmp_path: Path, baseline_contract: tuple[Path, dict[str, Any]], bad_delivery: Any) -> dict[str, Any]:
    _, req_path, dec_path, con_path, chk_path = _stage_work(tmp_path, 'bad-asm', _change_decision(delivery=bad_delivery))
    ok, errs = asm.assemble_contract(ONTO_DIR, MUSE_TARGET, req_path, dec_path, con_path)
    assert not ok and not con_path.exists(), f'assemble_contract unexpectedly accepted {bad_delivery!r}'
    assert any('/delivery' in e for e in errs), errs

    base_req, base_doc = baseline_contract
    tampered = copy.deepcopy(base_doc)
    tampered['delivery'] = bad_delivery
    tampered_path = tmp_path / 'tampered.yaml'
    _write_yaml(tampered_path, tampered)
    res = _run_check_core(base_req, tampered_path, chk_path)
    assert res.returncode != 0, f'check_core unexpectedly accepted {bad_delivery!r}'
    assert '/delivery' in res.stdout, res.stdout
    return tampered


@pytest.mark.parametrize('bad_delivery', [
    {'min_deliveries': 0}, {'min_deliveries': -1}, {'min_deliveries': 4097},
    {'max_deliveries': 0}, {'max_deliveries': -1}, {'max_deliveries': 4097},
    {'min_deliveries': True}, {'min_deliveries': False}, {'max_deliveries': True}, {'max_deliveries': False},
    {'min_deliveries': 2.5}, {'max_deliveries': 2.5},
    {'mode': 'source_change'}, {'distinct': 'yes'}, {'distinct': 1},
    None, 'source_only', ['source_only'],
    {}, {'min_deliveries': 5, 'max_deliveries': 3},
    {'min_deliveries': 2.0}, {'max_deliveries': 2.0}, {'min_deliveries': 1.0e1},
], ids=[
    'min-0', 'min-neg1', 'min-4097', 'max-0', 'max-neg1', 'max-4097',
    'min-true', 'min-false', 'max-true', 'max-false',
    'min-float-2.5', 'max-float-2.5',
    'bad-mode', 'distinct-str', 'distinct-int',
    'delivery-null', 'delivery-str', 'delivery-list',
    'empty', 'min-gt-max', 'min-whole-float', 'max-whole-float', 'min-sci-float',
])
def test_invalid_delivery_rejected_at_compiler_and_factory_boundaries(tmp_path, baseline_contract, bad_delivery):
    tampered = _assert_compiler_rejects_delivery(tmp_path, baseline_contract, bad_delivery)
    factory_errs = req.problems(tampered)
    assert factory_errs and any('delivery' in e for e in factory_errs), factory_errs


@pytest.mark.parametrize('bad_delivery', [
    {'extra': 1}, {1: 'x'},
], ids=['extra-key', 'non-string-key'])
def test_compiler_only_delivery_rejections_open_in_factory_schema(tmp_path, baseline_contract, bad_delivery):
    """Compiler rejects unknown keys and non-string keys; factory schema stays open (additionalProperties: true)."""
    tampered = _assert_compiler_rejects_delivery(tmp_path, baseline_contract, bad_delivery)
    assert req.problems(tampered) == []


@pytest.mark.parametrize('kind', ['change', 'enable', 'improve'])
def test_source_only_allows_omitting_build_across_engine_changed_kinds(tmp_path, kind):
    dec = _decision(kind, include_build=False, delivery={'mode': 'source_only'})
    contract, res = _assemble_and_check(tmp_path, f'so-{kind}', dec)
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout
    assert req.problems(contract) == []


@pytest.mark.parametrize('kind', ['change', 'enable', 'improve'])
def test_source_only_without_build_rejects_orphan_evidence(tmp_path, kind):
    dec = _decision(kind, include_build=False, delivery={'mode': 'source_only'})
    for o in _obs_by_item(dec, 'EVIDENCE'):
        _strip_o_deps(o)
    _, res = _assemble_and_check(tmp_path, f'orphan-{kind}', dec)
    assert res.returncode != 0 and '[DEPENDENCY]' in res.stdout and 'source_only mode' in res.stdout, res.stdout


def test_source_only_with_valid_build_chain_passes(tmp_path):
    _, res = _assemble_and_check(tmp_path, 'so-bld-ok', _change_decision(include_build=True, delivery={'mode': 'source_only'}))
    assert res.returncode == 0, res.stdout


def test_source_only_detached_build_fails_dependency(tmp_path):
    dec = _change_decision(include_build=True, delivery={'mode': 'source_only'})
    _ob_by_item(dec, 'BUILD').pop('depends_on', None)
    _, res = _assemble_and_check(tmp_path, 'so-bld-nosrc', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'build obligation must depend on source_change' in res.stdout, res.stdout
    assert 'source_only mode' not in res.stdout, res.stdout


@pytest.mark.parametrize('delivery', [..., {'mode': 'built'}, {'mode': 'source_only'}], ids=['omitted', 'mode-built', 'mode-source-only'])
def test_evidence_skipping_present_build_fails_dependency(tmp_path, delivery):
    dec = _change_decision(include_build=True, delivery=delivery)
    src_id = _ob_by_item(dec, 'SOURCE')['id']
    bld_id = _ob_by_item(dec, 'BUILD')['id']
    ev = _ob_by_item(dec, 'EVIDENCE')
    ev['depends_on'] = [src_id if d == bld_id else d for d in ev['depends_on']]
    _, res = _assemble_and_check(tmp_path, 'skip-bld', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'evidence obligation must depend on build' in res.stdout, res.stdout


@pytest.mark.parametrize('kind,delivery', [
    ('change', ...), ('change', {'mode': 'built'}), ('change', {'min_deliveries': 4, 'max_deliveries': 4}),
    ('enable', ...), ('improve', ...),
], ids=['change-omitted', 'change-built', 'change-counts-only', 'enable-omitted', 'improve-omitted'])
def test_non_source_only_without_build_fails_kind(tmp_path, kind, delivery):
    dec = _decision(kind, include_build=False, delivery=delivery)
    _, res = _assemble_and_check(tmp_path, f'nobld-{kind}', dec)
    assert res.returncode != 0
    assert '[KIND]' in res.stdout and f'{kind} owes BUILD' in res.stdout, res.stdout


@pytest.mark.parametrize('mutation', ['form-report', 'deliverable-description'])
def test_source_only_repurposed_build_obligation_fails_kind(tmp_path, mutation):
    dec = _change_decision(include_build=True, delivery={'mode': 'source_only'})
    bld = _ob_by_item(dec, 'BUILD')
    if mutation == 'form-report':
        bld['form'] = 'report'
        bld.pop('deliverable', None)
        bld['observe'] = 'build readiness notes on target machine'
        bld['verdict'] = {'none': 'informational build note only', 'who_could': 'release engineer'}
        expected = 'BUILD requires form provide'
    else:
        bld['deliverable'] = {'kind': 'description'}
        expected = 'BUILD requires deliverable kind build'
    _, res = _assemble_and_check(tmp_path, f'repurpose-{mutation}', dec)
    assert res.returncode != 0
    assert '[KIND]' in res.stdout and expected in res.stdout, res.stdout


@pytest.mark.parametrize(
    'include_build,delivery',
    [(False, {'mode': 'source_only'}), (True, ...)],
    ids=['source-only', 'default-with-build'],
)
def test_evidence_part_of_unknown_parent_fails_dependency(tmp_path, include_build, delivery):
    dec = _change_decision(include_build=include_build, delivery=delivery)
    for o in _obs_by_item(dec, 'EVIDENCE'):
        _strip_o_deps(o)
        o['deliverable']['part_of'] = 'O999'
    _, res = _assemble_and_check(tmp_path, 'part-of-unknown', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'part_of references unknown obligation O999' in res.stdout, res.stdout


def test_multi_hop_part_of_unknown_blames_broken_link_only(tmp_path):
    dec = _change_decision(include_build=False, delivery={'mode': 'source_only'})
    ev1, ev2 = _obs_by_item(dec, 'EVIDENCE')[:2]
    _strip_o_deps(ev1)
    ev1['deliverable']['part_of'] = 'O999'
    _strip_o_deps(ev2)
    ev2['deliverable']['part_of'] = ev1['id']
    _, res = _assemble_and_check(tmp_path, 'part-of-multi-hop-unknown', dec)
    assert res.returncode != 0
    assert f"[DEPENDENCY] /obligations/{ev1['id']}/deliverable/part_of: part_of references unknown obligation O999" in res.stdout, res.stdout
    assert f"/obligations/{ev2['id']}/deliverable/part_of" not in res.stdout, res.stdout


@pytest.mark.parametrize('cycle_kind', ['self', 'two-node'])
def test_source_only_evidence_part_of_cycle_fails_dependency(tmp_path, cycle_kind):
    dec = _change_decision(include_build=False, delivery={'mode': 'source_only'})
    evs = _obs_by_item(dec, 'EVIDENCE')
    assert len(evs) >= 2
    if cycle_kind == 'self':
        _strip_o_deps(evs[0])
        evs[0]['deliverable']['part_of'] = evs[0]['id']
    else:
        _strip_o_deps(evs[0])
        _strip_o_deps(evs[1])
        evs[0]['deliverable']['part_of'] = evs[1]['id']
        evs[1]['deliverable']['part_of'] = evs[0]['id']
    _, res = _assemble_and_check(tmp_path, f'part-of-cycle-{cycle_kind}', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'part_of cycle involving' in res.stdout, res.stdout


@pytest.mark.parametrize(
    'include_build,delivery',
    [(True, ...), (False, {'mode': 'source_only'})],
    ids=['default-with-build', 'source-only'],
)
def test_mixed_depends_on_and_part_of_cycle_fails_dependency(tmp_path, include_build, delivery):
    dec = _change_decision(include_build=include_build, delivery=delivery)
    ev = _obs_by_item(dec, 'EVIDENCE')[1]
    opt_on = _ob_by_item(dec, 'OPT-ON')
    assert ev['id'] in opt_on.get('depends_on', [])
    _strip_o_deps(ev)
    ev['deliverable']['part_of'] = opt_on['id']
    _, res = _assemble_and_check(tmp_path, 'mixed-cycle', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'cycle' in res.stdout, res.stdout


def test_non_evidence_deliverable_part_of_unknown_fails_dependency(tmp_path):
    dec = _decision('enable', include_build=False, delivery={'mode': 'source_only'})
    _ob_by_item(dec, 'DECLARE')['deliverable']['part_of'] = 'O999'
    _, res = _assemble_and_check(tmp_path, 'non-ev-part-of-unknown', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and 'part_of references unknown obligation O999' in res.stdout, res.stdout


@pytest.mark.parametrize(
    'kind,include_build,delivery,parent_item,expected',
    [
        ('enable', False, {'mode': 'source_only'}, 'DECLARE', 'source_only mode'),
        ('change', True, ..., 'SOURCE', 'must depend on build'),
    ],
    ids=['source-only-declare', 'default-built-source'],
)
def test_evidence_part_of_unrelated_parent_fails_dependency(tmp_path, kind, include_build, delivery, parent_item, expected):
    dec = _decision(kind, include_build=include_build, delivery=delivery)
    parent_id = _ob_by_item(dec, parent_item)['id']
    ev = _ob_by_item(dec, 'EVIDENCE')
    _strip_o_deps(ev)
    ev['deliverable']['part_of'] = parent_id
    _, res = _assemble_and_check(tmp_path, 'part-of-unrelated', dec)
    assert res.returncode != 0
    assert '[DEPENDENCY]' in res.stdout and expected in res.stdout, res.stdout


@pytest.mark.parametrize('parent_kind', ['direct-source', 'parent-evidence'])
def test_source_only_evidence_part_of_valid_parent_passes(tmp_path, parent_kind):
    dec = _change_decision(include_build=False, delivery={'mode': 'source_only'})
    src_id = _ob_by_item(dec, 'SOURCE')['id']
    evs = _obs_by_item(dec, 'EVIDENCE')
    assert len(evs) >= 2
    child = evs[1]
    _strip_o_deps(child)
    child['deliverable']['part_of'] = src_id if parent_kind == 'direct-source' else evs[0]['id']
    _, res = _assemble_and_check(tmp_path, f'part-of-valid-{parent_kind}', dec)
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout


def test_default_evidence_part_of_parent_depending_on_build_passes(tmp_path):
    dec = _change_decision(include_build=True)
    evs = _obs_by_item(dec, 'EVIDENCE')
    assert len(evs) >= 2
    child = evs[1]
    _strip_o_deps(child)
    child['deliverable']['part_of'] = evs[0]['id']
    _, res = _assemble_and_check(tmp_path, 'part-of-default-build', dec)
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout


@pytest.mark.parametrize(
    'include_build,delivery,root_item',
    [(False, {'mode': 'source_only'}, 'SOURCE'), (True, ..., 'BUILD')],
    ids=['source-only', 'default-with-build'],
)
def test_depends_on_through_part_of_transitive_chain_passes(tmp_path, include_build, delivery, root_item):
    dec = _change_decision(include_build=include_build, delivery=delivery)
    root_id = _ob_by_item(dec, root_item)['id']
    ev1, ev2 = _obs_by_item(dec, 'EVIDENCE')[:2]
    _strip_o_deps(ev1)
    ev1['deliverable']['part_of'] = root_id
    ev2['depends_on'] = [ev1['id'], *[d for d in ev2.get('depends_on', []) if not d.startswith('O')]]
    _, res = _assemble_and_check(tmp_path, 'depends-on-then-part-of', dec)
    assert res.returncode == 0 and '0 findings' in res.stdout, res.stdout


@pytest.mark.parametrize(
    'delivery,expected_line',
    [
        ({'min_deliveries': 4, 'max_deliveries': 4, 'mode': 'source_only', 'distinct': True},
         'Delivery: count=4, mode=source_only, distinct=true'),
        ({'min_deliveries': 2, 'max_deliveries': 4}, 'Delivery: count=2..4'),
        ({'min_deliveries': 4}, 'Delivery: min=4'),
        ({'max_deliveries': 4}, 'Delivery: max=4'),
        ({'mode': 'source_only'}, 'Delivery: mode=source_only'),
        ({'mode': 'built'}, 'Delivery: mode=built'),
        ({'distinct': True}, 'Delivery: distinct=true'),
        ({'distinct': False}, 'Delivery: distinct=false'),
        ({'min_deliveries': 2, 'max_deliveries': 4, 'mode': 'built', 'distinct': False},
         'Delivery: count=2..4, mode=built, distinct=false'),
    ],
    ids=[
        'fixed-4-source-only-distinct-true', 'range-2-4', 'min-only-4', 'max-only-4',
        'mode-source-only', 'mode-built', 'distinct-true', 'distinct-false', 'range-built-distinct-false',
    ],
)
def test_sheet_renders_structured_delivery_line(tmp_path, baseline_contract, delivery, expected_line):
    _, base_doc = baseline_contract
    doc = copy.deepcopy(base_doc)
    doc['delivery'] = delivery
    con_path = tmp_path / 'contract.yaml'
    _write_yaml(con_path, doc)
    out_p, _ = sheet.render_sheet(con_path, tmp_path / 'sheet.txt')
    lines = out_p.read_text(encoding='utf-8').splitlines()
    assert [ln for ln in lines if ln.startswith('Delivery:')] == [expected_line]


def test_sheet_omits_delivery_line_when_delivery_omitted(tmp_path):
    out_p, _ = sheet.render_sheet(PRELOAD / 'contract.yaml', tmp_path / 'sheet.txt')
    rendered = out_p.read_text(encoding='utf-8')
    assert not any(ln.startswith('Delivery:') for ln in rendered.splitlines())
    assert rendered == (PRELOAD / 'sheet.txt').read_text(encoding='utf-8')


_STOCK_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
_RUN1_COMMIT = '1111111111111111111111111111111111111111'
_RUN2_COMMIT = '2222222222222222222222222222222222222222'


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding='utf-8'))


def test_default_target_preserved_and_schemas_validate_sha256_strictly():
    res_mod = _run_py('-c', 'import sys; sys.path.insert(0, "system-ontology/compiler"); import intent_compile as ic; print(ic.DEFAULT_TARGET)')
    assert res_mod.returncode == 0, res_mod.stderr
    assert res_mod.stdout.strip() == 'spec/muse-spark-open-on-dgx-spark/target'

    c_schema = _load_json(COMPILER_DIR / 'references' / 'contract.schema.json')
    f_schema = _load_json(REPO_ROOT / 'jiuwenswarm' / 'factory' / 'schemas' / 'intent-contract-2.schema.json')
    assert f_schema['properties']['delivery']['minProperties'] == 1

    base = _load_yaml(PRELOAD / 'contract.yaml')
    bad_digest = copy.deepcopy(base)
    bad_digest['subject']['model']['pack_manifest_sha256'] = 'not-a-sha256'
    assert list(jsonschema.Draft202012Validator(c_schema).iter_errors(bad_digest))
    assert list(jsonschema.Draft202012Validator(f_schema).iter_errors(bad_digest))

    bad_shard_path = copy.deepcopy(base)
    bad_shard_path['subject']['model']['files'] = [{'name': '/etc/shard.gguf', 'sha256': 'a' * 64}]
    assert list(jsonschema.Draft202012Validator(c_schema).iter_errors(bad_shard_path))


def test_run3_pack_fail_closed_exit_2_without_writing_files(tmp_path):
    for label, flags, text in (
        ('unknown', ['--pack', 'unknown-pack-999', '--reference-pack', 'uniform-iq2-xs'], None),
        ('duplicate', ['--pack', 'bpw25', '--pack', 'BPW2.5', '--reference-pack', 'uniform-iq2-xs'], None),
        ('collision', ['--pack', 'bpw25', '--pack', 'uniform-iq2-xs', '--reference-pack', 'uniform-iq2-xs'], None),
        ('count-mismatch', ['--pack', 'bpw25', '--pack', 'headroom-down-iq3', '--reference-pack', 'uniform-iq2-xs', '--delivery-count', '3'], None),
        ('muse-target-mimo-packs', ['--target', 'spec/muse-spark-open-on-dgx-spark/target', '--pack', 'bpw25', '--pack', 'headroom-down-iq3'], 'Compare packs on DGX Spark.'),
        ('muse-single-pack', ['--target', MUSE_TARGET, '--pack', 'bpw25'], 'Compare packs on DGX Spark.'),
        ('muse-custom-label', ['--target', MUSE_TARGET, '--pack', json.dumps({
            'pack_id': 'bpw25', 'label': 'Treatment B', 'arm': 'cand_bpw25',
        })], 'Compare packs on DGX Spark.'),
        ('muse-text-mimo-packs', ['--pack', 'bpw25', '--pack', 'headroom-down-iq3'], 'Optimize Muse Spark Open NVFP4 decode on DGX Spark.'),
    ):
        work = tmp_path / f'fail_{label}'
        proc = _run_py(
            str(COMPILER_CLI), 'ground',
            '--text', text or 'Compare staged MiMo-V2.6-Flash-MOPD packs against Uniform IQ2_XS.',
            '--out-dir', str(work), *flags,
        )
        assert proc.returncode == 2, (label, proc.returncode, proc.stdout, proc.stderr)
        clar = json.loads(proc.stderr)
        assert clar['disposition'] == 'clarification'
        if 'muse-' in label:
            assert clar['kind'] == 'pack_mismatch'
        assert not (work / 'meta.json').exists()
        assert not (work / 'ground.yaml').exists()
        assert not (work / 'request.json').exists()


@pytest.mark.parametrize('bad_count', [True, False, 2.5, '2'])
def test_ground_rejects_non_integer_delivery_count(tmp_path, bad_count):
    work = tmp_path / 'bad_cnt_work'
    req_file = tmp_path / 'bad_cnt.json'
    req_file.write_text(json.dumps({
        'description': 'Optimize MiMo-V2.6-Flash-MOPD Uniform IQ2_XS on DGX Spark.',
        'target': {'model': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS', 'hardware': 'NVIDIA DGX Spark'},
        'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': _STOCK_REV},
        'delivery_count': bad_count,
    }), encoding='utf-8')
    proc = _run_py(str(COMPILER_CLI), 'ground', '--input', str(req_file), '--out-dir', str(work))
    assert proc.returncode != 0
    assert not work.exists()


def test_ungrounded_stock_reference_rejected_in_decision_and_contract(tmp_path):
    fake_ref = 'labreq-hallucinated-999'
    decision = copy.deepcopy(_PRELOAD_DECISION)
    decision['arms']['stock_report_ref'] = fake_ref
    _, request, decision_path, contract, check = _stage_work(tmp_path, 'invented-baseline', decision)
    ok, findings = asm.assemble_contract(ONTO_DIR, MUSE_TARGET, request, decision_path, contract)
    assert not ok and any('/measurement/stock_report_ref' in msg for msg in findings)
    assert not contract.exists()

    tampered = _load_yaml(PRELOAD / 'contract.yaml')
    tampered['measurement']['stock_report_ref'] = fake_ref
    next(n for n in tampered['open']['needs'] if n['id'] == 'N-baseline')['met'] = True
    _write_yaml(contract, tampered)
    result = _run_check_core(request, contract, check)
    assert result.returncode != 0
    assert '[SOURCE] /measurement/stock_report_ref' in result.stdout


@pytest.mark.parametrize('flag', ['--pack', '--reference-pack', '--stock-report-ref',
                                  '--parent-report-ref', '--shared-stock-policy'])
def test_ground_rejects_json_array_compile_option(tmp_path, flag):
    out = tmp_path / 'work'
    result = _run_py(str(COMPILER_CLI), 'ground', '--text', 'Compare packs.', flag,
                     '[1, 2]', '--out-dir', str(out))
    assert result.returncode == 1
    assert 'JSON object' in result.stderr and 'Traceback' not in result.stderr
    assert not out.exists()


@pytest.mark.parametrize('persistent', [False, True])
def test_atomic_write_retries_permission_error(tmp_path, monkeypatch, persistent):
    write_atomic = runpy.run_path(str(COMPILER_CLI))['_write_atomic']
    target = tmp_path / 'ground.yaml'
    target.write_bytes(b'previous')
    replace = os.replace
    attempts = 0

    def busy_reader(src, dst):
        nonlocal attempts
        attempts += 1
        assert target.read_bytes() == b'previous'
        if persistent or attempts == 1:
            raise PermissionError('reader holds destination')
        return replace(src, dst)

    monkeypatch.setitem(write_atomic.__globals__, '_REPLACE_ATTEMPTS', 3)
    monkeypatch.setattr(os, 'replace', busy_reader)
    if persistent:
        with pytest.raises(PermissionError):
            write_atomic(target, 'replacement')
        assert attempts == 3 and target.read_bytes() == b'previous'
    else:
        write_atomic(target, 'replacement')
        assert attempts == 2 and target.read_bytes() == b'replacement'
    assert list(tmp_path.iterdir()) == [target]


def test_preload_assemble_omits_disposition_and_matches_committed_contract(tmp_path):
    out_c = tmp_path / 'contract.yaml'
    ok, msg = asm.assemble_contract(
        ONTO_DIR, 'spec/muse-spark-open-on-dgx-spark/target', PRELOAD / 'request.json', PRELOAD / 'decision.yaml', out_c
    )
    assert ok, msg
    assembled = _load_yaml(out_c)
    assert 'disposition' not in assembled['contract']
    sheet = tmp_path / 'sheet.txt'
    proc = _run_py(str(SCRIPTS_DIR / 'sheet_core.py'), str(out_c), str(sheet))
    assert proc.returncode == 0, proc.stderr
    for artifact in (out_c, sheet):
        # The reference blobs use LF; a Windows checkout may expand their newlines.
        expected = (PRELOAD / artifact.name).read_bytes().replace(b'\r\n', b'\n')
        assert artifact.read_bytes() == expected


def test_run1_uniform_iq2xs_grounded_cli_and_planner_admission(tmp_path):
    work = tmp_path / 'run1'
    req_file = tmp_path / 'run1_in.json'
    req_file.write_text(json.dumps({
        'origin': 'test-run1',
        'description': 'For MiMo-V2.6-Flash-MOPD Uniform IQ2_XS on DGX Spark, add prefix token reuse reporting and expert weight caching enabled by default with separate opt-outs while keeping greedy parity.',
        'target': {'model': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS', 'hardware': 'NVIDIA DGX Spark'},
        'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': _STOCK_REV, 'stock_revision': _STOCK_REV},
        'features': [
            {'name': 'prefix_token_reuse_reporting', 'default_on': True, 'opt_out': '--no-prefix-reuse-report'},
            {'name': 'gpu_expert_cache_fill', 'default_on': True, 'opt_out': '--no-expert-cache-fill'},
        ],
    }), encoding='utf-8')
    grd = _run_py(
        str(COMPILER_CLI), 'ground', '--input', str(req_file), '--id', 'mimo-run1-iq2xs',
        '--stock-report-ref', json.dumps({'report_id': 'labreq-b8f7defe8bf3b86e776e7dce', 'digest': '1' * 64}),
        '--delivery-mode', 'source_only', '--delivery-count', '1', '--out-dir', str(work),
    )
    assert grd.returncode == 0, grd.stderr
    meta = _load_json(work / 'meta.json')
    ground_doc = _load_yaml(work / 'ground.yaml')
    assert meta['grounding']['pack_id'] == 'uniform-iq2-xs'
    assert ground_doc['grounding']['physical_target'] == 'tpc-spark-001'
    assert len(ground_doc['grounding']['model']['files']) == 2

    dec = {
        'schema': 'intent.decision/1', 'request_id': 'mimo-run1-iq2xs',
        'objective': {'kind': 'change', 'in_target_terms': {'changes': [{'part': 'prefix-reuse'}, {'part': 'expert-cache'}], 'observed_by': 'c-ttft'}},
        'scope': {'parts': [
            {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Report reused prompt tokens with default-on and opt-out.'},
            {'node_type': 'expert-cache', 'role': 'changed', 'why': 'Warm expert cache on GPU.'},
            {'node_type': 'state-pool', 'role': 'relied_on', 'why': 'Preserves prompt KV state.'},
        ]},
        'arms': {
            'list': [
                {'id': 'stock', 'role': 'stock', 'is': 'Unmodified stock llama.cpp at 9048bad8 with Uniform IQ2_XS.', 'settings': 'Unchanged stock engine with deterministic greedy settings.'},
                {'id': 'candidate', 'role': 'candidate', 'from': 'stock', 'is': 'Combined candidate with prefix reuse reporting and expert cache enabled.', 'settings': 'Combined candidate with both features default-on and independent opt-outs.'},
            ],
            'held_equal': ['Identical Uniform IQ2_XS shard digests on tpc-spark-001.'],
        },
        'not_observed': [{'requirement': 'c-mem', 'because': 'Tracked via c-peak.'}, {'requirement': 'c-context', 'because': 'Fixed ctx=4096.'}],
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Provide combined source patch adding prefix token reuse reporting and expert cache.',
             'from': {'origin': 'kind', 'item': 'SOURCE', 'quote': 'add prefix token reuse reporting and expert weight caching enabled by default with separate opt-outs'},
             'deliverable': {'kind': 'source_change'}, 'arms': ['candidate'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Combined patch compiles cleanly and preserves independent opt-outs.', 'instrument': 'git diff inspector'}},
            {'id': 'O2', 'form': 'invariant', 'statement': 'Greedy output tokens match matched stock arm bit-for-bit.',
             'from': {'origin': 'output_level'}, 'observe': 'greedy output tokens across stock and candidate',
             'arms': ['stock', 'candidate'], 'level': 'bit_exact', 'judged_by': 'comparison',
             'verdict': {'rule': 'Token stream matches stock under allowed transformations.', 'instrument': 'token comparator'}, 'depends_on': ['O1']},
            {'id': 'O3', 'form': 'bound', 'statement': 'Warm c-ttft improves below stock arm.',
             'from': {'origin': 'kind', 'item': 'ACTS', 'quote': 'add prefix token reuse reporting and expert weight caching enabled by default with separate opt-outs'},
             'observe': 'c-ttft, c-decode, and c-peak between candidate and stock',
             'bound': {'relation': 'below_ref', 'basis': 'relative_to_ref', 'quantity': 'ttft', 'against': 'stock'},
             'arms': ['candidate', 'stock'], 'judged_by': 'comparison',
             'verdict': {'rule': 'Warm c-ttft improves below stock and features activate.', 'instrument': 'spark streaming harness'}, 'depends_on': ['O1']},
            {'id': 'O4', 'form': 'provide', 'statement': 'Provide per-arm evidence covering c-ttft, c-decode, and c-peak.',
             'from': {'origin': 'kind', 'item': 'EVIDENCE'}, 'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-ttft', 'c-decode', 'c-peak']},
             'arms': ['stock', 'candidate'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Evidence records cover both arms and observed metrics.', 'instrument': 'evidence validator'}, 'depends_on': ['O1']},
        ],
    }
    dec['obligations'][2]['depends_on'].append('N-baseline')
    _write_yaml(work / 'decision.yaml', dec)
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0, ver.stdout + ver.stderr

    contract = _load_yaml(work / 'contract.yaml')
    assert contract['contract']['disposition'] == 'resolved'
    assert contract['contract']['state'] == 'accepted'
    assert 'Disposition: resolved' in (work / 'sheet.txt').read_text(encoding='utf-8')
    meas = contract['measurement']
    assert meas['shared_stock_policy']['stock_arm'] == 'stock'
    assert meas['shared_stock_policy'] == req.provenance_info(contract)['shared_stock_policy']
    assert meas['shared_stock_policy']['owner'] == 'lab_manager'
    assert meas['shared_stock_policy']['measure_once_on_miss'] is True
    assert meas['stock_report_ref']['report_id'] in meas['reference_evidence']
    assert next(n for n in contract['open']['needs'] if n['id'] == 'N-baseline')['met'] is True
    assert contract['subject']['machine']['physical_target'] == 'tpc-spark-001'
    assert contract['subject']['model']['pack_id'] == 'uniform-iq2-xs'
    assert len(contract['subject']['model']['files']) == 2
    assert len(contract['objective']['features']) == 2
    assert req.problems(contract) == []
    assert req.grounding_problems(contract) == []
    assert ai_planner.admit_contract(contract)['admitted'] is True
    sheet_txt = (work / 'sheet.txt').read_text(encoding='utf-8')
    assert 'Physical target: tpc-spark-001' in sheet_txt
    assert 'Pack: id=uniform-iq2-xs' in sheet_txt
    assert 'Features:' in sheet_txt

    # Tampered contract negative checks: bad disposition, non-exempt --flag, tampered digest
    tampered = copy.deepcopy(contract)
    tampered['subject']['model']['pack_manifest_sha256'] = '0' * 64
    _write_yaml(work / 'tampered.yaml', tampered)
    chk = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'tampered.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk.returncode != 0
    assert '[SOURCE]' in chk.stdout

    leaked = copy.deepcopy(contract)
    leaked['obligations'][0]['statement'] += ' via --no-prefix-reuse-report flag'
    _write_yaml(work / 'leaked.yaml', leaked)
    chk_leak = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'leaked.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk_leak.returncode != 0
    assert '[FORBIDDEN]' in chk_leak.stdout

    legacy_arms = copy.deepcopy(contract)
    legacy_arms['objective']['in_target_terms']['optional'] = True
    legacy_arms['measurement']['arms'] = [
        {'id': 'reference', 'is': 'the engine at the pinned revision, unchanged', 'settings': 'Unchanged stock engine.'},
        {'id': 'off', 'is': 'the engine with the change built in and the feature switched off', 'settings': 'Opt-out settings active.'},
        {'id': 'on', 'is': 'the engine with the change built in and the feature switched on', 'settings': 'Both features active.'},
        {'id': 'on-prefix-reuse', 'is': 'the engine with the changes built in and only the prefix-reuse feature switched on', 'settings': 'Prefix reuse active only.'},
    ]
    _write_yaml(work / 'legacy_arms.yaml', legacy_arms)
    chk_leg = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'legacy_arms.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk_leg.returncode != 0
    assert '[DELIVERY]' in chk_leg.stdout

    # Optional role-tagged grounded delivery (even with "independently" wording) omits solo on-* arms and admits cleanly.
    opt_dir = tmp_path / 'run1_opt_alone'
    opt_in = tmp_path / 'run1_opt_in.json'
    opt_req = copy.deepcopy(_load_json(req_file))
    opt_req['description'] = (
        'For MiMo-V2.6-Flash-MOPD Uniform IQ2_XS on DGX Spark, add prefix token reuse reporting and expert weight caching '
        'enabled by default with separate opt-outs so each can be disabled independently while keeping greedy parity.'
    )
    opt_in.write_text(json.dumps(opt_req), encoding='utf-8')
    opt_grd = _run_py(
        str(COMPILER_CLI), 'ground', '--input', str(opt_in), '--id', 'mimo-run1-opt',
        '--delivery-mode', 'source_only', '--delivery-count', '1', '--out-dir', str(opt_dir),
    )
    assert opt_grd.returncode == 0, opt_grd.stderr
    opt_dec = copy.deepcopy(dec)
    opt_dec['request_id'] = 'mimo-run1-opt'
    opt_dec['objective']['in_target_terms']['optional'] = True
    opt_dec['obligations'][1]['depends_on'] = ['O1', 'N-baseline']
    opt_dec['obligations'][2] = {
        'id': 'O3', 'form': 'bound', 'statement': 'Combined candidate activates prefix reuse reporting and expert caching over stock.',
        'from': {'origin': 'kind', 'item': 'OPT-ON', 'quote': 'add prefix token reuse reporting and expert weight caching enabled by default'},
        'observe': 'prefix reuse report count and expert cache fill telemetry across stock and candidate',
        'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'decode_rate', 'against': 'stock'},
        'arms': ['candidate', 'stock'], 'judged_by': 'comparison',
        'verdict': {'rule': 'Features activate when enabled and improve over stock.', 'instrument': 'spark streaming harness'}, 'depends_on': ['O1', 'N-baseline'],
    }
    opt_dec['obligations'].append({
        'id': 'O5', 'form': 'invariant', 'statement': 'With all feature opt-outs switched off, candidate matches stock greedy output.',
        'from': {'origin': 'kind', 'item': 'OPT-OFF'}, 'observe': 'greedy output tokens with feature opt-outs active against stock',
        'arms': ['candidate', 'stock'], 'judged_by': 'comparison',
        'verdict': {'rule': 'Opt-outs restore stock greedy behavior bit-for-bit.', 'instrument': 'token comparator'}, 'depends_on': ['O1', 'N-baseline'],
    })
    _write_yaml(opt_dir / 'decision.yaml', opt_dec)
    opt_ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(opt_dir))
    assert opt_ver.returncode == 0, opt_ver.stdout + opt_ver.stderr
    opt_con = _load_yaml(opt_dir / 'contract.yaml')
    assert req.problems(opt_con) == []
    assert ai_planner.admit_contract(opt_con)['admitted'] is True


def test_run2_parent_provenance_cli_and_negative_refusals(tmp_path):
    work = tmp_path / 'run2'
    req_file = tmp_path / 'run2_in.json'
    req_file.write_text(json.dumps({
        'origin': 'test-run2',
        'description': 'Build on accepted Run 1 MiMo-V2.6-Flash-MOPD Uniform IQ2_XS engine on DGX Spark and fork two lanes preserving inherited Run 1 features.',
        'target': {'model': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS', 'hardware': 'NVIDIA DGX Spark'},
        'source': {'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': _RUN1_COMMIT, 'stock_revision': _STOCK_REV},
        'provenance': {
            'stock_revision': _STOCK_REV,
            'parent': {
                'commit': _RUN1_COMMIT, 'tree': '9' * 40, 'run_id': 'run1-mimo-iq2xs-001', 'arm_id': 'run1_parent',
                'report_ref': {'report_id': 'labreq-run1-accepted', 'digest': '2' * 64},
                'inherited_features': ['prefix_token_reuse_reporting', 'gpu_expert_cache_fill'],
                'inherited_opt_outs': ['--no-prefix-reuse-report', '--no-expert-cache-fill'],
            },
        },
    }), encoding='utf-8')
    grd = _run_py(
        str(COMPILER_CLI), 'ground', '--input', str(req_file), '--id', 'mimo-run2-two-lanes',
        '--stock-report-ref', json.dumps({'report_id': 'labreq-b8f7defe8bf3b86e776e7dce', 'digest': '1' * 64}),
        '--shared-stock-policy', 'reuse_compatible_or_measure_once',
        '--delivery-mode', 'source_only', '--delivery-count', '2', '--out-dir', str(work),
    )
    assert grd.returncode == 0, grd.stderr
    dec = {
        'schema': 'intent.decision/1', 'request_id': 'mimo-run2-two-lanes',
        'objective': {'kind': 'change', 'in_target_terms': {'changes': [{'part': 'expert-fetch'}, {'part': 'prefix-reuse'}], 'observed_by': 'c-decode'}},
        'scope': {'parts': [
            {'node_type': 'expert-fetch', 'role': 'changed', 'why': 'Predict experts on decode lane.'},
            {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Retain prefixes on TTFT lane.'},
            {'node_type': 'state-pool', 'role': 'relied_on', 'why': 'Preserves KV state.'},
        ]},
        'arms': {
            'list': [
                {'id': 'stock', 'role': 'stock', 'is': 'Matched stock engine at 9048bad8.', 'settings': 'Stock engine at 9048bad8.'},
                {'id': 'run1_parent', 'role': 'parent', 'from': 'stock', 'is': 'Accepted Run 1 combined engine parent.', 'settings': 'Run 1 parent commit with inherited features.'},
                {'id': 'decode_lane', 'role': 'candidate', 'from': 'run1_parent', 'is': 'Decode lane variant.', 'settings': 'Decode lane inheriting Run 1 features.'},
                {'id': 'ttft_lane', 'role': 'candidate', 'from': 'run1_parent', 'is': 'TTFT lane variant.', 'settings': 'TTFT lane inheriting Run 1 features.'},
            ],
            'held_equal': ['Uniform IQ2_XS pack on tpc-spark-001, greedy seed 1234.'],
        },
        'not_observed': [{'requirement': 'c-mem', 'because': 'Tracked via c-peak.'}, {'requirement': 'c-context', 'because': 'Fixed ctx=4096.'}],
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Provide two distinct source lanes built on Run 1 parent commit.',
             'from': {'origin': 'kind', 'item': 'SOURCE', 'quote': 'fork two lanes preserving inherited Run 1 features'},
             'deliverable': {'kind': 'source_change'}, 'arms': ['decode_lane', 'ttft_lane'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Two distinct source diffs apply atop Run 1 parent.', 'instrument': 'git diff inspector'}, 'depends_on': ['N-desc']},
            {'id': 'O2', 'form': 'invariant', 'statement': 'Greedy token parity holds across stock, parent, and candidate lanes.',
             'from': {'origin': 'output_level'}, 'observe': 'greedy tokens across all four arms',
             'arms': ['stock', 'run1_parent', 'decode_lane', 'ttft_lane'], 'level': 'bit_exact', 'judged_by': 'comparison',
             'verdict': {'rule': 'Parity holds against stock and parent.', 'instrument': 'token comparator'}, 'depends_on': ['O1']},
            {'id': 'O3', 'form': 'bound', 'statement': 'Lanes improve target metrics over Run 1 parent.',
             'from': {'origin': 'kind', 'item': 'ACTS', 'quote': 'fork two lanes preserving inherited Run 1 features'},
             'observe': 'c-decode, c-ttft, and c-peak across all four arms',
             'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'decode_rate', 'against': 'run1_parent'},
             'arms': ['decode_lane', 'ttft_lane', 'run1_parent', 'stock'], 'judged_by': 'comparison',
             'verdict': {'rule': 'Measurable directional improvement over Run 1 parent.', 'instrument': 'spark harness'}, 'depends_on': ['O1']},
            {'id': 'O4', 'form': 'provide', 'statement': 'Provide per-arm evidence covering c-decode, c-ttft, and c-peak.',
             'from': {'origin': 'kind', 'item': 'EVIDENCE'}, 'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-decode', 'c-ttft', 'c-peak']},
             'arms': ['stock', 'run1_parent', 'decode_lane', 'ttft_lane'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Evidence covers all four arms and observed metrics.', 'instrument': 'evidence validator'}, 'depends_on': ['O1']},
        ],
    }
    _write_yaml(work / 'decision.yaml', dec)
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0, ver.stdout + ver.stderr
    contract = _load_yaml(work / 'contract.yaml')
    assert req.problems(contract) == []
    assert req.grounding_problems(contract) == []
    assert ai_planner.admit_contract(contract)['admitted'] is True
    assert 'Provenance:' in (work / 'sheet.txt').read_text(encoding='utf-8')

    short = _run_py(str(COMPILER_CLI), 'ground', '--input', str(req_file), '--parent-commit',
                    _RUN1_COMMIT[:8], '--out-dir', str(tmp_path / 'short'))
    assert short.returncode == 1 and 'complete pinned engine revision' in short.stderr
    assert not (tmp_path / 'short').exists()
    shortened = copy.deepcopy(contract)
    shortened['provenance']['parent']['commit'] = _RUN1_COMMIT[:8]
    _write_yaml(work / 'short.yaml', shortened)
    checked = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract',
                      str(work / 'short.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert checked.returncode != 0 and '[PROVENANCE]' in checked.stdout
    assert ai_planner.admit_contract(shortened)['admitted'] is False

    bad_parent = copy.deepcopy(contract)
    bad_parent['provenance']['parent']['commit'] = _STOCK_REV
    _write_yaml(work / 'bad_parent.yaml', bad_parent)
    chk = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'bad_parent.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk.returncode != 0
    assert '[PROVENANCE]' in chk.stdout or '[SOURCE]' in chk.stdout

    no_sr = copy.deepcopy(contract)
    del no_sr['subject']['engine']['stock_revision']
    _write_yaml(work / 'no_sr.yaml', no_sr)
    chk_sr = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'no_sr.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk_sr.returncode != 0
    assert '[SOURCE]' in chk_sr.stdout

    # Symmetric normalization: sha256:-prefixed parent source_digest and string feature items round-trip cleanly.
    sym_dir = work / 'sym'
    sym_dir.mkdir()
    sym_req = copy.deepcopy(_load_json(work / 'request.json'))
    sym_req['grounding']['provenance']['parent']['source_digest'] = 'sha256:' + '4' * 64
    sym_req['features'] = ['prefix_token_reuse_reporting']
    (sym_dir / 'request.json').write_text(json.dumps(sym_req), encoding='utf-8')
    shutil.copy2(work / 'decision.yaml', sym_dir / 'decision.yaml')
    sym_out = sym_dir / 'contract.yaml'
    ok, msg = asm.assemble_contract(ONTO_DIR, contract['basis']['target']['spec'], sym_dir / 'request.json', sym_dir / 'decision.yaml', sym_out)
    assert ok, msg
    chk_sym = _run_py(str(CHECK_CORE), '--request', str(sym_dir / 'request.json'), '--contract', str(sym_out), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk_sym.returncode == 0, chk_sym.stdout + chk_sym.stderr


def test_run3_multipack_routes_cli_and_distinct_reference_admission(tmp_path):
    work = tmp_path / 'run3'
    grd = _run_py(
        str(COMPILER_CLI), 'ground',
        '--text', 'Take the best working Run 2 llama.cpp engine on DGX Spark and compare three MiMo-V2.6-Flash-MOPD packs (headroom-gate-up-mxfp4, bpw25, headroom-down-iq3) with Uniform IQ2_XS separate as reference.',
        '--id', 'mimo-run3-pack-routes',
        '--pack', 'headroom-gate-up-mxfp4', '--pack', 'bpw25', '--pack', 'headroom-down-iq3',
        '--reference-pack', 'uniform-iq2-xs',
        '--revision', _RUN2_COMMIT, '--parent-commit', _RUN2_COMMIT, '--parent-run', 'run2-winner-decode',
        '--parent-engine-identity', f'llama.cpp@{_RUN2_COMMIT[:12]}',
        '--physical-target', 'waterloo-spark-001',
        '--shared-stock-policy', 'reuse_compatible_or_measure_once',
        '--delivery-mode', 'source_only', '--delivery-count', '3',
        '--out-dir', str(work),
    )
    assert grd.returncode == 0, grd.stderr
    dec = {
        'schema': 'intent.decision/1', 'request_id': 'mimo-run3-pack-routes',
        'objective': {'kind': 'deliver', 'in_target_terms': {'items': ['reproducible_container', 'benchmark_report', 'replayable_run_artifacts']}},
        'scope': {'parts': []},
        'arms': {
            'list': [
                {'id': 'uniform_iq2_xs_ref', 'role': 'cross_quant_reference', 'pack': 'uniform-iq2-xs', 'is': 'Run 2 engine on Uniform IQ2_XS reference pack.', 'settings': 'Fixed Run 2 engine on uniform-iq2-xs.'},
                {'id': 'gate_up_mxfp4', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'headroom-gate-up-mxfp4', 'is': 'Run 2 engine on headroom-gate-up-mxfp4.', 'settings': 'Fixed Run 2 engine on headroom-gate-up-mxfp4.'},
                {'id': 'bpw25', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'bpw25', 'is': 'Run 2 engine on bpw25.', 'settings': 'Fixed Run 2 engine on bpw25.'},
                {'id': 'down_iq3', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'headroom-down-iq3', 'is': 'Run 2 engine on headroom-down-iq3.', 'settings': 'Fixed Run 2 engine on headroom-down-iq3.'},
            ],
            'held_equal': ['Fixed Run 2 engine commit across all four pack routes, 108 GiB cgroup cap.'],
        },
        'not_observed': [{'requirement': 'c-mem', 'because': 'Tracked via c-peak.'}, {'requirement': 'c-context', 'because': 'Fixed ctx=4096.'}],
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Package reproducible container handoff descriptor across three pack routes.',
             'from': {'origin': 'kind', 'item': 'ITEM'}, 'deliverable': {'kind': 'container', 'named': 'reproducible_container'},
             'arms': ['gate_up_mxfp4', 'bpw25', 'down_iq3'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Handoff pins Run 2 engine and immutable packs.', 'instrument': 'handoff inspector'}},
            {'id': 'O2', 'form': 'provide', 'statement': 'Deliver comparison report against separate Uniform IQ2_XS reference.',
             'from': {'origin': 'kind', 'item': 'ITEM'}, 'deliverable': {'kind': 'report', 'named': 'benchmark_report'},
             'arms': ['uniform_iq2_xs_ref', 'gate_up_mxfp4', 'bpw25', 'down_iq3'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Report covers all routes against reference.', 'instrument': 'report checker'}},
            {'id': 'O3', 'form': 'provide', 'statement': 'Deliver replayable run artifacts for three staged packs.',
             'from': {'origin': 'kind', 'item': 'ITEM'}, 'deliverable': {'kind': 'prepared_model_files', 'named': 'replayable_run_artifacts'},
             'arms': ['gate_up_mxfp4', 'bpw25', 'down_iq3'], 'judged_by': 'inspection',
             'verdict': {'rule': 'All manifests match catalog.', 'instrument': 'manifest verifier'}},
            {'id': 'O4', 'form': 'provide', 'statement': 'Provide per-arm benchmark evidence covering c-ttft, c-decode, and c-peak.',
             'from': {'origin': 'kind', 'item': 'EVIDENCE'}, 'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-ttft', 'c-decode', 'c-peak']},
             'arms': ['uniform_iq2_xs_ref', 'gate_up_mxfp4', 'bpw25', 'down_iq3'], 'judged_by': 'inspection',
             'verdict': {'rule': 'Evidence covers all four packs and observed metrics.', 'instrument': 'evidence validator'}},
        ],
    }
    _write_yaml(work / 'decision.yaml', dec)
    ver = _run_py(str(COMPILER_CLI), 'verify', '--work-dir', str(work))
    assert ver.returncode == 0, ver.stdout + ver.stderr
    contract = _load_yaml(work / 'contract.yaml')
    assert [p['pack_id'] for p in contract['subject']['model']['packs']] == ['headroom-gate-up-mxfp4', 'bpw25', 'headroom-down-iq3']
    assert contract['subject']['model']['reference_pack']['pack_id'] == 'uniform-iq2-xs'
    assert contract['subject']['machine']['physical_target'] == 'waterloo-spark-001'
    assert req.problems(contract) == []
    assert req.grounding_problems(contract) == []
    assert ai_planner.admit_contract(contract)['admitted'] is True
    sheet_txt = (work / 'sheet.txt').read_text(encoding='utf-8')
    assert 'Reference pack: uniform-iq2-xs' in sheet_txt
    assert 'Pack route: headroom-gate-up-mxfp4' in sheet_txt

    collide = copy.deepcopy(contract)
    collide['subject']['model']['packs'][0]['pack_id'] = 'uniform-iq2-xs'
    _write_yaml(work / 'collide.yaml', collide)
    chk = _run_py(str(CHECK_CORE), '--request', str(work / 'request.json'), '--contract', str(work / 'collide.yaml'), '--ontology', str(ONTO_DIR), '--quiet')
    assert chk.returncode != 0
    assert '[SOURCE]' in chk.stdout


@pytest.mark.parametrize('flag,value', [
    ('--parent-report-ref', json.dumps({'note': r'Z:\example\secret', 'id': 'parent'})),
    ('--stock-report-ref', json.dumps({'note': '/mnt/example/a', 'id': 'stock'})),
    ('--physical-target', '/etc/example/config'),
])
def test_ground_rejects_paths_in_grounding_payload(tmp_path, flag, value):
    work = tmp_path / 'ground'
    proc = _run_py(str(COMPILER_CLI), 'ground', '--text', 'Improve inference', flag, value, '--out-dir', str(work))
    assert proc.returncode == 1 and 'host path' in proc.stderr
    assert 'Traceback' not in proc.stderr and not work.exists()
