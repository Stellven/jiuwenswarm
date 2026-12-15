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
    contract_v2,
    m1_verifier_bridge,
    node_contract,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    planner,
    requirements as req,
    scheduler_handoff,
    taskgraph,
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


def _seed_planner_task(store, tmp_path, task, document, plan, *, finalize_ahead=False):
    contract_path = tmp_path / 'contract.json'
    plan_path = tmp_path / 'plan.json'
    contract = req.to_contract(task)
    contract['extensions'][node_contract.EXTENSION] = document
    contract_path.write_text(json.dumps(contract), encoding='utf-8')
    plan_path.write_text(json.dumps(plan), encoding='utf-8')
    bundle = ai_planner._task_bundle(task, {'node_contracts': document}, contract_path, plan_path)
    if finalize_ahead:
        bundle['constraints']['finalize_ahead_of_dependencies'] = True
    bundle['contract_id'] = str(contract_path)
    del bundle['plan']
    store.create_task(bundle)
    task_id = bundle['task_id']
    taskgraph.seed_plan(store, store.get_task(task_id), plan=plan)
    store.advance_decision(task_id, 0, {'hypothesis': 'Work the compiled plan'})
    return task_id


@pytest.mark.parametrize('explicit', [True, False], ids=['explicit', 'matched'])
def test_writable_integration_freezes_workbench_and_exposes_actor_tools(store, tmp_path, explicit):
    from jiuwenswarm.factory import node_finalize, node_worker, scheduler

    task, catalog, selection, ir, _, _ = _star_single()
    integrate, build, deliver = ir['steps'][-3:]
    integrate['depends_on'] = []
    ir.update(steps=[integrate, build, deliver], preflight=[])
    specialist = 'engine.build_expert_weight_cache'
    workbench = 'factory.source_workbench'
    if not explicit:
        integrate.pop('capsules')
        integrate['parts'] = ['residency-policy']
    normalized, resolution, problems = plan_ir.resolve_ir(ir, selection, catalog)
    assert problems == []
    assert normalized['steps'][0]['capsules'][0] == specialist
    assert normalized['steps'][0]['capsules'].count(workbench) == 1
    assert workbench in resolution['step_bindings'][0]['resolved_helper_ccs']
    assert plan_ir.resolve_ir(normalized, selection, catalog)[0] == normalized

    document, plan, _ = plan_compile.compile_plan(ir, selection, task, catalog=catalog)
    preliminary = document['nodes'][0]
    final = node_finalize.deterministic_final(preliminary, {'kind': 'integrate'}, catalog['capsules'])
    assert node_finalize.check_final(preliminary, final, known_ccs=catalog['capsules'], planner_advice=True) == []
    bindings = {entry['cc']: entry for entry in final['ccs']}
    assert set(bindings) == {specialist, workbench}
    assert bindings[workbench]['checker']['tools'] == [
        {'tool': f'{workbench}.verify_change', 'outputs': ['change'], 'stage': 'native CC execution'},
    ]
    dropped = dict(final, ccs=[bindings[specialist]])
    assert any(f'{workbench}.verify_change' in problem for problem in
               node_finalize.check_final(preliminary, dropped, known_ccs=catalog['capsules'], planner_advice=True))

    task_id = _seed_planner_task(store, tmp_path, task, document, plan)
    node_id = preliminary['node_id']
    admitted = scheduler.finalize(store, task_id, node_id, final, 'Bind both source capsules')
    assert admitted['admitted'], admitted
    graph_node = next(node for node in taskgraph.plan_get(store, task_id)['nodes'] if node['node_id'] == node_id)
    dispatch = scheduler.bind_dispatch(store, task_id, graph_node)
    assert {specialist, workbench} <= dispatch['releases'].keys()
    actor = node_worker.actor_catalog([SHIPPED.with_name('ccs')], store.home / 'ccstore', ['process.exec'],
                                      tmp_path, store.home, task_id, node_id)
    release = actor.release_for(workbench)
    assert release == dispatch['releases'][workbench]['release']
    assert {'edit', 'localcommit'} <= actor.host.describe(release)['capabilities'].keys()
    assert 'verify_change' not in actor.host.describe(release)['capabilities']


def test_workbench_checker_is_required_only_for_writable_integration(monkeypatch):
    task, catalog, selection, ir, _, _ = _star_single()
    monkeypatch.setitem(catalog['capsules']['factory.source_workbench'], 'checker', [])
    with pytest.raises(plan_compile.CompileError, match=r'factory\.source_workbench\.verify_change'):
        plan_compile.compile_plan(ir, selection, task, catalog=catalog)
    integrate = next(step for step in ir['steps'] if step['kind'] == 'integrate')
    integrate['workspace'] = 'read'
    resolved, _, problems = plan_ir.resolve_ir(ir, selection, catalog)
    assert problems == []
    assert next(step for step in resolved['steps'] if step['kind'] == 'integrate')['capsules'] == integrate['capsules']


def test_writable_integration_preserves_custom_outputs_and_checks_a_diff():
    task, catalog, selection, ir, _, _ = _star_single()
    ir['steps'][-2]['depends_on'] = ['integrate_followup']
    ir['steps'].insert(-2, {
        'id': 'integrate_followup', 'kind': 'integrate', 'objective': 'Integrate the follow-up change.',
        'depends_on': ['integrate_cache'], 'capsules': ['factory.integration_skill'],
        'outputs': [{'name': 'change', 'kind': 'evidence'}],
    })
    document, _, _ = plan_compile.compile_plan(ir, selection, task, catalog=catalog)
    node = next(node for node in document['nodes'] if node['node_id'] == 'integrate_followup')
    assert [(out['name'], out['kind']) for out in node['outputs']] == [
        ('change', 'evidence'), ('integrate_followup_change', 'diff'),
    ]
    assert list(node_contract.checker_tools(node)) == [
        ('integrate_followup_change', {'tool': 'factory.source_workbench.verify_change',
                                      'outputs': ['integrate_followup_change'], 'stage': 'native CC execution'}),
    ]


@pytest.mark.parametrize(('explicit_mode', 'active', 'expected'), [
    (None, None, 'source_only'),
    (None, 'build', 'built'),
    (None, 'evaluation', 'built'),
    (None, 'source_withheld', 'built'),
    ('built', None, 'built'),
    ('source_only', 'build', 'source_only'),
])
def test_deferred_delivery_policy_reaches_lab_admission(store, tmp_path, monkeypatch, explicit_mode, active, expected):
    from jiuwenswarm.factory import lab_manager, node_finalize, scheduler

    task, catalog, _, ir, _, _ = _star_single()
    deferred = {'withheld': 'U-evaluation', 'until_then': 'not judged',
                'rule_once_decided': 'Check the deferred obligation during target evaluation.'}
    immediate = {'rule': 'The requested output is available.', 'instrument': 'Output inspection'}
    task['open'] = {'undecided': [{'id': 'U-evaluation', 'about': ['target evaluation']}]}
    task['obligations'] = [
        {'id': 'O1', 'form': 'provide', 'statement': 'Supply the checked source changes.',
         'deliverable': {'kind': 'source_change'}, 'judged_by': 'inspection',
         'verdict': deferred if active == 'source_withheld' else immediate},
        {'id': 'O2', 'form': 'provide', 'statement': 'Build the target artifact.',
         'deliverable': {'kind': 'build'}, 'judged_by': 'inspection',
         'verdict': immediate if active == 'build' else deferred},
        {'id': 'O3', 'form': 'provide', 'statement': 'Measure the target artifact.',
         'deliverable': {'kind': 'evidence'}, 'judged_by': 'measurement',
         'verdict': dict(deferred, until_then='report', instrument='Benchmark report') if active == 'evaluation' else deferred},
    ]
    if explicit_mode:
        task['delivery'] = {'mode': explicit_mode}
    else:
        assert 'delivery' not in task

    custody = expected == 'source_only'
    policy = req.delivery_info(task)
    assert policy['mode'] == expected
    assert policy['source_only'] is custody
    if explicit_mode:
        assert policy['source'] == 'delivery'
    elif custody:
        assert policy['source'] == 'obligations.verdict.withheld'
    selection = plan_select.context(task, catalog)
    if custody:
        assert any('build step is disallowed' in problem for problem in plan_ir.problems(ir, selection, catalog))
        ir['steps'].pop(-2)
        ir['steps'][-1]['depends_on'] = ['integrate_cache']
    document, plan, _ = plan_compile.compile_plan(ir, selection, task, catalog=catalog)
    routes = ai_planner._delivery_routes_from_compiled(ir, {'node_contracts': document}, task)
    assert routes[0]['delivery_mode'] == expected
    if explicit_mode == 'built':
        direct_ir = copy.deepcopy(ir)
        direct_ir['steps'].pop(-2)
        direct_ir['steps'][-1]['depends_on'] = ['integrate_cache']
        direct_doc, _, _ = plan_compile.compile_plan(direct_ir, selection, task, catalog=catalog)
        routes = ai_planner._delivery_routes_from_compiled(direct_ir, {'node_contracts': direct_doc}, task)
        assert routes[0]['delivery_mode'] == 'built'
    task_id = _seed_planner_task(store, tmp_path, task, document, plan, finalize_ahead=True)
    runtime_task = store.get_task(task_id)
    assert runtime_task['constraints'].get('lab_delivery') == ('custody' if custody else None)
    delivery = document['nodes'][-1]
    node_id = delivery['node_id']
    final = node_finalize.deterministic_final(delivery, {'kind': 'deliver'}, catalog['capsules'])
    admitted = scheduler.finalize(store, task_id, node_id, final, 'Bind the lab handoff')
    assert admitted['admitted'], admitted
    graph_node = next(node for node in taskgraph.plan_get(store, task_id)['nodes'] if node['node_id'] == node_id)
    assert bool(lab_manager.custody_delivery(runtime_task, graph_node)) is custody
    assert any('Lab records local source custody.' in rule for rule in delivery['outputs'][0]['criteria']) is custody

    # Exercise Lab Manager's admission with a local package and an already resolved dispatch.
    from jiuwenswarm.factory.lab_mailbox import open_mailbox

    manager = lab_manager.LabManager(store, mailbox=open_mailbox(str(tmp_path / 'mailbox')), route='mailbox')
    contract, digest = manager._contract(runtime_task, runtime_task['contract_id'])
    package = {
        'origin': {'node_id': node_id},
        'contract': {'id': contract['contract_id'], 'sha256': digest},
        'lab_task': {'arms': {'candidate': {'subject': 'source'}}},
        'subjects': {'source': {'payload': {'format': 'source-bundle'}}},
    }
    pin = {'digest': 'fixture-dispatch'}
    monkeypatch.setattr(manager, '_delivery_dispatch', lambda *args, **kwargs: pin)
    args = (task_id, 'local-request', package, False, None, None)
    if custody:
        with pytest.raises(lab_manager.ScopeDenied):
            manager._publication_binding(*args, actor_node='other_node')
        assert manager._publication_binding(*args, actor_node=node_id) == (pin, dict(pin, custody=True))
    else:
        assert manager._publication_binding(*args, actor_node=node_id) == ({}, {})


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


