"""Targeted regression tests for Planner P0-P2 bugfixes across TLA+, IR, CC resume, M1 bridge, and HTTP API."""
from __future__ import annotations

import asyncio
import copy
import json
import sqlite3
import time
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.factory import (
    ai_planner,
    cc_request,
    m1_verifier_bridge,
    node_contract,
    plan_catalog,
    plan_compile,
    plan_ir,
    plan_select,
    planner,
    requirements as req,
    tla_check,
    tla_graph,
)
from jiuwenswarm.gateway.channel_manager.web import factory_planner_http

SHIPPED = Path(__file__).resolve().parents[2] / 'jiuwenswarm' / 'factory' / 'requirements'


def _star_single():
    star = req.load(SHIPPED / 'star-deepseek-v2.contract.yaml')
    cat = plan_catalog.load()
    sel = plan_select.context(star, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [{'capsule': 'engine.build_expert_weight_cache', 'why': 'cache'}],
        'preflight': [{'unit': 'cache', 'add': True, 'why': 'sm_87 vs sm_121'}],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.',
             'depends_on': [], 'capsules': ['factory.engine_inspector']},
            {'id': 'preflight_cache', 'kind': 'inspect', 'objective': 'Check cache applicability.',
             'depends_on': ['inspect_engine'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'objective': 'Integrate cache.',
             'depends_on': ['preflight_cache'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build bundle.',
             'depends_on': ['integrate_cache'], 'capsules': ['factory.builder']},
            {'id': 'deliver_to_lab', 'kind': 'deliver', 'objective': 'Deliver to lab.',
             'depends_on': ['build_candidate'], 'capsules': ['factory.lab_manager']},
        ],
    }
    doc, plan, _ = plan_compile.compile_plan(ir, sel, star)
    return star, cat, sel, ir, doc, plan


def test_validate_and_reload_resume_with_none_does_not_reject_builtin_helpers(tmp_path):
    """P0: validate_and_reload(None, None) must not reject built-in realizable=False helpers."""
    new_cat, validated_ids, problems = cc_request.validate_and_reload(None, None)
    assert problems == []
    assert validated_ids == []
    assert new_cat is not None and new_cat['capsules']

    # Explicit nonexistent cc_path must be reported as a problem instead of silently skipped
    _, _, missing_probs = cc_request.validate_and_reload(
        {'cc_path': str(tmp_path / 'does-not-exist/cc.yaml')},
        None,
        previous_catalog=new_cat,
    )
    assert any('does not contain cc.yaml' in p for p in missing_probs)

    # End-to-end ai_planner.resume() from awaiting_cc with cc_root=None must succeed
    star, _, _, good_ir, _, _ = _star_single()
    gap_ir = {
        'format': 'factory.plan-ir/1',
        'missing_capabilities': [
            {
                'part': 'residency-policy',
                'why': 'Demonstrate awaiting_cc parking and resume',
                'requested_feature': 'custom preloader',
                'obligations': ['O1'],
            }
        ],
    }
    run_dir = tmp_path / 'plan-resume-none'

    async def invoke_gap(prompt, system):
        return {'text': json.dumps(gap_ir)}

    parked = asyncio.run(ai_planner.synthesize(
        star, run_dir, invoke=invoke_gap, request_cc=lambda r, root=None: {'status': 'pending'},
    ))
    assert parked['state'] == 'awaiting_cc'

    async def invoke_ok(prompt, system):
        return {'text': json.dumps(good_ir)}

    resumed = asyncio.run(ai_planner.resume(
        run_dir, cc_root=None, invoke=invoke_ok, request_cc=lambda r, root=None: {'status': 'pending'},
    ))
    assert resumed['state'] == 'succeeded', resumed


