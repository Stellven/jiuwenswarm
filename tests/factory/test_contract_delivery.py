"""Behavioral tests for optional top-level ``delivery`` contract fields (Issue #115)."""
from __future__ import annotations

import copy
import os
from pathlib import Path
import shutil
import subprocess
import sys
from typing import Any

import pytest
import yaml

from jiuwenswarm.factory import requirements as req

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
    {'min_deliveries': 1, 'max_deliveries': 1}, {'min_deliveries': 16, 'max_deliveries': 16},
    {'min_deliveries': 4}, {'max_deliveries': 4},
    {'mode': 'source_only'}, {'mode': 'built'}, {'distinct': True}, {'distinct': False},
], ids=[
    'fixed-4-source-only-distinct', 'range-2-4', 'boundary-1-1', 'boundary-16-16',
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
    {'min_deliveries': 0}, {'min_deliveries': -1}, {'min_deliveries': 17},
    {'max_deliveries': 0}, {'max_deliveries': -1}, {'max_deliveries': 17},
    {'min_deliveries': True}, {'min_deliveries': False}, {'max_deliveries': True}, {'max_deliveries': False},
    {'min_deliveries': 2.5}, {'max_deliveries': 2.5},
    {'mode': 'source_change'}, {'distinct': 'yes'}, {'distinct': 1},
    None, 'source_only', ['source_only'],
], ids=[
    'min-0', 'min-neg1', 'min-17', 'max-0', 'max-neg1', 'max-17',
    'min-true', 'min-false', 'max-true', 'max-false',
    'min-float-2.5', 'max-float-2.5',
    'bad-mode', 'distinct-str', 'distinct-int',
    'delivery-null', 'delivery-str', 'delivery-list',
])
def test_invalid_delivery_rejected_at_compiler_and_factory_boundaries(tmp_path, baseline_contract, bad_delivery):
    tampered = _assert_compiler_rejects_delivery(tmp_path, baseline_contract, bad_delivery)
    factory_errs = req.problems(tampered)
    assert factory_errs and any('delivery' in e for e in factory_errs), factory_errs


@pytest.mark.parametrize('bad_delivery', [
    {'extra': 1}, {1: 'x'}, {}, {'min_deliveries': 5, 'max_deliveries': 3},
    {'min_deliveries': 2.0}, {'max_deliveries': 2.0}, {'min_deliveries': 1.0e1},
], ids=['extra-key', 'non-string-key', 'empty', 'min-gt-max', 'min-whole-float', 'max-whole-float', 'min-sci-float'])
def test_compiler_only_delivery_rejections_open_in_factory_schema(tmp_path, baseline_contract, bad_delivery):
    """Compiler rejects unknown keys, empty dicts, min > max, and whole floats;
    factory schema stays open (additionalProperties: true, no minProperties) and
    requirements.py projection/parity for min > max and whole floats is deferred per Issue #115.
    """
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