def test_planner_http_start_with_intent_provenance_resume_preserves_status_and_hardening(tmp_path, monkeypatch):
    """P0/P1: HTTP start accepts contract_yaml+intent_run_id, resume preserves status.json & validates state/body, origin hardening."""
    star, _, _, good_ir, _, _ = _star_single()
    yaml_text = (SHIPPED / 'star-deepseek-v2.contract.yaml').read_text(encoding='utf-8')

    from jiuwenswarm.gateway.channel_manager.web import production_studio

    monkeypatch.setattr(production_studio, 'settings', lambda: None)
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


def _muse_nvfp_21_contract() -> dict:
    """Build a 21-obligation muse_nvfp-style single-feature residency-policy contract with metrics & open.needs."""
    preload_path = (
        Path(__file__).resolve().parents[2]
        / 'system-ontology'
        / 'compiler'
        / 'examples'
        / 'muse-nvfp4-preload'
        / 'contract.yaml'
    )
    base = req.load(preload_path)
    doc = copy.deepcopy(base)
    doc['contract'] = {'id': 'muse-nvfp-21obs-test', 'version': 1, 'state': 'draft'}
    obs = []
    forms = ['provide', 'invariant', 'bound', 'report']
    for idx in range(1, 22):
        form = forms[(idx - 1) % len(forms)]
        deliv_kind = 'source_change' if form in {'provide', 'invariant'} else 'evidence'
        obs.append({
            'id': f'O{idx}',
            'form': form,
            'statement': (
                f'Obligation O{idx} ({form}): verify residency preloader gate, slot share cap, '
                f'active lease safety, or TTFT/decode evidence item #{idx} on DGX Spark.'
            ),
            'from': {'origin': 'request', 'part': 'residency-policy'},
            'deliverable': {'kind': deliv_kind},
            'arms': ['off', 'on'] if form != 'provide' else ['on'],
            'judged_by': 'review' if form == 'invariant' else 'verdict',
            'verdict': {'rule': f'Check O{idx} passes deterministically', 'instrument': 'bench'},
        })
    doc['obligations'] = obs
    doc['measurement']['observed'] = {
        'c-ttft': {'quantity': 'Cold and warm client TTFT', 'kind': 'bound', 'polarity': 'lower_is_better', 'unit': 'ms'},
        'c-decode': {'quantity': 'Steady-state decode rate', 'kind': 'bound', 'polarity': 'higher_is_better', 'unit': 'tok/s'},
        'c-mem': {'quantity': 'Resident host/GPU pool footprint', 'kind': 'bound', 'polarity': 'lower_is_better', 'unit': 'GiB'},
        'c-quality': {'quantity': 'Greedy token continuation parity', 'kind': 'invariant', 'polarity': 'none', 'unit': 'exact'},
    }
    doc['open'] = {
        'undecided': [
            {
                'id': 'U-slot-cap',
                'in': 'the request',
                'about': ['max_preload_share'],
                'says': ['Select max preload share between 0.25 and 0.50 of bounded cache slots.'],
                'question': 'What max_preload_share avoids starving runtime demand fills?',
                'owner': 'the requester',
            }
        ],
        'needs': [
            {'id': 'N-ranking', 'need': 'input', 'says': 'Offline expert activation frequency ranking JSON.', 'met': False, 'settled_by': 'calibration'},
            {'id': 'N-ref-trace', 'need': 'evidence', 'says': 'Reference stock TTFT baseline trace on Spark.', 'met': False, 'settled_by': 'lab'},
            {'id': 'N-lease-audit', 'need': 'instrument', 'says': 'Slot lease-counter assertion hook.', 'met': 'unknown', 'settled_by': 'inspector'},
        ],
        'target_defects': [
            {'about': 'c-mem.unit', 'quote': 'GiB vs GB', 'says': 'Normalize binary GiB vs decimal GB before comparing.', 'owner': 'bench'},
        ],
    }
    return doc


def test_bug1_zero_loss_criteria_packing_and_distinct_multi_eval_nodes():
    """Bug 1: 6-compose (28 obs + 6 metrics + 8 needs) & 21-ob muse_nvfp preserve 100% IDs under <=12/<=600, and multi-eval nodes never copy-paste."""
    cat = plan_catalog.load()

    # 1A. 6-compose-ttft-features: 28 obligations + 6 observed + 8 open.needs
    compose = req.load(SHIPPED / '6-compose-ttft-features.contract.yaml')
    sel_c = plan_select.context(compose, cat)
    compose_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': 'expert-fetch', 'add': True, 'why': 'predictor sm_87 vs sm_121'},
            {'part': 'telemetry', 'add': True, 'why': 'recorder sm_87 vs sm_121'},
        ],
        'merge': {'option': 'M1', 'why': 'Combine three orthogonal switches'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned llama.cpp.', 'depends_on': []},
            {'id': 'preflight_portability', 'kind': 'investigate', 'parts': ['expert-fetch', 'telemetry'],
             'objective': 'Check sm_121 portability.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Integrate residency preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'],
             'objective': 'Integrate demand predictor.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'],
             'objective': 'Integrate event recorder.', 'depends_on': ['preflight_portability']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Merge three features.',
             'depends_on': ['integrate_residency', 'integrate_fetch', 'integrate_telemetry']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['combine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified bundle.',
             'criteria': ['STEP_PRIORITY_DELIVER_CHECK: verify manifest sha256 before handoff.'],
             'depends_on': ['build_candidate']},
        ],
    }
    c_doc, c_plan, _ = plan_compile.compile_plan(compose_ir, sel_c, compose, catalog=cat)
    c_contract = req.contract_of(compose)
    assert node_contract.problems(c_doc, c_contract) == []
    probs, _ = plan_checks.run(c_doc, c_plan, compose, cat)
    assert probs == []

    deliver_c = next(n for n in c_doc['nodes'] if n['node_id'] == 'deliver')
    crit_c = deliver_c['outputs'][0]['criteria']
    assert len(crit_c) <= 12
    assert all(len(item) <= 600 for item in crit_c)
    assert crit_c[0].startswith('STEP_PRIORITY_DELIVER_CHECK:'), crit_c[0]
    joined_c = ' \n '.join(crit_c)
    for oid in [o['id'] for o in req.obligations_list(compose)]:
        assert f'[{oid}]' in joined_c, f'Missing obligation {oid} in 6-compose deliver criteria'
    for mid in req.measurement_info(compose)['observed']:
        assert f'[{mid}]' in joined_c, f'Missing metric {mid} in 6-compose deliver criteria'
    for need in req.open_info(compose)['needs']:
        assert f"[{need['id']}]" in joined_c, f"Missing open.need {need['id']} in 6-compose deliver criteria"

    # 1B. 21-obligation muse_nvfp contract with distinct pre-build investigation + build + deliver steps (zero loss on deliver)
    nvfp = _muse_nvfp_21_contract()
    assert req.problems(nvfp) == []
    sel_n = plan_select.context(nvfp, cat)
    nvfp_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect stock MoE cache anchors.', 'depends_on': []},
            {'id': 'audit_switch_off', 'kind': 'investigate',
             'objective': 'Audit switch-off stock path invariants for c-quality byte-identical parity.',
             'criteria': ['Confirm zero preload log lines on arm off.'],
             'depends_on': ['inspect_engine']},
            {'id': 'audit_slot_cap', 'kind': 'investigate',
             'objective': 'Audit U-slot-cap preload share cap headroom against c-mem budget.',
             'depends_on': ['inspect_engine']},
            {'id': 'integrate_preloader', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Integrate offline-ranked preloader.', 'depends_on': ['audit_switch_off', 'audit_slot_cap']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Compile candidate llama.cpp bundle.',
             'depends_on': ['integrate_preloader']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver candidate and evaluation bundle.',
             'depends_on': ['build_candidate']},
        ],
    }
    n_doc, n_plan, _ = plan_compile.compile_plan(nvfp_ir, sel_n, nvfp, catalog=cat)
    n_contract = req.contract_of(nvfp)
    assert node_contract.problems(n_doc, n_contract) == []
    probs_n, _ = plan_checks.run(n_doc, n_plan, nvfp, cat)
    assert probs_n == []

    by_id = {n['node_id']: n for n in n_doc['nodes']}
    deliver_n_joined = ' \n '.join(by_id['deliver']['outputs'][0]['criteria'])
    for idx in range(1, 22):
        assert f'[O{idx}]' in deliver_n_joined, f'Missing O{idx} on 21-ob muse_nvfp deliver'
    for mid in ('c-ttft', 'c-decode', 'c-mem', 'c-quality'):
        assert f'[{mid}]' in deliver_n_joined
    for nid in ('N-ranking', 'N-ref-trace', 'N-lease-audit'):
        assert f'[{nid}]' in deliver_n_joined

    eval_ids = ['audit_switch_off', 'audit_slot_cap']
    eval_criteria_tuples = [tuple(by_id[eid]['outputs'][0]['criteria']) for eid in eval_ids]
    assert len(set(eval_criteria_tuples)) == len(eval_ids), 'Audit nodes collapsed to identical copy-pasted criteria!'
    assert by_id['audit_switch_off']['outputs'][0]['criteria'][0] == 'Confirm zero preload log lines on arm off.'
    for eid in eval_ids:
        joined_e = ' '.join(by_id[eid]['outputs'][0]['criteria'])
        assert eid in joined_e or by_id[eid]['objective'] in joined_e