def test_tla_graph_empty_node_limits_template_markers_and_checker_format(tmp_path):
    """P0/P1: Empty limits, template markers in objectives, v2 checker metadata and empty effects survive TLA encoding."""
    star, _, _, _, doc, plan = _star_single()
    doc_mod = copy.deepcopy(doc)
    doc_mod['nodes'][0]['node_limits'] = {}
    doc_mod['nodes'][0]['objective'] = 'Inspect __DELIVER__ and __NODES__ and __NODE_SPEC__ safely.'

    rendered = tla_graph.render_graph_tla(doc_mod, star, plan)
    assert '[ ]' not in rendered
    parsed = tla_graph.parse_taskgraph_tla(rendered)
    assert parsed['nodes'][0]['node_limits'] == {}
    assert parsed['node_contracts']['format'] == 'factory.node-contracts/2'
    assert parsed['nodes'][0]['verifier'] == {'review': True}
    assert parsed['nodes'][2]['ccs'] == doc_mod['nodes'][2]['ccs']
    assert '__DELIVER__' in parsed['nodes'][0]['objective']
    assert '__NODE_SPEC__' in parsed['nodes'][0]['objective']

    ver = tla_check.check_graph_tla(rendered, tmp_path / 'tlc_empty_limits')
    assert ver['passed'] is True, ver

    # Explicit empty allowed_effects: [] must survive round-trip (not fall back to default list)
    star_empty_eff = copy.deepcopy(star)
    star_empty_eff.setdefault('execution_constraints', {})['allowed_effects'] = []
    rendered_empty_eff = tla_graph.render_graph_tla(doc_mod, star_empty_eff, plan)
    parsed_empty_eff = tla_graph.parse_taskgraph_tla(rendered_empty_eff)
    assert parsed_empty_eff['allowed_effects'] == []

    # Missing NodeSpec entry must raise TlaParseError
    broken_tla = rendered.replace('"deliver_to_lab" :> [', '"removed_node" :> [', 1)
    with pytest.raises(tla_graph.TlaParseError):
        tla_graph.parse_taskgraph_tla(broken_tla)


def test_tla_check_initial_state_violation_hyphenated_nodes_and_max_parallel_override(tmp_path):
    """P1: initial-state violations, hyphenated TLC function traces, explicit 0s, and max_parallel override."""
    # Initial-state violation parsing + hyphenated node_ids
    initial_out = (
        'Error: Invariant NoStuck is violated by the initial state:\n'
        '/\\ st = ("step-a" :> "waiting" @@ "step-b" :> "done")\n'
        '/\\ att = ("step-a" :> 0 @@ "step-b" :> 1)\n'
        'Finished in 00s\n'
    )
    trace = tla_check.parse_trace(initial_out)
    assert len(trace) == 1
    assert trace[0]['action'] == 'Initial'
    assert trace[0]['st'] == {'step-a': 'waiting', 'step-b': 'done'}
    assert trace[0]['att'] == {'step-a': 0, 'step-b': 1}

    # Explicit 0 values in execution_model must not be replaced by defaults
    star, _, _, _, doc, plan = _star_single()
    em = tla_check.execution_model(doc, max_parallel=0, attempts=0)
    assert em['max_parallel'] == 0
    assert em['default_attempts'] == 0

    # Missing deliver node raises ValueError, not StopIteration
    no_deliver = copy.deepcopy(doc)
    for n in no_deliver['nodes']:
        n['kind'] = 'inspect'
    with pytest.raises(ValueError, match='no deliver node'):
        tla_check.execution_model(no_deliver)

    # check_graph_tla with max_parallel=1 override must re-render and preserve non-build limits (not inflated to build_attempts)
    rendered = tla_graph.render_graph_tla(doc, star, plan)
    orig_limits = tla_graph.parse_taskgraph_tla(rendered)['execution_model']['limits']
    ver = tla_check.check_graph_tla(rendered, tmp_path / 'tlc_mp1', max_parallel=1)
    assert ver['passed'] is True, ver
    assert ver['execution_model']['max_parallel'] == 1
    assert ver['execution_model']['limits'] == orig_limits
    assert ver['execution_model']['limits']['inspect_engine'] < ver['execution_model']['limits']['build_candidate']
    checked_tla = (tmp_path / 'tlc_mp1' / 'Graph.tla').read_text(encoding='utf-8')
    assert 'MaxParallel == 1' in checked_tla

    # plan_module must output pure ASCII even if non-ASCII text slips into node_id/exclusive
    non_ascii_model = tla_check.execution_model(doc)
    non_ascii_model['exclusive'][doc['nodes'][0]['node_id']] = ['gpu—lock']
    mod = tla_check.plan_module(non_ascii_model)
    assert mod.isascii()


