"""Seam properties: the Planner must take what the Intent Compiler produces, as the compiler defines it.

Inputs are compiler-produced ``intent.contract/2`` documents (compiler examples, the verified MiMo
pure-build contract from the Dec 2 Studio run) and generated variations of their free text. Each
test states one rule about how the Planner reads them.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import random

import pytest
import yaml

from jiuwenswarm.factory import ai_planner, plan_catalog, plan_compile, plan_ir, plan_select, requirements as req
from jiuwenswarm.factory.contract_v2 import resolve
from jiuwenswarm.factory.lab_manager import contract_view
from tests.factory.test_intent_compiler_invariants import (
    PRELOAD,
    base_preload_decision,
    load_yaml,
    run_cli,
)

ROOT = Path(__file__).resolve().parents[2]
COMPILER_EXAMPLES = ROOT / 'system-ontology' / 'compiler' / 'examples'
DEMO = COMPILER_EXAMPLES / 'muse-nvfp4-task-input-demo' / 'contract.yaml'
MIMO = Path(__file__).resolve().parent / 'fixtures' / 'mimo-pure-build-delivery.contract.yaml'

REQUEST_FRAGMENTS = [
    '-m /fixture.gguf -ngl 99 -c 128', '--ctx-size 16384', 'stories260K.gguf', 'expert routing profile',
    'cache size pareto', 'runtime event recorder', 'wait_for_report false.', '模型 预载',
]


@pytest.fixture(scope='module')
def catalog():
    return plan_catalog.load()


def _compiler_examples() -> list[Path]:
    return sorted(COMPILER_EXAMPLES.glob('*/contract.yaml'))


# ---------------------------------------------------------------------------
# Every contract the compiler verifies is accepted by Planner intake
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('path', _compiler_examples() + [MIMO], ids=lambda p: p.parent.name if p.name == 'contract.yaml' else p.stem)
def test_compiler_contracts_pass_planner_intake(path):
    assert req.problems(load_yaml(path)) == []


@pytest.mark.parametrize('kind', ['change', 'deliver'])
def test_source_only_projection_preserves_verification_obligations(kind):
    document = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'source-update', 'version': 1},
        'objective': {'kind': kind, 'request': 'Update the engine and deliver a source patch.'},
        'subject': {'engine': {'name': 'llama.cpp', 'revision': '9048bad8'}},
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Deliver the source patch.'},
            {'id': 'O2', 'form': 'invariant', 'statement': 'Preserve the public engine API.'},
        ],
    }
    assert req.problems(document) == []
    projected = req.contract_of(document)
    expected = {ob['id']: ob['statement'] for ob in document['obligations']}
    assert req.contract_ids(projected)['checks'] == expected
    assert projected['scope']['source_only'] is True
    assert 'measurement' not in projected and 'workload' not in projected
    assert resolve(projected, {}) == {'argv': [], 'env': {}, 'requests': []}
    assert all(check['applies_to'] == [] for check in projected['correctness']['checks'])
    view = contract_view(projected)
    assert view['arms'] == [] and view['metrics'] == {} and view['requests'] == []
    assert {key: check['does'] for key, check in view['checks'].items()} == expected


@pytest.mark.parametrize('seed', range(4))
def test_freshly_verified_contracts_pass_planner_intake(tmp_path, seed):
    rng = random.Random(seed)
    text = load_yaml(PRELOAD / 'request.json')['description'] + ' ' + ' '.join(rng.sample(REQUEST_FRAGMENTS, 3))
    work = tmp_path / 'w'
    assert run_cli('ground', '--text', text, '--id', 'muse-nvfp4-preload', '--out-dir', str(work)).returncode == 0
    (work / 'decision.yaml').write_text(yaml.safe_dump(base_preload_decision(), sort_keys=False, allow_unicode=True),
                                        encoding='utf-8')
    v = run_cli('verify', '--work-dir', str(work))
    assert v.returncode == 0, v.stdout
    assert req.problems(load_yaml(work / 'contract.yaml')) == []


# ---------------------------------------------------------------------------
# Operational notes are context, never out-of-scope exclusions (#40 item 4)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('seed', range(6))
def test_operational_notes_never_become_scope_exclusions(seed):
    rng = random.Random(seed)
    doc = load_yaml(rng.choice(_compiler_examples() + [MIMO]))
    notes = [f'Use factory.builder.submit with target spark-gb10 and deadline {rng.randint(60, 3000)}.',
             f'Launch with {rng.choice(REQUEST_FRAGMENTS)} and limits memory_bytes {rng.randint(1, 9)}073741824.',
             'Deliver produces a lab_request and awaits the verified report.'][:rng.randint(1, 3)]
    doc.setdefault('execution_constraints', {'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec']})
    doc['execution_constraints']['operational_notes'] = notes
    contract = req.contract_of(doc)
    excludes = json.dumps(contract['scope'].get('excludes') or [], ensure_ascii=False)
    assert not any(n[:40] in excludes for n in notes)
    assert all(any(n[:40] in p for p in contract['provenance']['notes']) for n in notes)


# ---------------------------------------------------------------------------
# A contract with no changed parts binds no code-changing capsule (#40 item 3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('seed', range(6))
def test_no_changed_parts_binds_no_code_changing_capsule(catalog, seed):
    rng = random.Random(seed)
    doc = load_yaml(MIMO)
    doc['objective']['request'] = (
        f"Build the stock engine for {rng.choice(['MiMo', 'Stories260K', 'Qwen3-0.6B', 'DeepSeek V4'])} and deliver it; "
        f"note {', '.join(rng.sample(REQUEST_FRAGMENTS, 3))}. No product source change."
    )
    sel = plan_select.context(doc, catalog)
    assert sel['no_code_change'] is True
    assert sel['candidates'] == []
    assert sel['cc_resolution']['resolved'] == []
    prompt = ai_planner.build_prompt(doc, sel, catalog=catalog)
    leaked = [cid for cid, cap in catalog['capsules'].items() if cap.get('realizable') and not cid.startswith('factory.')
              and cid in prompt]
    assert leaked == []


# ---------------------------------------------------------------------------
# #50 item 1: smoke-only data never reaches a node that measures every arm
# ---------------------------------------------------------------------------

FORMAL_WORDINGS = [
    'Measure TTFT and decode on speed prompts across all arms once the smoke check has passed.',
    'Measure TTFT and decode across reference, off and on arms after smoke verification succeeds.',
    'Measure every arm with the same settings as the smoke run, on the full set of speed prompts.',
    'Run the formal measurement for all arms; the smoke stage already validated the launch.',
    'Measure quality and TTFT for all arms, replacing the smoke prompts with the target workload.',
    'Measure all arms following the smoke probe, then record decode speed and quality.',
]


def test_smoke_only_data_never_reaches_a_measurement_of_all_arms(catalog):
    demo = load_yaml(DEMO)
    sel = plan_select.context(demo, catalog)
    scoped = {r['id'] for r in req.workspace_resources_info(demo) if r.get('production_eligible') is False}
    assert scoped
    # Post-build measure steps are rejected at the build-and-deliver boundary
    for i, objective in enumerate(FORMAL_WORDINGS):
        sid = f'measure_{i}'
        bad_ir = {'format': 'factory.plan-ir/1', 'preflight': [], 'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Integrate startup preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate engine.',
             'depends_on': ['integrate_residency']},
            {'id': sid, 'kind': 'measure', 'objective': objective, 'depends_on': ['build_candidate']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver.', 'depends_on': [sid]},
        ]}
        probs = plan_ir.problems(bad_ir, sel, catalog=catalog)
        assert any('lab_manager' in p for p in probs), probs

    # Clean build-and-deliver DAG never leaks smoke_only datasets to production steps
    clean_ir = {'format': 'factory.plan-ir/1', 'preflight': [], 'steps': [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
        {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
         'objective': 'Integrate startup preloader.', 'depends_on': ['inspect_engine']},
        {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate engine.',
         'depends_on': ['integrate_residency']},
        {'id': 'deliver', 'kind': 'deliver',
         'objective': 'Deliver candidate for full all-arm measurement once smoke passes.',
         'depends_on': ['build_candidate']},
    ]}
    nc, _, _ = plan_compile.compile_plan(clean_ir, sel, demo, catalog=catalog)
    for nid in ('integrate_residency', 'build_candidate', 'deliver'):
        node = next(n for n in nc['nodes'] if n['node_id'] == nid)
        bound = {i_['from'].removeprefix('contract:') for i_ in node.get('inputs', []) if i_['from'].startswith('contract:')}
        assert not (bound & scoped), (nid, sorted(bound & scoped))


# ---------------------------------------------------------------------------
# #50 item 2: "no code change" does not change which analysis capsule a step gets
# ---------------------------------------------------------------------------

def test_no_code_change_does_not_change_analysis_binding(catalog):
    sel = plan_select.context(load_yaml(MIMO), catalog)
    assert sel['no_code_change'] is True
    differences = {}
    for cid, cap in sorted(catalog['capsules'].items()):
        if not cid.startswith('analysis.'):
            continue
        step = {'id': 'measure_x', 'kind': 'measure', 'depends_on': [], 'objective': str(cap.get('summary') or cid)}
        with_flag = plan_ir._match_helper_for_step(step, catalog['capsules'], sel)
        without = plan_ir._match_helper_for_step(step, catalog['capsules'], dict(sel, no_code_change=False))
        if [c for c in with_flag if c.startswith('analysis.')] != [c for c in without if c.startswith('analysis.')]:
            differences[cid] = (with_flag, without)
    assert differences == {}


# ---------------------------------------------------------------------------
# Open means: the Planner pre-binds capsules only to parts the contract names
# ---------------------------------------------------------------------------

MIMO_IMPROVE = Path(__file__).resolve().parent / 'fixtures' / 'mimo-improve-open-means.contract.yaml'


@pytest.mark.parametrize('path', [MIMO_IMPROVE], ids=lambda p: p.stem)
def test_capsules_are_pre_bound_only_to_parts_the_contract_names(catalog, path):
    doc = load_yaml(path)
    assert req.problems(doc) == []
    named = {str(p.get('node_type')) for p in doc['scope'].get('parts') or [] if isinstance(p, dict)}
    bound_parts = set(plan_select.context(doc, catalog)['cc_resolution']['part_to_capsule'])
    assert bound_parts <= named, sorted(bound_parts - named)
