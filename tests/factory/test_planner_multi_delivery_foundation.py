"""Day 1 foundation tests for Issue #81 (Phases 1-3).

Covers:
1. Static contract & plan checks for multi-deliver terminal graphs and direct diff/pack
   delivery without ``build_candidate``.
2. TLA+ / TLC multi-terminal ``Delivers`` model checking, standalone ``Graph.tla``
   rendering/zero-JVM parsing (including legacy scalar ``Deliver`` backward compatibility),
   and ``scheduler_handoff.reprove`` validation.
3. Explicit optional vs required CC gap splitting in ``requirements``, ``plan_select``,
   and ``ai_planner.synthesize`` (skip optional gaps with clear warnings; still block on
   required gaps).
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import (
    ai_planner,
    node_contract,
    plan_catalog,
    plan_checks,
    plan_select,
    requirements as req,
    scheduler_handoff,
    tla_check,
    tla_graph,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
STAR_CONTRACT_YAML = REPO_ROOT / 'jiuwenswarm' / 'factory' / 'requirements' / 'star-deepseek-v2.contract.yaml'


def _tlc_ready() -> bool:
    try:
        tla_check.tools()
        return True
    except tla_check.TlaUnavailable:
        return False


needs_tlc = pytest.mark.skipif(not _tlc_ready(), reason='TLC unavailable (Java 11+ and tla2tools.jar required)')


def _base_task_input(*, extra_parts: list[dict] | None = None) -> dict:
    doc = req.load(STAR_CONTRACT_YAML)
    doc = copy.deepcopy(doc)
    doc['scope'] = {
        'means': 'named',
        'parts': [
            {
                'node_type': 'residency-policy',
                'role': 'changed',
                'why': 'Add demand-driven expert weight residency cache to reduce TTFT.',
                'change': {'form_added': 'expert weight cache in host RAM'},
            },
            *(extra_parts or []),
        ],
    }
    doc['objective']['in_target_terms'] = {
        'changes': [
            {'part': 'residency-policy', 'form_added': 'expert weight cache in host RAM'},
        ],
    }
    return doc


def _two_branch_source_delivery_doc(task_input: dict, *, include_weight_pack: bool = False):
    """Build a valid 2-deliver source-only TaskGraph sharing inspect_engine and reusing the same CC."""
    known = req.ids(task_input)
    all_reqs = list(known['all_criteria'])
    cc = 'engine.build_expert_weight_cache'
    verify_tool = f'{cc}.verify'

    branch_a_outputs = [
        {'name': 'change', 'kind': 'diff', 'criteria': ['Treatment A diff off by default.']},
    ]
    branch_a_tools = [{'tool': verify_tool, 'stage': 'native CC execution', 'outputs': ['change']}]
    branch_a_cc_outputs = ['change']
    deliver_a_inputs = [
        {'name': 'change', 'from': 'integrate_a.change'},
        {'name': 'engine_map', 'from': 'inspect_engine.engine_map'},
    ]
    if include_weight_pack:
        branch_a_outputs.append(
            {'name': 'converted_pack', 'kind': 'evidence', 'criteria': ['Converted weight pack verified.']}
        )
        branch_a_tools.append({'tool': verify_tool, 'stage': 'native CC execution', 'outputs': ['converted_pack']})
        branch_a_cc_outputs.append('converted_pack')
        deliver_a_inputs.append({'name': 'converted_pack', 'from': 'integrate_a.converted_pack'})

    bind_slot = {'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'Choose from work.eligible_ccs.'}

    nodes = [
        {
            'node_id': 'inspect_engine',
            'kind': 'inspect',
            'stage': 'preliminary',
            'objective': 'Inspect pinned engine checkout and weight layout.',
            'inputs': [{'name': 'source', 'from': 'task:source'}],
            'outputs': [{'name': 'engine_map', 'kind': 'evidence', 'criteria': ['Pinned base mapped.']}],
            'work': {'eligible_ccs': ['factory.engine_inspector', 'factory.source_workbench']},
            'ccs': [],
            'slots': [dict(bind_slot)],
            'verifier': {'review': True},
            'authority_ceiling': {'effects': ['process.exec', 'workspace.read'], 'workspace': 'read'},
            'node_limits': {'turns': 10, 'time_s': 300},
            'hands_to': 'integrate_a',
        },
        {
            'node_id': 'integrate_a',
            'kind': 'integrate',
            'stage': 'preliminary',
            'objective': 'Implement treatment A using shared residency CC.',
            'predecessors': ['inspect_engine'],
            'requirement_ids': all_reqs[:1],
            'inputs': [{'name': 'engine_map', 'from': 'inspect_engine.engine_map'}],
            'outputs': branch_a_outputs,
            'work': {'eligible_ccs': [cc, 'factory.integration_skill']},
            'ccs': [{'cc': cc, 'outputs': branch_a_cc_outputs, 'checker': {'tools': branch_a_tools}}],
            'slots': [dict(bind_slot)],
            'verifier': {'review': True},
            'authority_ceiling': {'effects': ['process.exec', 'workspace.read', 'workspace.write'], 'workspace': 'write'},
            'node_limits': {'turns': 30, 'time_s': 600},
            'hands_to': 'deliver_a',
        },
        {
            'node_id': 'integrate_b',
            'kind': 'integrate',
            'stage': 'preliminary',
            'objective': 'Implement treatment B using the same residency CC.',
            'predecessors': ['inspect_engine'],
            'requirement_ids': all_reqs[:1],
            'inputs': [{'name': 'engine_map', 'from': 'inspect_engine.engine_map'}],
            'outputs': [{'name': 'change', 'kind': 'diff', 'criteria': ['Treatment B diff off by default.']}],
            'work': {'eligible_ccs': [cc, 'factory.integration_skill']},
            'ccs': [{'cc': cc, 'outputs': ['change'], 'checker': {'tools': [{'tool': verify_tool, 'stage': 'native CC execution', 'outputs': ['change']}]}}],
            'slots': [dict(bind_slot)],
            'verifier': {'review': True},
            'authority_ceiling': {'effects': ['process.exec', 'workspace.read', 'workspace.write'], 'workspace': 'write'},
            'node_limits': {'turns': 30, 'time_s': 600},
            'hands_to': 'deliver_b',
        },
        {
            'node_id': 'deliver_a',
            'kind': 'deliver',
            'stage': 'preliminary',
            'objective': 'Deliver treatment A diff and pinned base to Lab Manager.',
            'predecessors': ['inspect_engine', 'integrate_a'],
            'requirement_ids': all_reqs,
            'inputs': deliver_a_inputs,
            'outputs': [{'name': 'lab_request', 'kind': 'lab_request', 'criteria': ['Deliver treatment A diff + pinned base.']}],
            'work': {'eligible_ccs': ['factory.lab_manager']},
            'ccs': [],
            'slots': [dict(bind_slot)],
            'verifier': {'review': False},
            'authority_ceiling': {'effects': ['process.exec'], 'workspace': 'none'},
            'node_limits': {'turns': 10, 'time_s': 300},
            'hands_to': 'lab_manager',
        },
        {
            'node_id': 'deliver_b',
            'kind': 'deliver',
            'stage': 'preliminary',
            'objective': 'Deliver treatment B diff and pinned base to Lab Manager.',
            'predecessors': ['inspect_engine', 'integrate_b'],
            'requirement_ids': all_reqs,
            'inputs': [
                {'name': 'change', 'from': 'integrate_b.change'},
                {'name': 'engine_map', 'from': 'inspect_engine.engine_map'},
            ],
            'outputs': [{'name': 'lab_request', 'kind': 'lab_request', 'criteria': ['Deliver treatment B diff + pinned base.']}],
            'work': {'eligible_ccs': ['factory.lab_manager']},
            'ccs': [],
            'slots': [dict(bind_slot)],
            'verifier': {'review': False},
            'authority_ceiling': {'effects': ['process.exec'], 'workspace': 'none'},
            'node_limits': {'turns': 10, 'time_s': 300},
            'hands_to': 'lab_manager',
        },
    ]
    nc_doc = {'format': node_contract.FORMAT, 'nodes': nodes}
    plan = {
        'format': 'factory.plan/1',
        'planner': 'test.multi_delivery',
        'nodes': [
            {'node_id': n['node_id'], 'node_contract': n['node_id'], 'depends_on': list(n.get('predecessors', []))}
            for n in nodes
        ],
    }
    return nc_doc, plan


# ---------------------------------------------------------------------------
# Phase 1: node_contract & plan_checks
# ---------------------------------------------------------------------------


def test_phase1_multi_deliver_source_only_passes_static_checks():
    task_input = _base_task_input()
    nc_doc, plan = _two_branch_source_delivery_doc(task_input, include_weight_pack=True)
    cat = plan_catalog.load()

    assert node_contract.problems(nc_doc, req.contract_of(task_input), roots=cat.get('roots')) == []
    problems, _warnings = plan_checks.run(nc_doc, plan, task_input, cat)
    assert problems == []


def test_phase1_rejects_dangling_non_deliver_leaf_and_non_terminal_deliver():
    task_input = _base_task_input()
    nc_doc, _ = _two_branch_source_delivery_doc(task_input)
    cat = plan_catalog.load()

    # Dangling non-deliver leaf (turn deliver_b into build)
    dangling = copy.deepcopy(nc_doc)
    for n in dangling['nodes']:
        if n['node_id'] == 'deliver_b':
            n['kind'] = 'build'
            n['hands_to'] = 'deliver_a'
    probs = node_contract.problems(dangling, req.contract_of(task_input), roots=cat.get('roots'))
    assert any('every leaf must be a deliver node' in p for p in probs), probs

    # Non-terminal deliver (deliver_b depends on deliver_a)
    chained = copy.deepcopy(nc_doc)
    for n in chained['nodes']:
        if n['node_id'] == 'deliver_b':
            n['predecessors'].append('deliver_a')
    probs2 = node_contract.problems(chained, req.contract_of(task_input), roots=cat.get('roots'))
    assert any('every leaf must be a deliver node' in p for p in probs2), probs2


def test_phase1_join_before_build_allows_independent_branches_but_blocks_shared_sink():
    task_input = _base_task_input()
    nc_doc, _ = _two_branch_source_delivery_doc(task_input)
    by_id = {n['node_id']: n for n in nc_doc['nodes']}

    # Independent branches -> allowed without merge
    assert plan_checks.join_before_build(by_id) == []

    # Converging both parallel diffs onto the same deliver without merge -> rejected
    converged = copy.deepcopy(by_id)
    converged['deliver_a']['predecessors'].append('integrate_b')
    converged['deliver_a']['inputs'].append({'name': 'change_b', 'from': 'integrate_b.change'})
    probs = plan_checks.join_before_build(converged)
    assert len(probs) == 1 and 'shared sink(s) deliver_a' in probs[0], probs

    # Two upstream diffs merged independently by two separate branch merges before separate delivers -> allowed
    dual_merged = copy.deepcopy(by_id)
    for suffix, target_deliver in (('a', 'deliver_a'), ('b', 'deliver_b')):
        merge_id = f'merge_{suffix}'
        dual_merged[merge_id] = {
            'node_id': merge_id,
            'kind': 'integrate',
            'predecessors': ['integrate_a', 'integrate_b'],
            'inputs': [
                {'name': 'change_a', 'from': 'integrate_a.change'},
                {'name': 'change_b', 'from': 'integrate_b.change'},
            ],
            'outputs': [{'name': 'change', 'kind': 'diff'}],
        }
        dual_merged[target_deliver]['predecessors'] = ['inspect_engine', merge_id]
        dual_merged[target_deliver]['inputs'] = [
            {'name': 'change', 'from': f'{merge_id}.change'},
            {'name': 'engine_map', 'from': 'inspect_engine.engine_map'},
        ]
    assert plan_checks.join_before_build(dual_merged) == []

    # If only deliver_a merges both diffs while deliver_b consumes both directly, only deliver_b is flagged
    partial_merged = copy.deepcopy(dual_merged)
    partial_merged.pop('merge_b')
    partial_merged['deliver_b']['predecessors'] = ['inspect_engine', 'integrate_a', 'integrate_b']
    partial_merged['deliver_b']['inputs'] = [
        {'name': 'change_a', 'from': 'integrate_a.change'},
        {'name': 'change_b', 'from': 'integrate_b.change'},
        {'name': 'engine_map', 'from': 'inspect_engine.engine_map'},
    ]
    partial_probs = plan_checks.join_before_build(partial_merged)
    assert len(partial_probs) == 1 and 'shared sink(s) deliver_b' in partial_probs[0], partial_probs


def test_phase1_coverage_requires_shippable_input_per_deliver():
    task_input = _base_task_input()
    nc_doc, _ = _two_branch_source_delivery_doc(task_input)
    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    known = req.ids(task_input)

    assert plan_checks.coverage(by_id, known) == []

    # Strip integrate_b.change from deliver_b -> deliver_b has only inspect evidence, must fail
    broken = copy.deepcopy(by_id)
    broken['deliver_b']['inputs'] = [{'name': 'engine_map', 'from': 'inspect_engine.engine_map'}]
    probs = plan_checks.coverage(broken, known)
    assert any('deliver_b' in p and 'deliver node must consume at least one required' in p for p in probs), probs


# ---------------------------------------------------------------------------
# Phase 2: TLA+ / TLC multi-deliver, tla_graph round-trip, scheduler_handoff
# ---------------------------------------------------------------------------


@needs_tlc
def test_phase2_tlc_proves_multi_deliver_graph_and_tla_graph_roundtrips(tmp_path):
    task_input = _base_task_input()
    nc_doc, plan = _two_branch_source_delivery_doc(task_input)

    # 1. TaskGraphExec.tla 2-pass TLC proof
    res = tla_check.check(nc_doc, tmp_path / 'exec')
    assert res['passed'], res['problems']
    model = res['execution_model']
    assert model['delivers'] == ['deliver_a', 'deliver_b']
    assert model['deliver'] == 'deliver_a'
    assert model['exclusive']['integrate_a'] == ['checkout']
    assert model['exclusive']['integrate_b'] == ['checkout']
    assert model['exclusive']['deliver_a'] == []
    assert model['exclusive']['deliver_b'] == []
    # Independent delivery branches: neither deliver depends on the other
    assert 'deliver_b' not in model['preds']['deliver_a']
    assert 'deliver_a' not in model['preds']['deliver_b']

    # 2. Standalone Graph.tla renders Delivers set, passes 2-pass TLC, and round-trips zero-JVM
    tla_text = tla_graph.render_graph_tla(nc_doc, task_input, plan)
    assert 'Delivers == {"deliver_a", "deliver_b"}' in tla_text
    res_standalone = tla_check.check_graph_tla(tla_text, tmp_path / 'standalone')
    assert res_standalone['passed'], res_standalone['problems']

    parsed = tla_graph.parse_taskgraph_tla(tla_text)
    assert parsed['execution_model']['delivers'] == ['deliver_a', 'deliver_b']
    assert parsed['execution_model']['deliver'] == 'deliver_a'
    assert parsed['node_contracts'] == nc_doc

    # 3. Legacy single-Deliver Graph.tla still parses cleanly
    legacy_text = tla_text.replace('Delivers == {"deliver_a", "deliver_b"}', 'Deliver == "deliver_a"')
    parsed_legacy = tla_graph.parse_taskgraph_tla(legacy_text)
    assert parsed_legacy['execution_model']['deliver'] == 'deliver_a'
    assert parsed_legacy['execution_model']['delivers'] == ['deliver_a']

    # 4. scheduler_handoff.reprove accepts valid multi-deliver model and rejects tampered delivers
    assert scheduler_handoff.reprove(nc_doc, model, tmp_path / 'reprove_ok') == []
    tampered = dict(model, delivers=['deliver_a'])
    bad_reprove = scheduler_handoff.reprove(nc_doc, tampered, tmp_path / 'reprove_bad')
    assert any('execution_model.delivers' in p for p in bad_reprove), bad_reprove


# ---------------------------------------------------------------------------
# Phase 3: Optional vs required CC gap splitting
# ---------------------------------------------------------------------------


def test_phase3_is_part_optional_explicit_rules():
    assert req.is_part_optional({'node_type': 'x', 'optional': True}) is True
    assert req.is_part_optional({'node_type': 'x', 'required': False}) is True
    assert req.is_part_optional({'node_type': 'x'}, {'part': 'x', 'optional': True}) is True
    assert req.is_part_optional({'node_type': 'x'}, {'part': 'x', 'required': False}) is True
    # Explicit required: true or optional: false overrides both within one spec and across sibling specs
    assert req.is_part_optional({'node_type': 'x', 'optional': True, 'required': True}) is False
    assert req.is_part_optional({'node_type': 'x', 'optional': False, 'required': False}) is False
    assert req.is_part_optional({'node_type': 'x'}, {'part': 'x', 'optional': True, 'required': True}) is False
    assert req.is_part_optional({'node_type': 'x', 'required': True}, {'part': 'x', 'optional': True}) is False
    assert req.is_part_optional({'node_type': 'x', 'optional': False}, {'part': 'x', 'optional': True}) is False
    # Never guessed from prose
    assert req.is_part_optional({'node_type': 'x', 'why': 'optional nice-to-have feature'}) is False
    assert req.is_part_optional(None, None) is False


def test_phase3_plan_select_splits_optional_and_required_missing_ccs():
    opt_missing = {
        'node_type': 'quantum-holographic-sampler',
        'role': 'changed',
        'optional': True,
        'why': 'Optional experimental holographic sampling path.',
        'change': {'form_added': 'holographic logits sampler'},
    }
    doc_opt = _base_task_input(extra_parts=[opt_missing])
    sel_opt = plan_select.context(doc_opt)

    baseline_cc = plan_select.context(_base_task_input())['cc_resolution']['part_to_capsule']['residency-policy']
    assert baseline_cc

    assert sel_opt['missing_capabilities'] == []
    assert [g['part'] for g in sel_opt['optional_missing_capabilities']] == ['quantum-holographic-sampler']
    assert sel_opt['optional_missing_capabilities'][0]['optional'] is True
    assert sel_opt['optional_missing_capabilities'][0]['status'] == 'skipped_optional'
    assert sel_opt['cc_resolution']['skipped_optional_parts'] == ['quantum-holographic-sampler']
    assert sel_opt['cc_resolution']['part_to_capsule']['residency-policy'] == baseline_cc

    # When an optional part DOES match a CC, resolve it normally instead of skipping
    doc_opt_hit = _base_task_input()
    doc_opt_hit['scope']['parts'][0]['optional'] = True
    sel_hit = plan_select.context(doc_opt_hit)
    assert sel_hit['missing_capabilities'] == []
    assert sel_hit['optional_missing_capabilities'] == []
    assert sel_hit['cc_resolution']['resolved'][0]['optional'] is True
    assert sel_hit['cc_resolution']['part_to_capsule']['residency-policy'] == baseline_cc

    # Removing optional: True turns the missing part into a blocking required gap
    req_missing = dict(opt_missing)
    req_missing.pop('optional')
    doc_req = _base_task_input(extra_parts=[req_missing])
    sel_req = plan_select.context(doc_req)
    assert [g['part'] for g in sel_req['missing_capabilities']] == ['quantum-holographic-sampler']
    assert sel_req['optional_missing_capabilities'] == []


@needs_tlc
def test_phase3_ai_planner_skips_optional_gap_but_blocks_required_gap(tmp_path):
    opt_part = {
        'node_type': 'quantum-holographic-sampler',
        'role': 'changed',
        'optional': True,
        'why': 'Optional experimental holographic sampling path.',
        'change': {'form_added': 'holographic logits sampler'},
    }
    doc_opt = _base_task_input(extra_parts=[opt_part])

    valid_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [{'part': 'residency-policy', 'add': True, 'why': 'Verify target SM compatibility'}],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect engine checkout.', 'depends_on': []},
            {'id': 'preflight_cache', 'kind': 'inspect', 'objective': 'Preflight cache.', 'depends_on': ['inspect_engine'], 'parts': ['residency-policy']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'objective': 'Integrate residency cache.', 'depends_on': ['preflight_cache'], 'parts': ['residency-policy']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['integrate_cache']},
            {'id': 'deliver_to_lab', 'kind': 'deliver', 'objective': 'Deliver candidate to lab.', 'depends_on': ['build_candidate']},
        ],
    }

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(valid_ir), 'identity': 'fake-day1'}

    # 1. Optional missing CC -> does NOT park in awaiting_cc; succeeds with clear warnings & preserved bindings
    run_opt = tmp_path / 'run_opt'
    status_opt = asyncio.run(ai_planner.synthesize(doc_opt, run_opt, invoke=fake_invoke))
    assert status_opt['state'] == 'succeeded', status_opt

    graph_opt = json.loads((run_opt / 'graph.json').read_text(encoding='utf-8'))
    warnings = graph_opt['verification']['static_checks']['warnings']
    assert any('quantum-holographic-sampler' in w and 'optional' in w.lower() for w in warnings), warnings

    expected_cc = plan_select.context(doc_opt)['cc_resolution']['part_to_capsule']['residency-policy']
    assert expected_cc

    cc_res_opt = json.loads((run_opt / 'cc_resolution.json').read_text(encoding='utf-8'))
    assert cc_res_opt['skipped_optional_parts'] == ['quantum-holographic-sampler']
    assert [g['part'] for g in cc_res_opt['optional_gaps']] == ['quantum-holographic-sampler']
    assert cc_res_opt['part_to_capsule']['residency-policy'] == expected_cc

    contract_opt = json.loads((run_opt / 'contract.json').read_text(encoding='utf-8'))
    nc_nodes = {n['node_id']: n for n in node_contract.from_contract(contract_opt)['nodes']}
    assert nc_nodes['integrate_cache']['stage'] == 'preliminary'
    assert nc_nodes['integrate_cache']['ccs'][0]['cc'] == expected_cc

    footage_lines = [
        json.loads(line)
        for line in (run_opt / 'footage.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    sel_events = [e for e in footage_lines if e.get('event') == 'planner.selection']
    assert sel_events and [
        g['part'] for g in (sel_events[0].get('payload') or {}).get('optional_missing_capabilities', [])
    ] == ['quantum-holographic-sampler']

    # 2. Required missing CC (same part without optional: True) -> still parks in awaiting_cc
    req_part = dict(opt_part)
    req_part.pop('optional')
    doc_req = _base_task_input(extra_parts=[req_part])

    run_req = tmp_path / 'run_req'
    status_req = asyncio.run(ai_planner.synthesize(doc_req, run_req, invoke=fake_invoke))
    assert status_req['state'] == 'awaiting_cc', status_req
    assert (run_req / 'cc_request.json').is_file()