def test_requirements_contract_of_handles_schema_valid_v2_edge_cases():
    """P0: schema-valid intent.contract/2 edge cases must not crash requirements.contract_of()."""
    star = req.load(SHIPPED / 'star-deepseek-v2.contract.yaml')
    edge = copy.deepcopy(star)
    edge['contract']['version'] = '1.0'
    edge['objective']['request'] = 'Optimize /tmp/work/llama.cpp TTFT on /Users/dev/repo.'
    edge['subject']['machine']['memory_gb'] = '128GB'
    edge['measurement']['arms'] = [
        {'id': 'arm 1 (baseline)', 'is': 'stock baseline engine'},
        {'id': 'arm 2 (candidate)', 'is': 'optimized candidate engine'},
    ]
    edge['measurement']['observed'] = {
        'ttft ms': {'quantity': 'client_ttft_ms', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'ms'},
        'tok/s': {'quantity': 'decode_tokens_per_second', 'kind': 'report', 'polarity': 'higher_is_better', 'unit': 'tok/s'},
    }
    edge['execution_constraints']['operational_notes'] = [
        '',
        'Do not touch /home/dev/secret.txt',
        'Keep default-off parity',
    ]

    contract = req.contract_of(edge)
    assert contract['version'] == 1
    assert '/tmp/work' not in contract['purpose']
    assert '/Users/dev' not in contract['purpose']
    assert '' not in contract['scope']['excludes']
    assert all('/home/dev' not in item for item in contract['scope']['excludes'])
    assert req.target_info(edge)['memory_gb'] == 128.0


def test_plan_ir_resists_malformed_llm_json_and_rejects_unrealizable_combos():
    """P1: malformed LLM JSON must return problem strings, never raise TypeError/AttributeError."""
    star, cat, sel, _, _, _ = _star_single()
    bad_irs = [
        {'format': 'factory.plan-ir/1', 'steps': [{'id': 's1', 'kind': 'inspect', 'objective': 'x', 'parts': 123, 'depends_on': None, 'capsules': 42, 'criteria': 'bad', 'limits': ['bad']}]},
        {'format': 'factory.plan-ir/1', 'steps': [{'id': 's1', 'kind': 'inspect', 'objective': 'x', 'parts': [['nested']], 'depends_on': [['x']]}]},
        {'format': 'factory.plan-ir/1', 'units': ['not-a-dict', {'id': 1, 'capsules': 'not-a-list'}], 'preflight': [{'unit': ['x'], 'add': True}], 'merge': {'option': ['M1']}, 'priority': [[['a'], 'b']]},
        {
            'format': 'factory.plan-ir/1',
            'unrealizable': {'why': 'impossible'},
            'missing_capabilities': [{'id': 'x.y', 'kind': 'integrate', 'why': 'missing'}],
        },
    ]
    for bad in bad_irs:
        probs = plan_ir.problems(bad, sel, cat)
        assert isinstance(probs, list) and len(probs) > 0, bad


def test_plan_select_unit_name_valid_identifier():
    """P2: unit_name must always satisfy UNIT_ID regex and never start with a digit."""
    import re
    for raw in ['123-fast', '999', '___', 'a-very-long-unit-identifier-name-exceeding-twenty-chars']:
        u = plan_select.unit_name(raw)
        assert re.match(r'^[a-z][a-z0-9_]{0,19}$', u), (raw, u)