def test_bug2_build_roles_and_deliver_ship_ref_with_pack_retention():
    """Bug 2: build_reference gets stock criteria, prepare_model_files omits engine build_obs, and muse_q2 deliver wires build_candidate.sources + retains packs."""
    cat = plan_catalog.load()
    muse = copy.deepcopy(req.load(SHIPPED / 'muse-q2-ttft-v2.contract.yaml'))
    # Add an explicit candidate build obligation mentioning O1/O2 so we prove build_reference & prepare_model_files never inherit it
    muse['obligations'].append({
        'id': 'O99',
        'form': 'provide',
        'statement': 'Candidate binary compiled from pinned revision plus O1/O2 NVFP4 and scale-wiring changes.',
        'from': {'origin': 'request'},
        'deliverable': {'kind': 'build'},
        'arms': ['changed'],
        'judged_by': 'verdict',
        'verdict': {'rule': 'Candidate build succeeds cleanly', 'instrument': 'builder'},
    })
    sel = plan_select.context(muse, cat)
    muse_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [{'part': 'residency-policy', 'add': True, 'why': 'cache sm_87 vs sm_121'}],
        'merge': {'option': 'M1', 'why': 'Merge reader, scale wiring, and cache'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'prepare_model_files', 'kind': 'build',
             'objective': 'Prepare and stage official NVFP4 safetensors manifest and calibration inputs.',
             'depends_on': ['inspect_engine']},
            {'id': 'build_reference', 'kind': 'build',
             'objective': 'Build stock unchanged llama.cpp baseline binary to prove source unchanged.',
             'depends_on': ['inspect_engine']},
            {'id': 'preflight_cache', 'kind': 'investigate', 'parts': ['residency-policy'],
             'objective': 'Verify cache sm_121 portability.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_reader', 'kind': 'integrate', 'parts': ['nvfp4-reader'],
             'objective': 'Integrate NVFP4 checkpoint reader.', 'depends_on': ['prepare_model_files']},
            {'id': 'integrate_wiring', 'kind': 'integrate', 'parts': ['expert-scale-wiring'],
             'objective': 'Integrate per-expert scale wiring.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Integrate expert weight cache.', 'depends_on': ['preflight_cache']},
            {'id': 'build_nvfp4_pack', 'kind': 'build',
             'capsules': ['weights.build_weight_pack_compiler', 'engine.precision_lab'],
             'objective': 'Compile intermediate NVFP4 tensor pack.', 'depends_on': ['integrate_reader']},
            {'id': 'build_q2_pack', 'kind': 'build', 'parts': ['weight-pack-compiler'],
             'objective': 'Compile final Q2_K expert weight pack.', 'depends_on': ['build_nvfp4_pack']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Merge reader, scale wiring, and cache.',
             'depends_on': ['integrate_reader', 'integrate_wiring', 'integrate_cache']},
            {'id': 'build_candidate', 'kind': 'build',
             'objective': 'Build final candidate llama.cpp bundle with integrated changes.',
             'depends_on': ['combine', 'build_q2_pack']},
            {'id': 'deliver', 'kind': 'deliver',
             'objective': 'Deliver candidate bundle, reference build, and compiled packs to lab.',
             'depends_on': ['build_nvfp4_pack', 'build_q2_pack', 'build_reference', 'build_candidate']},
        ],
    }
    doc, plan, _ = plan_compile.compile_plan(muse_ir, sel, muse, catalog=cat)
    contract_doc = req.contract_of(muse)
    assert node_contract.problems(doc, contract_doc) == []
    probs, _ = plan_checks.run(doc, plan, muse, cat)
    assert probs == []

    by_id = {n['node_id']: n for n in doc['nodes']}

    # 1. build_reference gets stock unchanged criteria and NEVER O99 candidate mutation criteria
    ref_crit = ' '.join(by_id['build_reference']['outputs'][0]['criteria'])
    assert 'unmodified stock engine' in ref_crit or 'unchanged' in ref_crit.lower()
    assert 'O99' not in ref_crit and 'O1/O2' not in ref_crit
    assert 'O99' not in by_id['build_reference'].get('requirement_ids', [])

    # 2. prepare_model_files gets non-engine asset prep evidence and NEVER source_bundle or O99
    prep_outs = by_id['prepare_model_files']['outputs']
    assert [o['kind'] for o in prep_outs] == ['evidence']
    prep_crit = ' '.join(prep_outs[0]['criteria'])
    assert 'O99' not in prep_crit and 'One final candidate source bundle' not in prep_crit

    # 3. Tool-compiler pack builds do NOT emit spurious sources: source_bundle when build_candidate exists
    assert 'sources' not in {o['name'] for o in by_id['build_nvfp4_pack']['outputs']}
    assert 'sources' not in {o['name'] for o in by_id['build_q2_pack']['outputs']}

    # The final Q2 compiler must seal hashed shard identities for measurement and delivery.
    # The intermediate NVFP4 pack keeps its own format and check policy.
    q2_checker = next(row for entry in by_id['build_q2_pack']['ccs'] for row in entry['checker']['tools']
                      if row['outputs'] == ['compiled_pack'])
    assert q2_checker['inputs'] == {'target': 'q2_k', 'hash': True}
    assert q2_checker['seal'] == 'manifest'
    from jiuwenswarm.factory import muse_q2_pack
    q2_contract = {**contract_doc, 'extensions': {node_contract.EXTENSION: copy.deepcopy(doc)}}
    assert muse_q2_pack.compiled_pack_edge(q2_contract) == 'build_q2_pack.compiled_pack'
    engine = next(row for row in node_contract.from_contract(q2_contract)['nodes'] if row['node_id'] == 'build_candidate')
    engine['inputs'] = [item for item in engine['inputs'] if item['name'] != 'compiled_pack']
    with pytest.raises(ValueError, match='must bind the final compiler manifest'):
        muse_q2_pack.compiled_pack_edge(q2_contract)
    nvfp4_checker = next(row for entry in by_id['build_nvfp4_pack']['ccs'] for row in entry['checker']['tools']
                         if row['outputs'] == ['compiled_pack'])
    assert 'inputs' not in nvfp4_checker and 'seal' not in nvfp4_checker

    # 4. Candidate build carries O99
    cand_crit = ' '.join(by_id['build_candidate']['outputs'][0]['criteria'])
    assert '[O99]' in cand_crit

    # 5. deliver wires sources -> build_candidate.sources AND retains packs and reference build
    deliver_in = {i['name']: i['from'] for i in by_id['deliver']['inputs']}
    assert deliver_in['sources'] == 'build_candidate.sources'
    from_refs = set(deliver_in.values())
    assert 'build_nvfp4_pack.compiled_pack' in from_refs
    assert 'build_q2_pack.compiled_pack' in from_refs
    assert 'build_reference.sources' in from_refs


def test_bug3_single_feature_residency_cc_zero_compose_contamination():
    """Bug 3: Single-feature residency-policy task has zero 6-compose leakage, and _sanitize_cc_obligations strips foreign IDs/parts/arms."""
    cat = plan_catalog.load()
    nvfp = _muse_nvfp_21_contract()
    sel = plan_select.context(nvfp, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Implement residency preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver candidate.', 'depends_on': ['build_candidate']},
        ],
    }
    doc, plan, _ = plan_compile.compile_plan(ir, sel, nvfp, catalog=cat)
    assert plan_checks.run(doc, plan, nvfp, cat)[0] == []

    int_node = next(n for n in doc['nodes'] if n['node_id'] == 'integrate_residency')
    int_blob = json.dumps(int_node)
    for forbidden in ('on-preload', 'on-prefetch', 'on-telemetry', 'expert-fetch', 'runtime_event_recorder', 'telemetry'):
        assert forbidden not in int_blob, f'Leaked 6-compose token {forbidden!r} into single-feature node: {int_blob}'

    # Defensive sanitizer test against hypothetical contaminated CC obligations
    dirty_cc_lines = [
        'Keep LLAMA_EXPERT_PRELOAD off by default (O6, O99) on arm on-preload; preserve stock output.',
        'Coordinate with expert-fetch warming and runtime_event_recorder telemetry (O10/O24/O26).',
        'Never evict a slot with an active lease (O2) while running.',
    ]
    cleaned = plan_compile._sanitize_cc_obligations(
        dirty_cc_lines,
        valid_ob_ids={'O1', 'O2'},
        allowed_parts={'residency-policy', 'expert-cache'},
        task_arms={'off', 'on'},
    )
    cleaned_blob = ' '.join(cleaned)
    assert 'O99' not in cleaned_blob and 'O6' not in cleaned_blob and 'O24' not in cleaned_blob
    assert 'on-preload' not in cleaned_blob
    assert 'expert-fetch' not in cleaned_blob and 'telemetry' not in cleaned_blob
    assert 'Never evict a slot with an active lease' in cleaned_blob


def test_bug4_preflight_disambiguation_and_zero_host_paths(tmp_path: Path):
    """Bug 4: review_invariants & prepare_seed_profile are not hardware preflights, and zero host paths appear in graph.json / task.json / plan_get."""
    star = req.load(SHIPPED / 'star-deepseek-v2.contract.yaml')
    cat = plan_catalog.load()
    sel = plan_select.context(star, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [{'capsule': 'engine.build_expert_weight_cache', 'why': 'cache'}],
        'preflight': [{'unit': 'cache', 'add': True, 'why': 'sm_87 vs sm_121 portability check'}],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp checkout.',
             'depends_on': [], 'capsules': ['factory.engine_inspector']},
            {'id': 'preflight_cache', 'kind': 'investigate',
             'objective': 'Check sm_87 vs sm_121 hardware portability for expert_weight_cache.',
             'depends_on': ['inspect_engine'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'review_invariants', 'kind': 'inspect',
             'objective': 'Review off-by-default switch invariants in llama-context.',
             'criteria': ['Document exact default-off branch invariants before code changes.'],
             'depends_on': ['inspect_engine'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'prepare_seed_profile', 'kind': 'investigate',
             'objective': 'Prepare expert routing seed profile fixture.',
             'criteria': ['Validate expert routing profile schema for 61 MoE layers.'],
             'depends_on': ['inspect_engine'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'objective': 'Integrate cache.',
             'depends_on': ['preflight_cache', 'review_invariants', 'prepare_seed_profile'],
             'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.',
             'depends_on': ['integrate_cache'], 'capsules': ['factory.builder']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.',
             'depends_on': ['build_candidate'], 'capsules': ['factory.lab_manager']},
        ],
    }

    async def invoke_fixed(_p: str, _s: str) -> dict:
        return {'text': json.dumps(ir), 'identity': 'mock'}

    plan_dir = tmp_path / 'plan-bug4'
    status = asyncio.run(ai_planner.synthesize(star, plan_dir, invoke=invoke_fixed))
    assert status['state'] == 'succeeded', status

    contract_doc = json.loads((plan_dir / 'contract.json').read_text(encoding='utf-8'))
    nc_by_id = {n['node_id']: n for n in node_contract.from_contract(contract_doc)['nodes']}

    # Genuine preflight gets applicability
    assert nc_by_id['preflight_cache']['outputs'][0]['name'] == 'applicability'

    # review_invariants & prepare_seed_profile are NOT misclassified as hardware preflights
    for step_id, expected_crit in (
        ('review_invariants', 'Document exact default-off branch invariants before code changes.'),
        ('prepare_seed_profile', 'Validate expert routing profile schema for 61 MoE layers.'),
    ):
        node_entry = nc_by_id[step_id]
        assert node_entry['outputs'][0]['name'] != 'applicability', (step_id, node_entry['outputs'])
        joined = ' '.join(node_entry['outputs'][0]['criteria'])
        assert expected_crit in joined
        assert 'sm_87' not in joined

    # Zero host absolute paths in graph.json, task.json, or seeded plan_get
    graph_raw = (plan_dir / 'graph.json').read_text(encoding='utf-8')
    task_raw = (plan_dir / 'task.json').read_text(encoding='utf-8')
    for raw_label, raw_txt in (('graph.json', graph_raw), ('task.json', task_raw)):
        assert '/Users/' not in raw_txt and '/home/' not in raw_txt and str(tmp_path) not in raw_txt, (
            f'Host path leaked into {raw_label}: {raw_txt}'
        )

    graph_doc = json.loads(graph_raw)
    assert all(n['inputs'] == [graph_doc['task_id'], 'contract:star-deepseek-v2'] for n in graph_doc['nodes'])

    sched_home = tmp_path / 'sched-bug4'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', sched_home)
    seeded_raw = json.dumps(ingested['graph'])
    assert '/Users/' not in seeded_raw and '/home/' not in seeded_raw and str(tmp_path) not in seeded_raw
    assert all(n['inputs'] == [ingested['task_id'], f"contract:{ingested['task_id']}"] for n in ingested['graph']['nodes'])


def test_part2_intent_contract_seam_propagation_and_workspace_resources(tmp_path: Path):
    """Part 2: stays, verdict.withheld, open.needs, open.target_defects, description_status, acted_through, misfit, and workspace_resources propagate end-to-end."""
    compose = copy.deepcopy(req.load(SHIPPED / '6-compose-ttft-features.contract.yaml'))
    compose['subject']['engine']['description_status'] = 'stale (unverified against pinned commit)'
    compose['subject']['misfit'] = [
        {
            'id': 'M1',
            'what': {'data': 'routed expert weights', 'size': {'value': 124.0, 'unit': 'GiB', 'status': 'pinned'}},
            'does_not_fit': {'pool': 'mem0_fast_budget', 'allocatable': {'value': 64.0, 'unit': 'GiB', 'status': 'pinned'}},
        }
    ]
    compose['scope']['parts'].append({
        'node_type': 'router-gate',
        'role': 'acted_through',
        'meaning': 'Selects active experts per token without weight changes.',
        'why': 'Read-only routing signal observed ahead of expert-fetch.',
    })
    compose['workspace_resources'] = [
        {
            'id': 'offline_n_ranking',
            'kind': 'calibration_json',
            'description': 'Offline expert activation frequency table from /Users/alice/secret/n_ranking.json',
            'media_type': 'application/json',
            'sha256': 'a' * 64,
            'size': 2048,
            'repo_path': 'fixtures/n_ranking.json',
            'for_need': 'N-ranking',
        },
        {
            'id': 'local_trace_dir',
            'kind': 'directory',
            'description': 'Mutable trace staging directory',
            'mutable': True,
            'for_need': 'N-inst-activation-trace',
        },
    ]

    cat = plan_catalog.load()
    sel = plan_select.context(compose, cat)
    assert len(sel['stays']) == 3
    assert {w['id'] for w in sel['withheld_verdicts']} == {'O6', 'O7', 'O9', 'O18'}
    assert sel['engine_description_stale'] is True
    assert 'router-gate' in sel['acted_through_parts']
    assert sel['misfit'][0]['id'] == 'M1'
    assert {r['id'] for r in sel['workspace_resources']} == {'offline_n_ranking', 'local_trace_dir'}

    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': 'expert-fetch', 'add': True, 'why': 'sm_87 vs sm_121'},
            {'part': 'telemetry', 'add': True, 'why': 'sm_87 vs sm_121'},
        ],
        'merge': {'option': 'M1', 'why': 'Combine preloader, predictor, and recorder'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'parts': ['router-gate'],
             'objective': 'Inspect pinned source anchors and target defects.', 'depends_on': []},
            {'id': 'preflight_portability', 'kind': 'investigate', 'parts': ['expert-fetch', 'telemetry'],
             'objective': 'Check sm_121 applicability.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'needs': ['N-ranking'],
             'objective': 'Integrate residency preloader with N-ranking.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'],
             'objective': 'Integrate demand predictor.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'], 'needs': ['N-inst-activation-trace'],
             'objective': 'Integrate event recorder.', 'depends_on': ['preflight_portability']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Merge three features.',
             'depends_on': ['integrate_residency', 'integrate_fetch', 'integrate_telemetry']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['combine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver candidate bundle.',
             'depends_on': ['build_candidate']},
        ],
    }

    contract_doc = req.contract_of(compose)
    contract_v2.validate(contract_doc)
    raw_contract_str = json.dumps(contract_doc)
    assert '/Users/alice' not in raw_contract_str

    seam_ext = contract_doc['extensions']['factory.intent-seam']
    assert len(seam_ext['stays']) == 3
    assert len(seam_ext['withheld_verdicts']) == 4
    assert len(seam_ext['open']['needs']) == 7
    assert len(seam_ext['open']['target_defects']) == 5
    assert seam_ext['engine_description_stale'] is True
    assert 'offline_n_ranking' in contract_doc['inputs']
    assert {r['id'] for r in contract_doc['extensions']['factory.workspace-resources']['resources']} == {
        'offline_n_ranking', 'local_trace_dir'
    }

    nc_doc, plan, derivation = plan_compile.compile_plan(ir, sel, compose, catalog=cat)
    full_contract = dict(
        contract_doc,
        extensions=dict(contract_doc['extensions'], **{node_contract.EXTENSION: nc_doc}),
    )
    contract_v2.validate(full_contract)
    assert node_contract.problems(nc_doc, full_contract) == []
    probs, warns = plan_checks.run(nc_doc, plan, compose, cat)
    assert probs == []
    assert any('withheld_verdict:' in w for w in warns)
    assert any('open_needs:' in w for w in warns)
    assert any('target_defects:' in w for w in warns)
    assert any('engine_description_status:' in w for w in warns)
    assert any(d['node'] == 'intent_seam' for d in derivation)

    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    inspect_crit = ' '.join(by_id['inspect_engine']['outputs'][0]['criteria'])
    assert '[description_status]' in inspect_crit
    assert '[defect:' in inspect_crit

    res_in_from = {i['from'] for i in by_id['integrate_residency']['inputs']}
    tel_in_from = {i['from'] for i in by_id['integrate_telemetry']['inputs']}
    assert 'contract:offline_n_ranking' in res_in_from
    assert 'contract:local_trace_dir' in tel_in_from

    combine_crit = ' '.join(by_id['combine']['outputs'][0]['criteria'])
    assert '[stays:residency-policy]' in combine_crit

    deliver_crit = ' '.join(by_id['deliver']['outputs'][0]['criteria'])
    assert 'withheld->' in deliver_crit