def test_plan_checks_rejects_self_deps_cycles_and_malformed_depends_on():
    """P1: plan_checks.run rejects self-deps, cycles, and non-string depends_on cleanly."""
    from jiuwenswarm.factory import plan_checks
    star, cat, _, _, doc, plan = _star_single()
    # Self-dependency
    self_plan = copy.deepcopy(plan)
    self_plan['nodes'][0]['depends_on'] = [self_plan['nodes'][0]['node_id']]
    probs, _ = plan_checks.run(doc, self_plan, star, cat)
    assert any('itself' in p for p in probs)

    # 2-node cycle
    cyc_plan = copy.deepcopy(plan)
    cyc_plan['nodes'][0]['depends_on'] = [cyc_plan['nodes'][1]['node_id']]
    probs, _ = plan_checks.run(doc, cyc_plan, star, cat)
    assert any('cycle' in p for p in probs)

    # Unhashable depends_on entry does not raise TypeError
    bad_plan = copy.deepcopy(plan)
    bad_plan['nodes'][0]['depends_on'] = [['nested']]
    probs, _ = plan_checks.run(doc, bad_plan, star, cat)
    assert len(probs) > 0


def test_m1_verifier_bridge_handles_reserved_node_id_colliding_ports_and_60plus_reqs():
    """P1: M1 bridge must handle step named 'planner', >31-char colliding output names, and >60 requirements."""
    star, cat, _, _, doc, plan = _star_single()
    mod_doc = copy.deepcopy(doc)
    mod_plan = copy.deepcopy(plan)

    # Rename inspect_engine -> planner (reserved M1 identity name) + add colliding >31-char outputs
    for n in mod_doc['nodes']:
        if n['node_id'] == 'inspect_engine':
            n['node_id'] = 'planner'
            n['outputs'].extend([
                {'name': 'very_long_shared_prefix_output_alpha_001', 'kind': 'note', 'criteria': ['alpha ok']},
                {'name': 'very_long_shared_prefix_output_alpha_002', 'kind': 'note', 'criteria': ['beta ok']},
            ])
        if 'predecessors' in n:
            n['predecessors'] = ['planner' if p == 'inspect_engine' else p for p in n['predecessors']]
        for inp in n.get('inputs', []):
            if inp.get('from', '').startswith('inspect_engine.'):
                inp['from'] = 'planner.' + inp['from'].split('.', 1)[1]
    for pn in mod_plan['nodes']:
        if pn['node_id'] == 'inspect_engine':
            pn['node_id'] = 'planner'
            pn['node_contract'] = 'planner'
        pn['depends_on'] = ['planner' if d == 'inspect_engine' else d for d in pn['depends_on']]

    res = m1_verifier_bridge.run_m1_plan_checks(mod_doc, mod_plan, star, cat)
    assert res['passed'] is True, res