def _pure_build_contract(*, contract_id: str, model_name: str, request_text: str, relied_on_parts: list[dict] | None = None) -> dict:
    """Build a valid intent.contract/2 pure build/delivery smoke contract with scope.parts=[] (or relied_on only) and observed={}."""
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': contract_id, 'version': 1, 'state': 'draft'},
        'objective': {
            'kind': 'deliver',
            'request': request_text,
            'in_target_terms': {'items': ['container_image', 'smoke_probe']},
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613',
                'description_status': 'described at pinned revision (9048bad8)',
            },
            'model': {
                'name': model_name,
                'description': f'model/{contract_id}',
                'checkpoint': {'value': f'{model_name}-GGUF', 'resolution': 'required'},
            },
            'machine': {
                'name': 'NVIDIA DGX Spark',
                'hardware': 'hw/dgx-spark',
                'environment': 'env/dgx-spark-measured-20261119',
                'platform': {
                    'arch': 'arm64',
                    'gpu': 'NVIDIA GB10 (Blackwell)',
                    'cuda': '13.0',
                    'unified_memory': True,
                    'allocatable_pools': [{'pool': 'mem0', 'kind': 'unified_ram', 'value': 127.25, 'unit': 'GB', 'status': 'measured'}],
                },
            },
        },
        'scope': {
            'means': 'none',
            'parts': list(relied_on_parts or []),
        },
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Inspect unmodified llama.cpp checkout at pinned revision 9048bad8 before image build.',
                'from': {'origin': 'agent'},
                'deliverable': {'kind': 'description'},
                'judged_by': 'inspection',
                'verdict': {'rule': 'Checkout matches 9048bad8 cleanly.', 'instrument': 'git status'},
            },
            {
                'id': 'O2',
                'form': 'provide',
                'statement': f'Build runnable llama.cpp engine image for {model_name} on DGX Spark with zero source edits.',
                'from': {'origin': 'kind', 'item': 'BUILD'},
                'deliverable': {'kind': 'build'},
                'arms': ['delivered'],
                'judged_by': 'inspection',
                'verdict': {'rule': 'Image builds cleanly and records digest.', 'instrument': 'factory.builder'},
                'depends_on': ['O1'],
            },
        ],
        'measurement': {
            'workload': {'from': 'request', 'status': 'decided', 'definition': 'Startup version and smoke readiness probe only; no benchmark metrics.'},
            'arms': [{'id': 'delivered', 'is': 'unmodified stock build image at pinned revision', 'settings': 'stock defaults'}],
            'observed': {},
            'reference_evidence': 'none required for pure build smoke',
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'process.exec'],
            'budget': {'max_turns': 120, 'wall_clock_s': 7200},
            'operational_notes': [
                'The factory never starts a model: the lab agent runs every engine.',
                'Work only in the task-owned checkout; no remotes or pushes.',
            ],
        },
        'open': {'undecided': [], 'needs': []},
    }


def test_issue40_item1_empty_measurement_observed_intake_and_full_tlc_compile(tmp_path: Path):
    """Issue #40 Item 1: measurement.observed == {} passes intake schema, to_contract(), M1+M2 checks, 2-pass TLC, and Stage 3 handoff."""
    smoke_doc = _pure_build_contract(
        contract_id='intent-20261202t183956z-177f56',
        model_name='MiMo-7B-Base',
        request_text='Build and deliver unmodified stock llama.cpp container image for MiMo-7B smoke check on DGX Spark with no measured metrics.',
    )
    assert req.problems(smoke_doc) == []

    contract_doc = req.contract_of(smoke_doc)
    assert contract_doc['measurement']['primary'] == 'primary_metric'
    assert 'primary_metric' in contract_doc['measurement']['metrics']

    pure_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Verify clean checkout at 9048bad8.', 'depends_on': []},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build runnable stock llama.cpp engine image.', 'depends_on': ['inspect_engine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver built engine image to lab manager.', 'depends_on': ['build_candidate']},
        ],
    }

    async def invoke_pure(_p: str, _s: str) -> dict:
        return {'text': json.dumps(pure_ir), 'identity': 'issue40-smoke'}

    plan_dir = tmp_path / 'plan-20261202T183956Z-177f56'
    status = asyncio.run(ai_planner.synthesize(smoke_doc, plan_dir, invoke=invoke_pure))
    assert status['state'] == 'succeeded', status

    sched_home = tmp_path / 'sched-empty-observed'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', sched_home)
    assert ingested['task_id'] == 'intent-20261202t183956z-177f56'