def test_planner_http_start_with_intent_provenance_resume_preserves_status_and_hardening(tmp_path):
    """P0/P1: HTTP start accepts contract_yaml+intent_run_id, resume preserves status.json & validates state/body, origin hardening."""
    star, _, _, good_ir, _, _ = _star_single()
    yaml_text = (SHIPPED / 'star-deepseek-v2.contract.yaml').read_text(encoding='utf-8')

    app = FastAPI()
    svc = factory_planner_http.FactoryPlannerService(tmp_path, ablation_dir=tmp_path / 'no_ablation')
    factory_planner_http.attach_planner_routes(app, service=svc)
    api = TestClient(app)

    # 1. Non-string requirements_id / nonexistent cc_root rejected cleanly
    assert api.post('/api/factory/planner/runs', json={'requirements_id': 123}).status_code == 400
    assert api.post('/api/factory/planner/runs', json={'contract_yaml': yaml_text, 'cc_root': str(tmp_path / 'nope')}).status_code == 422

    # 2. Malformed Origin and non-loopback IPv6 Origin rejected with 403 (never 500)
    assert api.post('/api/factory/planner/runs', json={'requirements_id': 'x'}, headers={'origin': 'http://[::1'}).status_code == 403
    assert api.post('/api/factory/planner/runs', json={'requirements_id': 'x'}, headers={'origin': 'http://[::ffff:8.8.8.8]:3000'}).status_code == 403

    # 3. Pre-seeded awaiting_cc run preserves metadata on resume & rejects invalid state/body
    awaiting_dir = tmp_path / 'plan-20261130T000001Z-abc123'
    awaiting_dir.mkdir()
    (awaiting_dir / 'requirements.json').write_text(json.dumps(star), encoding='utf-8')
    (awaiting_dir / 'rounds').mkdir()
    (awaiting_dir / 'rounds' / '.DS_Store').write_text('junk', encoding='utf-8')
    (awaiting_dir / 'graph.tla').write_text('NOT VALID TLA', encoding='utf-8')
    (awaiting_dir / 'status.json').write_text(json.dumps({
        'state': 'awaiting_cc',
        'requirements_id': 'star-deepseek-v2',
        'intent_run_id': 'intent-001',
        'cc_root': str(tmp_path),
        'created': 1700000000,
    }), encoding='utf-8')

    # detail() tolerates .DS_Store in rounds/ and corrupt graph.tla without 500
    det = api.get(f'/api/factory/planner/runs/{awaiting_dir.name}')
    assert det.status_code == 200
    assert det.json()['rounds'] == []
    assert det.json()['outputs'].get('graph.tla')

    # rounds/0 rejected
    assert api.get(f'/api/factory/planner/runs/{awaiting_dir.name}/rounds/0/prompt').status_code == 404

    # Bad JSON on resume returns 400 (not swallowed)
    assert api.post(
        f'/api/factory/planner/runs/{awaiting_dir.name}/resume',
        content=b'{bad json',
        headers={'content-type': 'application/json'},
    ).status_code == 400

    # Resume on succeeded run returns 409
    done_dir = tmp_path / 'plan-20261130T000002Z-def456'
    done_dir.mkdir()
    (done_dir / 'status.json').write_text(json.dumps({'state': 'succeeded'}), encoding='utf-8')
    assert api.post(f'/api/factory/planner/runs/{done_dir.name}/resume', json={}).status_code == 409

    # 4. start() accepts contract_yaml + intent_run_id together (202, not 400)
    async def fake_synthesize(requirements, directory, **kwargs):
        return await ai_planner.synthesize(
            requirements,
            directory,
            invoke=lambda p, s: asyncio.sleep(0, result={'text': json.dumps(good_ir)}),
            request_cc=lambda r, root=None: {'status': 'pending'},
        )

    orig_synth = ai_planner.synthesize
    orig_resume = ai_planner.resume
    valid_intent_id = 'intent-20261130T000000Z-abc999'
    try:
        ai_planner.synthesize = fake_synthesize  # type: ignore[assignment]
        resp = api.post(
            '/api/factory/planner/runs',
            json={'contract_yaml': yaml_text, 'intent_run_id': valid_intent_id},
        )
        assert resp.status_code == 202, resp.text
        created_id = resp.json()['id']
        created_status = json.loads((tmp_path / created_id / 'status.json').read_text(encoding='utf-8'))
        assert created_status['intent_run_id'] == valid_intent_id

        # Verify resume preserves status.json metadata fields
        async def fake_resume(directory, **kwargs):
            run = ai_planner.PlanningRun.load(directory)
            run.write_status(state='succeeded')
            return run.status

        ai_planner.resume = fake_resume  # type: ignore[assignment]
        r_resp = api.post(f'/api/factory/planner/runs/{awaiting_dir.name}/resume', json={})
        assert r_resp.status_code == 202, r_resp.text
        for _ in range(50):
            st = json.loads((awaiting_dir / 'status.json').read_text(encoding='utf-8'))
            if st['state'] == 'succeeded':
                break
            time.sleep(0.02)
        assert st['requirements_id'] == 'star-deepseek-v2'
        assert st['intent_run_id'] == 'intent-001'
        assert st['cc_root'] == str(tmp_path)
        assert st['created'] == 1700000000
    finally:
        ai_planner.synthesize = orig_synth  # type: ignore[assignment]
        ai_planner.resume = orig_resume  # type: ignore[assignment]