def test_issue40_item2_pr31_workspace_resources_and_dataset_qualification_gating():
    """Issue #40 Item 2: PR #31 documents/datasets/code_dir + open.needs[*].supplied parse cleanly and block smoke_only/partial datasets from production nodes."""
    demo_path = (
        Path(__file__).resolve().parents[2]
        / 'system-ontology'
        / 'compiler'
        / 'examples'
        / 'muse-nvfp4-task-input-demo'
        / 'contract.yaml'
    )
    demo = copy.deepcopy(req.load(demo_path))
    assert req.problems(demo) == []

    # Add partial, needs_qualification, production_candidate datasets and dirty + clean code_dir variants
    demo['workspace_resources']['datasets'].extend([
        {
            'id': 'ds-partial-ruler',
            'role': 'quality_eval',
            'usage_scope': 'partial',
            'format': 'jsonl',
            'sha256': 'b' * 64,
            'size_bytes': 4096,
            'record_count': 12,
            'scope_note': 'Partial RULER 4K-only subset.',
        },
        {
            'id': 'ds-unscreened-calib',
            'role': 'validation_other',
            'format': 'json',
            'sha256': 'c' * 64,
            'size_bytes': 8192,
            'satisfies_need': 'N-calib-unscreened',
        },
        {
            'id': 'ds-prod-prompts',
            'role': 'speed_prompts',
            'usage_scope': 'production_candidate',
            'format': 'jsonl',
            'sha256': 'd' * 64,
            'size_bytes': 16384,
            'record_count': 200,
            'is_smoke_fixture': False,
        },
    ])
    demo['workspace_resources']['code_dir'] = {
        'id': 'local-dirty-llama',
        'role': 'patched_engine',
        'is_git': True,
        'head_commit': '9048bad8d6e3a0f9f1726e238e451181c7e02613',
        'dirty': True,
        'changed_files_count': 2,
        'tree_or_diff_sha256': 'e' * 64,
        'note': 'Dirty local engine tree under /Users/bob/private/llama.cpp',
    }
    demo['open']['needs'].append({
        'id': 'N-calib-unscreened',
        'need': 'input',
        'says': 'Unscreened calibration sample awaiting qualification.',
        'met': False,
        'settled_by': 'dataset qualification audit',
        'supplied': {'resource_id': 'ds-unscreened-calib', 'status': 'needs_qualification'},
    })

    ws = {r['id']: r for r in req.workspace_resources_info(demo)}
    assert {'doc-preload-note', 'doc-nvfp4-brief', 'ds-speed-prompts', 'ds-gsm8k-smoke', 'ds-ranking',
            'ds-partial-ruler', 'ds-unscreened-calib', 'ds-prod-prompts', 'local-dirty-llama'} <= set(ws)

    # Field alignment checks
    doc_note = ws['doc-preload-note']
    assert doc_note['kind'] == 'document' and doc_note['role'] == 'design_spec' and doc_note['format'] == 'md'
    assert doc_note['size_bytes'] == 2519 and doc_note['size'] == 2519
    assert doc_note['production_eligible'] is True

    ds_rank = ws['ds-ranking']
    assert ds_rank['kind'] == 'dataset' and ds_rank['satisfies_need'] == 'N-ranking' and ds_rank['for_need'] == 'N-ranking'
    assert ds_rank['is_smoke_fixture'] is True and ds_rank['qualification_status'] == 'smoke_only'
    assert ds_rank['production_eligible'] is False

    assert ws['ds-partial-ruler']['qualification_status'] == 'partial'
    assert ws['ds-partial-ruler']['production_eligible'] is False
    assert ws['ds-unscreened-calib']['qualification_status'] == 'needs_qualification'
    assert ws['ds-unscreened-calib']['production_eligible'] is False
    assert ws['ds-prod-prompts']['qualification_status'] == 'production_candidate'
    assert ws['ds-prod-prompts']['production_eligible'] is True

    dirty_cd = ws['local-dirty-llama']
    assert dirty_cd['kind'] == 'code_dir' and dirty_cd['dirty'] is True and dirty_cd['mutable'] is True
    assert dirty_cd['tree_or_diff_sha256'] == 'e' * 64
    assert '/Users/bob' not in json.dumps(dirty_cd)

    contract_doc = req.contract_of(demo)
    # Dirty code_dir and non-production (smoke_only / partial / needs_qualification) datasets must never enter immutable contract['inputs']
    assert 'local-dirty-llama' not in contract_doc.get('inputs', {})
    assert 'doc-preload-note' in contract_doc['inputs']
    assert 'ds-prod-prompts' in contract_doc['inputs']
    for non_prod_id in ('ds-ranking', 'ds-speed-prompts', 'ds-gsm8k-smoke', 'ds-partial-ruler', 'ds-unscreened-calib'):
        assert non_prod_id not in contract_doc.get('inputs', {}), f'{non_prod_id} polluted pinned contract inputs!'
    ws_ext_by_id = {r['id']: r for r in contract_doc['extensions']['factory.workspace-resources']['resources']}
    assert ws_ext_by_id['ds-ranking']['production_eligible'] is False
    assert ws_ext_by_id['ds-ranking']['qualification_status'] == 'smoke_only'

    # Clean code_dir with deterministic sha256 is marked mutable=False
    clean_demo = copy.deepcopy(demo)
    clean_demo['workspace_resources']['code_dir'] = {
        'id': 'clean-ref-impl',
        'role': 'reference_impl',
        'is_git': True,
        'head_commit': '9048bad8d6e3a0f9f1726e238e451181c7e02613',
        'dirty': False,
        'manifest_sha256': 'f' * 64,
    }
    clean_ws = {r['id']: r for r in req.workspace_resources_info(clean_demo)}
    assert clean_ws['clean-ref-impl']['mutable'] is False
    assert clean_ws['clean-ref-impl']['sha256'] == 'f' * 64

    # Plan compilation gating: smoke_only & partial blocked on integrate/build/deliver, allowed only on explicit pre-build qualification steps
    cat = plan_catalog.load()
    sel = plan_select.context(demo, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout and local-dirty-llama.', 'depends_on': []},
            {'id': 'qualify_calib', 'kind': 'investigate', 'needs': ['N-calib-unscreened'],
             'objective': 'Qualify and audit ds-unscreened-calib sample.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'needs': ['N-ranking'],
             'objective': 'Integrate startup preloader honoring doc-preload-note.', 'depends_on': ['qualify_calib']},
            {'id': 'build_candidate', 'kind': 'build', 'needs': ['N-ranking'],
             'objective': 'Build candidate engine bundle.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified bundle to lab.', 'depends_on': ['build_candidate']},
        ],
    }
    nc_doc, plan, derivation = plan_compile.compile_plan(ir, sel, demo, catalog=cat)
    full_contract = dict(contract_doc, extensions=dict(contract_doc['extensions'], **{node_contract.EXTENSION: nc_doc}))
    assert node_contract.problems(nc_doc, full_contract) == []
    assert plan_checks.run(nc_doc, plan, demo, cat)[0] == []

    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    for prod_nid in ('integrate_residency', 'build_candidate', 'deliver'):
        prod_from = {i['from'] for i in by_id[prod_nid].get('inputs', [])}
        for forbidden_ds in ('contract:ds-ranking', 'contract:ds-speed-prompts', 'contract:ds-gsm8k-smoke',
                             'contract:ds-partial-ruler', 'contract:ds-unscreened-calib', 'contract:local-dirty-llama'):
            assert forbidden_ds not in prod_from, f'{prod_nid} illegally bound {forbidden_ds}!'

    # Production document IS bound appropriately; qualification step binds needs_qualification
    assert 'contract:doc-preload-note' in {i['from'] for i in by_id['integrate_residency']['inputs']}
    assert 'contract:ds-unscreened-calib' in {i['from'] for i in by_id['qualify_calib']['inputs']}
    assert '[resource_qualification:ds-unscreened-calib]' in ' '.join(by_id['qualify_calib']['outputs'][0]['criteria'])

    # Derivation log & deliver criteria record the non-production dataset block explicitly
    assert any(d['node'] == 'deliver' and d['rule'] == 'workspace_resource_blocked' for d in derivation)
    assert '[resource_gate]' in ' '.join(by_id['deliver']['outputs'][0]['criteria'])


def test_issue40_item3_pure_build_mimo_and_stories260k_no_overfitting_and_image_output(tmp_path: Path):
    """Issue #40 Item 3: MiMo & Stories260K pure build/delivery (scope.parts=[] / no changed parts) bind zero feature/analysis CCs and emit required image."""
    cat = plan_catalog.load()

    mimo = _pure_build_contract(
        contract_id='mimo-pure-build',
        model_name='Xiaomi MiMo-7B-RL MoE',
        request_text=(
            'Build stock llama.cpp container image at 9048bad8 for Xiaomi MiMo safetensors expert routing '
            'and cache size profile smoke bring-up on DGX Spark with zero engine source changes.'
        ),
    )
    stories = _pure_build_contract(
        contract_id='stories260k-pure-build',
        model_name='Stories260K',
        request_text=(
            'Compile and deliver stock llama.cpp runtime image for Stories260K event timing and startup '
            'verification on DGX Spark with no source code modifications.'
        ),
        relied_on_parts=[
            {
                'node_type': 'model-loading',
                'role': 'relied_on',
                'meaning': 'Open model files at startup and verify compatibility.',
                'why': 'Loads Stories260K GGUF weights with stock model-loading.',
            }
        ],
    )

    for label, doc in (('mimo', mimo), ('stories260k', stories)):
        sel = plan_select.context(doc, cat)
        assert sel['no_code_change'] is True, label
        assert sel['candidates'] == [], (label, sel['candidates'])
        assert sel['missing_capabilities'] == [], (label, sel['missing_capabilities'])
        assert sel['cc_resolution']['resolved'] == []
        assert sel['cc_resolution']['part_to_capsule'] == {}
        assert sel['cc_resolution']['gaps'] == []

        prompt_txt = ai_planner.build_prompt(doc, sel, catalog=cat)
        for forbidden_cc in (
            'weights.build_muse_nvfp4_reader',
            'observability.build_runtime_event_recorder',
            'engine.build_expert_weight_cache',
            'weights.build_weight_pack_compiler',
        ):
            assert forbidden_cc not in prompt_txt, f'{label}: {forbidden_cc} leaked into pure-build prompt'

        # Reject rogue IRs that try to inject source-changing feature capsules onto build steps
        rogue_ir = {
            'format': 'factory.plan-ir/1',
            'steps': [
                {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect.', 'depends_on': []},
                {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build.', 'depends_on': ['inspect_engine'],
                 'capsules': ['weights.build_muse_nvfp4_reader', 'factory.builder']},
                {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver.', 'depends_on': ['build_candidate']},
            ],
        }
        rogue_probs = plan_ir.problems(rogue_ir, sel, catalog=cat)
        assert any('source-changing or disallowed capsule' in p for p in rogue_probs), rogue_probs

        # Decoupled pure build + delivery stops at build_candidate -> deliver and binds only factory.* helpers
        clean_ir = {
            'format': 'factory.plan-ir/1',
            'preflight': [],
            'steps': [
                {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect stock llama.cpp checkout.', 'depends_on': []},
                {'id': 'build_candidate', 'kind': 'build',
                 'objective': 'Compile unmodified stock llama.cpp engine image for DGX Spark.',
                 'depends_on': ['inspect_engine']},
                {'id': 'deliver', 'kind': 'deliver',
                 'objective': 'Deliver verified engine image to lab manager.',
                 'depends_on': ['build_candidate']},
            ],
        }

        async def invoke_clean(_p: str, _s: str, payload=clean_ir) -> dict:
            return {'text': json.dumps(payload), 'identity': f'{label}-pure'}

        run_dir = tmp_path / f'plan-{label}'
        st = asyncio.run(ai_planner.synthesize(doc, run_dir, invoke=invoke_clean))
        assert st['state'] == 'succeeded', (label, st)

        c_doc = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
        nc = node_contract.from_contract(c_doc)
        by_id = {n['node_id']: n for n in nc['nodes']}

        # build_candidate produces required kind='image' (NOT source_bundle), and deliver consumes build_candidate.image
        assert by_id['build_candidate']['outputs'] and len(by_id['build_candidate']['outputs']) == 1
        img_out = by_id['build_candidate']['outputs'][0]
        assert img_out['name'] == 'image' and img_out['kind'] == 'image' and img_out.get('required', True) is True
        deliver_in = {i['name']: i['from'] for i in by_id['deliver']['inputs']}
        assert deliver_in['image'] == 'build_candidate.image'
        assert 'sources' not in deliver_in

        # Zero non-factory capsules anywhere in helpful_ccs, eligible_ccs, or ccs
        for n in nc['nodes']:
            for cc_id in [*(n['work'].get('helpful_ccs') or []), *(n['work'].get('eligible_ccs') or []),
                          *(e['cc'] for e in n.get('ccs', []))]:
                assert cc_id in plan_ir.PURE_BUILD_ALLOWED_CCS, f"{label}/{n['node_id']} bound forbidden CC {cc_id}"


def test_issue40_item4_operational_notes_excluded_from_scope_excludes():
    """Issue #40 Item 4: execution_constraints.operational_notes never enter /scope/excludes and live in provenance/execution/extensions."""
    star = copy.deepcopy(req.load(SHIPPED / 'star-deepseek-v2.contract.yaml'))
    star['execution_constraints']['operational_notes'] = [
        'The factory never starts a model: the lab agent runs every engine and every measurement.',
        'Work only in /Users/dev/checkout; no remotes or pushes.',
    ]
    contract = req.contract_of(star)
    excludes = contract['scope']['excludes']
    assert all('never starts a model' not in x and 'remotes or pushes' not in x for x in excludes), excludes
    assert excludes == ['Only the scoped engine components and contract checks.']

    prov_joined = ' '.join(contract['provenance']['notes'])
    assert 'never starts a model' in prov_joined
    assert 'remotes or pushes' in prov_joined
    assert '/Users/dev' not in prov_joined and '<host-path>' in prov_joined
    assert 'never starts a model' in contract['execution']['notes']
    assert '/Users/dev' not in contract['execution']['notes']
    seam_notes = contract['extensions']['factory.intent-seam']['operational_notes']
    assert len(seam_notes) == 2 and all('/Users/dev' not in n for n in seam_notes)


def test_issue40_item5_refreshed_6_compose_preset_clean_and_valid():
    """Issue #40 Item 5: 6-compose-ttft-features.contract.yaml has zero stale 92192d3/N-desc/met:unknown remnants and passes upstream + planner validation."""
    compose_path = SHIPPED / '6-compose-ttft-features.contract.yaml'
    raw_text = compose_path.read_text(encoding='utf-8')
    for forbidden in ('92192d3', 'N-desc', 'met: unknown'):
        assert forbidden not in raw_text, f'Stale token {forbidden!r} still in 6-compose-ttft-features.contract.yaml'
    assert 'stale' not in raw_text.lower()

    doc = req.load(compose_path)
    assert req.problems(doc) == []
    assert req.engine_info(doc)['description_status'] == 'described at pinned revision (9048bad8)'
    assert req.is_stale_description_status(req.engine_info(doc)['description_status']) is False
    assert req.acted_through_info(doc)['status'] == 'derived from engine description at pinned revision (9048bad8)'

    needs_by_id = {n['id']: n for n in req.open_info(doc)['needs']}
    assert 'N-desc' not in needs_by_id
    assert needs_by_id['N-model-files']['met'] is False
    assert all(isinstance(n['met'], bool) for n in needs_by_id.values())

    valid_dep_targets = {o['id'] for o in req.obligations_list(doc)} | set(needs_by_id)
    for ob in req.obligations_list(doc):
        for dep in ob.get('depends_on') or []:
            assert dep in valid_dep_targets, f"{ob['id']} has dangling dependency {dep!r}"

    contract_doc = req.contract_of(doc)
    contract_v2.validate(contract_doc)

    # Also validate against upstream system-ontology contract.schema.json
    from jsonschema import Draft202012Validator
    upstream_schema_path = (
        Path(__file__).resolve().parents[2] / 'system-ontology' / 'compiler' / 'references' / 'contract.schema.json'
    )
    upstream_schema = json.loads(upstream_schema_path.read_text(encoding='utf-8'))
    upstream_errors = list(Draft202012Validator(upstream_schema).iter_errors(doc))
    assert upstream_errors == [], [e.message for e in upstream_errors]


def test_audit_fixes_smoke_negation_schema_fallback_replan_and_model_routing(tmp_path: Path, monkeypatch):
    """Verify audit fixes: negated smoke clauses, workspace_resources schema, bundle fallback replan, and default_model_invoke."""
    from types import SimpleNamespace
    import sys

    demo_path = (
        Path(__file__).resolve().parents[2]
        / 'system-ontology'
        / 'compiler'
        / 'examples'
        / 'muse-nvfp4-task-input-demo'
        / 'contract.yaml'
    )
    demo = copy.deepcopy(req.load(demo_path))

    # 1. [P1-1] contract_v2.verify_inputs only checks production-eligible pinned inputs (documents), never laptop smoke datasets
    projected = req.contract_of(demo)
    assert sorted(projected['inputs'].keys()) == ['doc-nvfp4-brief', 'doc-preload-note']
    missing_locs = contract_v2.verify_inputs(projected, {'inputs': {}})
    assert missing_locs == ['doc-preload-note: no location', 'doc-nvfp4-brief: no location']

    # 2. [P1-2] Post-build measure steps are rejected at build-and-deliver boundary; deliver never binds smoke_only datasets
    cat = plan_catalog.load()
    sel = plan_select.context(demo, cat)
    bad_measure_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'needs': ['N-ranking'],
             'objective': 'Implement startup preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['integrate_residency']},
            {'id': 'measure_arms', 'kind': 'measure',
             'objective': 'Measure TTFT and quality across reference, off, and on arms (do not use smoke fixtures).',
             'depends_on': ['build_candidate']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified bundle.',
             'depends_on': ['build_candidate', 'measure_arms']},
        ],
    }
    assert any('lab_manager' in p for p in plan_ir.problems(bad_measure_ir, sel, catalog=cat))
    neg_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'needs': ['N-ranking'],
             'objective': 'Implement startup preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver',
             'objective': 'Deliver verified bundle for lab arms (do not use smoke fixtures).',
             'depends_on': ['build_candidate']},
        ],
    }
    nc_neg, plan_neg, _ = plan_compile.compile_plan(neg_ir, sel, demo, catalog=cat)
    assert plan_checks.run(nc_neg, plan_neg, demo, cat)[0] == []
    neg_by_id = {n['node_id']: n for n in nc_neg['nodes']}
    deliver_refs = {i['from'] for i in neg_by_id['deliver'].get('inputs', [])}
    assert 'contract:ds-speed-prompts' not in deliver_refs
    assert 'contract:ds-gsm8k-smoke' not in deliver_refs

    # 3. [P2-1] Malformed workspace_resources id / usage_scope rejected by req.problems(), and unknown usage_scope fails closed
    bad_ws = copy.deepcopy(demo)
    bad_ws['workspace_resources'] = {
        'datasets': [{'id': 'bad/slash/path', 'usage_scope': 'totally_invalid_enum'}]
    }
    assert req.problems(bad_ws) != []
    parsed_bad = req.workspace_resources_info(bad_ws)
    assert parsed_bad[0]['production_eligible'] is False

    # 4. [P1-3] _fallback_task_input_from_runtime produces a valid intent.contract/2 and completes full TLC replan without task_input.yaml
    pure_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Verify clean checkout.', 'depends_on': []},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build stock engine image.', 'depends_on': ['inspect_engine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver built engine image.', 'depends_on': ['build_candidate']},
        ],
    }
    fb_min = ai_planner._fallback_task_input_from_runtime(
        {'task_id': 'bundle-replan-task', 'objective': 'Build stock image', 'allowed_effects': ['workspace.read', 'process.exec']},
        {'contract_id': 'bundle-replan-task', 'version': 1},
        None,
    )
    assert req.problems(fb_min) == []

    async def replan_invoke(_p: str, _s: str) -> dict:
        return {'text': json.dumps(pure_ir), 'identity': 'fallback-replan'}

    bundle_home = tmp_path / 'bundle-home'
    (bundle_home / 'planner_handoff').mkdir(parents=True)
    replan_res = ai_planner.replan_for_scheduler(
        {
            'task_id': 'bundle-replan-task',
            '_base_dir': str(bundle_home),
            'objective': 'Build and deliver stock llama.cpp image',
            'allowed_effects': ['workspace.read', 'process.exec'],
            'source': {'subpath': 'llama.cpp', 'pre_integration_commit': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
        },
        {'contract_id': 'bundle-replan-task', 'version': 1},
        None,
        {'node_id': 'build_candidate', 'reason': 'retry clean image build', 'obs_id': 'obs-1'},
        invoke=replan_invoke,
    )
    assert replan_res['contract_version'] == 2
    assert (bundle_home / 'planner_handoff' / 'revisions' / f"{replan_res['contract_revision']}.json").is_file()

    # 5. [P2-2] Direct ai_planner.synthesize() honors FACTORY_AGENT_OPENAI_BASE_URL + FACTORY_PLANNER_MODEL via default_model_invoke()
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:18081/v1')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'direct-planner-model')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'sk-test')
    assert ai_planner.default_model_invoke() is ai_planner._jiuwen_replan_invoke

    async def fake_llm_invoke(_msgs):
        return SimpleNamespace(content=json.dumps(pure_ir), tool_calls=None, response_model='direct-planner-model', usage_metadata=None)

    monkeypatch.setitem(
        sys.modules,
        'openjiuwen.core.foundation.llm',
        SimpleNamespace(init_model=lambda *_a, **_kw: SimpleNamespace(invoke=fake_llm_invoke)),
    )
    direct_status = asyncio.run(ai_planner.synthesize(fb_min, tmp_path / 'plan-direct-model-api'))
    assert direct_status['state'] == 'succeeded', direct_status


def test_issue50_formal_measure_smoke_exclusion_analysis_cc_and_compiler_6_compose(tmp_path: Path):
    """Issue #50: formal measure nodes mentioning smoke never take smoke_only/partial datasets; no-code-change tasks bind requested analysis.* CCs; 6-compose passes check_core.py with 0 findings."""
    import subprocess
    import sys

    cat = plan_catalog.load()
    repo_root = Path(__file__).resolve().parents[2]
    demo = req.load(repo_root / 'system-ontology' / 'compiler' / 'examples' / 'muse-nvfp4-task-input-demo' / 'contract.yaml')
    sel_demo = plan_select.context(demo, cat)

    # 1. Post-build measure steps are rejected; clean build-and-deliver steps never bind smoke_only datasets
    objectives = {
        'measure_arms': 'Measure TTFT and decode on speed prompts across all arms once the smoke check has passed.',
        'measure_after_smoke': 'Measure TTFT and decode across reference, off and on arms after smoke verification succeeds.',
        'measure_full': 'Measure TTFT and decode on speed prompts across all arms on the full target workload.',
        'verify_smoke': 'Measure TTFT across all arms using ds-speed-prompts.',
    }
    for sid, obj in objectives.items():
        ir = {
            'format': 'factory.plan-ir/1',
            'preflight': [],
            'steps': [
                {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
                {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
                 'objective': 'Integrate startup preloader.', 'depends_on': ['inspect_engine']},
                {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate engine.', 'depends_on': ['integrate_residency']},
                {'id': sid, 'kind': 'measure', 'objective': obj, 'depends_on': ['build_candidate']},
                {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver.', 'depends_on': ['build_candidate', sid]},
            ],
        }
        assert any('lab_manager' in p for p in plan_ir.problems(ir, sel_demo, catalog=cat)), sid

    clean_demo_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned checkout.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Integrate startup preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate engine.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver to lab for full all-arm measurement.', 'depends_on': ['build_candidate']},
        ],
    }
    nc_clean, _, _ = plan_compile.compile_plan(clean_demo_ir, sel_demo, demo, catalog=cat)
    for nid in ('integrate_residency', 'build_candidate', 'deliver'):
        node = next(n for n in nc_clean['nodes'] if n['node_id'] == nid)
        contract_refs = [i['from'] for i in node.get('inputs', []) if i['from'].startswith('contract:')]
        assert not (set(contract_refs) & {'contract:ds-ranking', 'contract:ds-speed-prompts', 'contract:ds-gsm8k-smoke'}), (nid, contract_refs)

    # 2. Exact Issue #50 Repro 2: no-code-change pre-build investigate step binds analysis.expert_routing_profile while excluding source-changing CCs
    stock_doc = _pure_build_contract(
        contract_id='stock-routing-profile',
        model_name='Stories260K',
        request_text='Profile expert routing per layer on the stock engine with no source change.',
    )
    sel_stock = plan_select.context(stock_doc, cat)
    assert sel_stock['no_code_change'] is True
    assert sel_stock['candidates'] == []

    routing_step = {
        'id': 'rank_routing',
        'kind': 'investigate',
        'depends_on': ['inspect_engine'],
        'objective': 'Rank routed experts per layer from a routing trace of the stock engine.',
    }
    version_step = {
        'id': 'version_probe',
        'kind': 'investigate',
        'depends_on': ['inspect_engine'],
        'objective': 'Inspect stock checkout build flags and memory limits.',
    }
    assert 'analysis.expert_routing_profile' in plan_ir._match_helper_for_step(routing_step, cat['capsules'], sel_stock)
    assert 'analysis.expert_routing_profile' not in plan_ir._match_helper_for_step(version_step, cat['capsules'], sel_stock)

    profile_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect stock llama.cpp checkout.', 'depends_on': []},
            {'id': 'rank_routing', 'kind': 'investigate',
             'objective': 'Rank routed experts per layer from a routing trace of the stock engine.',
             'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build stock llama.cpp engine image.',
             'depends_on': ['rank_routing']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver stock image and routing profile.',
             'depends_on': ['build_candidate']},
        ],
    }

    async def inv_prof(_p: str, _s: str) -> dict:
        return {'text': json.dumps(profile_ir), 'identity': 'issue50-profile'}

    prof_dir = tmp_path / 'plan-stock-routing'
    prof_status = asyncio.run(ai_planner.synthesize(stock_doc, prof_dir, invoke=inv_prof))
    assert prof_status['state'] == 'succeeded', prof_status
    prof_nc = node_contract.from_contract(json.loads((prof_dir / 'contract.json').read_text(encoding='utf-8')))
    rank_node = next(n for n in prof_nc['nodes'] if n['node_id'] == 'rank_routing')
    assert 'analysis.expert_routing_profile' in rank_node['work']['helpful_ccs']
    assert 'analysis.expert_routing_profile' in rank_node['work']['eligible_ccs']

    # 3. Issue #50 Part 3: 6-compose-ttft-features.contract.yaml passes real compiler check_core.py (16 checks, 0 findings)
    compose_path = SHIPPED / '6-compose-ttft-features.contract.yaml'
    compose_doc = req.load(compose_path)
    req_payload = {
        'origin': compose_doc['basis']['request']['origin'],
        'description': compose_doc['objective']['request'],
        'target': {
            'model': compose_doc['subject']['model']['name'],
            'hardware': compose_doc['subject']['machine']['name'],
        },
        'source': {
            'repository': compose_doc['subject']['engine']['repository'],
            'revision': compose_doc['subject']['engine']['revision'],
        },
        'constraints': {
            'allowed_effects': compose_doc['execution_constraints']['allowed_effects'],
            'budget': compose_doc['execution_constraints']['budget'],
        },
        'notes': compose_doc['execution_constraints']['operational_notes'],
    }
    req_json_path = tmp_path / '6-compose.request.json'
    req_json_path.write_text(json.dumps(req_payload, indent=2) + '\n', encoding='utf-8')
    check_res = subprocess.run(
        [
            sys.executable,
            '-B',
            str(repo_root / 'system-ontology' / 'compiler' / 'scripts' / 'check_core.py'),
            '--request', str(req_json_path),
            '--contract', str(compose_path),
            '--ontology', str(repo_root / 'system-ontology'),
            '--quiet',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert check_res.returncode == 0, check_res.stdout + check_res.stderr
    assert '0 findings' in check_res.stdout




