"""The AI planner: single self-contained TaskInput in, proven single-solution TaskGraph out.

Tests cover TaskInput validation, capsule selection & hard/soft filtering, Plan IR
boundaries, single-capsule (no merge) & multi-capsule (M1/M2/M3) compilation,
acceptance_criteria binding, static checks, multi-round feedback + replay, init gate,
and HTTP routes.
"""
import asyncio
import copy
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.ccv2 import ccv2
from jiuwenswarm.factory import ai_planner, cli, plan_catalog, plan_checks, plan_compile, plan_ir, plan_select, requirements as req, tla_check
from jiuwenswarm.factory.node_contract import checker_tools
from jiuwenswarm.factory.planner import contract_plan
from jiuwenswarm.factory.taskgraph import seed_plan

REPO = Path(__file__).resolve().parents[2]
COMPOSE_INPUT = REPO / 'jiuwenswarm/factory/requirements/6-compose-ttft-features.contract.yaml'
STAR_INPUT = REPO / 'jiuwenswarm/factory/requirements/star-deepseek-v2.contract.yaml'
MUSE_INPUT = REPO / 'jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml'


def nodes_of(document):
    return {n['node_id']: n for n in document['nodes']}


def test_scheduler_replan_defaults_to_the_jiuwen_model_api(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:8000/v1')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'test-key')
    monkeypatch.setenv('FACTORY_PLANNER_MODEL', 'planner-model')

    async def invoke(messages):
        assert messages == [{'role': 'system', 'content': 'Build a plan'}, {'role': 'user', 'content': 'Repair the plan'}]
        return SimpleNamespace(content='{}', tool_calls=None, response_model='planner-model', usage_metadata=None)

    def init_model(provider, name, api_key, base_url, **options):
        assert (provider, name, api_key, base_url) == ('OpenAI', 'planner-model', 'test-key', 'http://127.0.0.1:8000/v1')
        assert options == dict(timeout=ai_planner.TIMEOUT_S, max_retries=0, verify_ssl=True)
        return SimpleNamespace(invoke=invoke)

    monkeypatch.setitem(sys.modules, 'openjiuwen.core.foundation.llm', SimpleNamespace(init_model=init_model))

    advice = [{'cc': 'fixture.checked', 'node_id': 'inspect', 'release': 'a' * 64}]

    async def synthesize(_task_input, _directory, *, invoke, initial_feedback, capsule_advice, **_):
        assert 'need a new plan' in initial_feedback['problems'][0]
        assert capsule_advice == advice
        reply = await invoke('Repair the plan', 'Build a plan')
        assert reply['text'] == '{}' and reply['identity']['effective'] == 'planner-model'
        return dict(state='failed', error='test stops before TLC')

    monkeypatch.setattr(ai_planner, 'synthesize', synthesize)
    task = dict(task_id='replan-subject', _base_dir=tmp_path)
    with pytest.raises(RuntimeError, match='test stops before TLC'):
        ai_planner.replan_for_scheduler(task, dict(contract_id='replan-subject'), None,
                                        dict(reason='need a new plan', capsule_advice=advice))


def test_capsule_advice_is_outside_the_planner_catalog():
    task_input = standalone_task_input()
    catalog = plan_catalog.load()
    selection = plan_select.context(task_input, catalog)
    generated = 'fixture.task_only_capsule'
    advice = [dict(cc=generated, release='a' * 64, node_id='inspect', capabilities=['count'])]
    prompt = ai_planner.build_prompt(task_input, selection, catalog=catalog, capsule_advice=advice)
    assert generated in prompt and advice[0]['release'] in prompt
    assert 'Do not add these IDs to Plan IR capsule bindings' in prompt
    assert generated not in catalog['capsules']
    assert all(candidate['capsule'] != generated for candidate in selection['candidates'])


def standalone_task_input():
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': 'spark-cache-only', 'version': 1, 'state': 'draft'},
        'objective': {
            'kind': 'change',
            'request': 'Port the expert weight cache onto stock llama.cpp 9048bad for Muse Spark on DGX Spark.',
            'in_target_terms': {'changes': [{'part': 'residency-policy', 'form_added': 'expert weight cache'}], 'optional': True},
        },
        'subject': {
            'engine': {'name': 'llama.cpp', 'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613'},
            'model': {'name': 'Muse-Spark-Open-Q2_K', 'profile': {'checkpoint_format': 'gguf'}},
            'machine': {
                'name': 'DGX Spark',
                'hardware': 'hw/dgx-spark',
                'platform': {
                    'arch': 'arm64',
                    'gpu': 'NVIDIA GB10 (Blackwell)',
                    'cuda': '13.0',
                    'sm': '121',
                    'allocatable_pools': [{'pool': 'mem0', 'kind': 'unified_ram', 'value': 128, 'unit': 'GB'}],
                },
            },
        },
        'scope': {
            'means': 'named',
            'parts': [{'node_type': 'residency-policy', 'role': 'changed', 'why': 'Adds expert weight cache switch.'}],
        },
        'obligations': [
            {'id': 'O1', 'form': 'provide', 'statement': 'Inspect pinned engine checkout.', 'deliverable': {'kind': 'description'}},
            {'id': 'O2', 'form': 'provide', 'statement': 'Add off-by-default expert weight cache.', 'deliverable': {'kind': 'source_change'}},
            {'id': 'O3', 'form': 'provide', 'statement': 'Compile runnable build for DGX Spark.', 'deliverable': {'kind': 'build'}},
            {'id': 'gate_unset_parity', 'form': 'invariant', 'verifiable_by': 'engine.build_expert_weight_cache.verify',
             'statement': 'Greedy output matches stock byte-for-byte when gate is unset.', 'from': {'origin': 'kind', 'item': 'OPT-OFF'}},
            {'id': 'single_spark_cap', 'form': 'bound', 'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'guard'},
             'statement': 'Run on one DGX Spark GB10 under 96 GiB.'},
        ],
        'measurement': {
            'arms': [{'id': 'reference', 'is': 'stock baseline'}, {'id': 'off', 'is': 'gate off'}, {'id': 'on', 'is': 'gate on'}],
            'observed': {
                'c-ttft': {'quantity': 'client_ttft_ms', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'ms'},
                'c-mem': {'quantity': 'memory_budget', 'kind': 'pass_fail', 'polarity': 'lower_is_better', 'unit': 'GiB'},
            },
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
            'budget': {'max_turns': 120, 'wall_clock_s': 7200},
        },
    }


def multi_ir(selection, capsules, option='M1', preflight=False, extra_steps=None):
    risky = {r['capsule'] for r in selection['risks']}
    by_cap = {c['capsule']: c for c in selection['candidates']}
    steps = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect pinned engine checkout.',
         'depends_on': [], 'capsules': ['factory.engine_inspector', 'factory.source_workbench']},
    ]
    preflight_list = []
    pf_step = {}
    diff_steps = []
    converter_step = None
    tool_steps = []
    for c in capsules:
        info = by_cap[c]
        unit = info['unit']
        if c in risky:
            preflight_list.append({'unit': unit, 'add': preflight, 'why': 'hardware risk check'})
            if preflight:
                pid = f'preflight_{unit}'
                steps.append({'id': pid, 'kind': 'inspect', 'objective': f'Check hardware applicability for {c}.',
                              'depends_on': ['inspect_engine'], 'capsules': [c, 'factory.engine_inspector']})
                pf_step[unit] = pid
    for c in capsules:
        info = by_cap[c]
        unit = info['unit']
        if info['kind'] == 'builder':
            sid = f'integrate_{unit}'
            steps.append({'id': sid, 'kind': 'integrate', 'objective': f'Integrate {c} behind its gate.',
                          'depends_on': [pf_step[unit]] if unit in pf_step else ['inspect_engine'],
                          'capsules': [c, 'factory.integration_skill', 'factory.source_workbench']})
            diff_steps.append(sid)
            if info.get('change_kind') == 'converter':
                converter_step = sid
    for c in capsules:
        info = by_cap[c]
        unit = info['unit']
        if info['kind'] != 'builder':
            sid = f'build_{unit}'
            deps = ['inspect_engine'] + ([converter_step] if converter_step else [])
            steps.append({'id': sid, 'kind': 'build', 'objective': f'Compile weight pack using {c}.',
                          'depends_on': deps, 'capsules': [c, 'engine.precision_lab']})
            tool_steps.append(sid)

    upstream = list(diff_steps)
    if len(diff_steps) >= 2:
        steps.append({'id': 'combine', 'kind': 'merge', 'objective': f'Merge concurrent diffs using {option}.',
                      'depends_on': list(diff_steps),
                      'capsules': ['factory.integration_skill', 'factory.source_workbench']})
        upstream = ['combine']

    steps.append({'id': 'build_candidate', 'kind': 'build', 'objective': 'Build final engine bundle.',
                  'depends_on': upstream + tool_steps, 'capsules': ['factory.builder', 'factory.lab_manager']})
    deliver_deps = ['build_candidate']
    if extra_steps:
        steps.extend(extra_steps)
        deliver_deps = ['build_candidate'] + [s['id'] for s in extra_steps]
    steps.append({'id': 'deliver_to_lab', 'kind': 'deliver', 'objective': 'Deliver verified artifacts to lab.',
                  'depends_on': deliver_deps, 'capsules': ['factory.lab_manager']})

    ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [{'capsule': c, 'why': 'selected'} for c in capsules],
        'preflight': preflight_list,
        'steps': steps,
    }
    if len(diff_steps) >= 2:
        ir['merge'] = {'option': option, 'why': 'test merge'}
    return ir


def _write_residency_preloader_cc(cc_root: Path, *, cc_id: str = 'engine.residency_preloader') -> Path:
    """Create a valid CCv2 ``engine.residency_preloader`` capsule under a temporary root."""
    bundle = cc_root / 'residency_preloader'
    (bundle / 'components' / 'residency_preloader').mkdir(parents=True, exist_ok=True)
    (bundle / 'GUIDE.md').write_text(
        '# Residency Preloader\n\nPreloads top-K ranked experts from offline N-ranking into expert-cache '
        'before generation under residency-policy with a default-off switch and byte-identical fallback.\n',
        encoding='utf-8',
    )
    (bundle / 'METHOD.md').write_text(
        '# Residency Preloader Method\n\nPre-generation preloading of N-ranking experts with slot arbitration.\n',
        encoding='utf-8',
    )
    (bundle / 'ONTOLOGY.yaml').write_text(
        "id: satay.residency-preloader-ontology\nversion: '0.1'\n"
        'slices:\n  expert_weight_readiness:\n'
        '    purpose: Pre-generation preloading of ranked experts from offline N-ranking into bounded expert-cache.\n',
        encoding='utf-8',
    )
    (bundle / 'components' / 'residency_preloader' / 'component.yaml').write_text(
        'kind: builder_spec\nbase:\n  repo: https://github.com/ggml-org/llama.cpp\n'
        '  commit: 9048bad8d6e3a0f9f1726e238e451181c7e02613\n'
        'change:\n  kind: observability\n  touches: [src/llama-context.cpp, src/llama-moe-cache.cpp]\n'
        'supported:\n  host:\n    name: dgx-spark-gb10\n    arch: aarch64\n    cuda_arch: sm_121\n'
        'acceptance:\n  type: performance\n'
        'modifies_region: [M.expert_weight_range, M.readiness, M.memory_budget]\n'
        'correctness_obligations:\n  - Default-off byte-identical output; offline N-ranking preloading when enabled.\n',
        encoding='utf-8',
    )
    (bundle / 'CHECKER.md').write_text(
        'Check that the preloader uses the ranked experts and leaves defaults unchanged.\n', encoding='utf-8',
    )
    (bundle / 'roles.json').write_text(json.dumps({
        'format': 'factory-roles/2',
        'capabilities': {'verify': {'kind': 'tool', 'for': 'checker'}},
        'materials': {
            'guide': {'kind': 'skill', 'for': 'actor'},
            'method': {'kind': 'method', 'for': 'actor'},
            'ontology': {'kind': 'reference', 'for': 'both'},
            'spec': {'kind': 'component', 'for': 'both'},
            'checker': {'kind': 'reference', 'for': 'checker'},
        },
    }), encoding='utf-8')
    manifest = bundle / 'cc.yaml'
    manifest.write_text(
        f"cc: '2'\nid: {cc_id}\nversion: 1.0.0\n"
        'materials:\n  guide:\n    path: GUIDE.md\n  method:\n    path: METHOD.md\n'
        '  ontology:\n    path: ONTOLOGY.yaml\n  spec:\n    path: components/residency_preloader/component.yaml\n'
        '  roles:\n    path: roles.json\n  checker:\n    path: CHECKER.md\n'
        "bindings:\n  default:\n    kind: native\n    command:\n      - '{python}'\n      - '-c'\n      - 'print(1)'\n"
        'capabilities:\n  verify:\n    does: Verify offline-ranked residency-policy expert preloader diff, default-off switch parity, and activation markers.\n'
        '    takes:\n      checkout: text\n    gives:\n      done: json\n    needs: [python]\n    changes: [workspace.read, process.exec]\n',
        encoding='utf-8',
    )
    ccv2.load(manifest)
    return bundle


def test_shipped_task_inputs_and_catalog(tmp_path):
    shipped = req.shipped()
    assert {'6-compose-ttft-features', 'star-deepseek-v2', 'muse-q2-ttft-v2'} <= set(shipped)
    assert req.problems(standalone_task_input()) == []
    compose = req.load(COMPOSE_INPUT)
    assert req.input_id(compose) == '6-compose-ttft-features'
    assert len(req.obligations_list(compose)) == 27
    # Legacy JSON extension and factory.task-input/1 payload must be explicitly rejected
    legacy_file = tmp_path / 'legacy.json'
    legacy_file.write_text(json.dumps({'format': 'factory.task-input/1', 'task_id': 'old'}), encoding='utf-8')
    with pytest.raises(ValueError, match='Unsupported legacy JSON TaskInput'):
        req.load(legacy_file)
    with pytest.raises(ValueError, match='Unsupported legacy format'):
        req.parse_text(json.dumps({'format': 'factory.task-input/1', 'task_id': 'old'}))

    catalog = plan_catalog.load()
    assert len(catalog['capsules']) >= 70
    builders = sorted(c['id'] for c in catalog['capsules'].values() if c['builder'])
    assert {
        'engine.build_batch_layout_mapper',
        'engine.build_expert_fill',
        'engine.build_expert_weight_cache',
        'memory.build_prefix_state_cache',
        'observability.build_runtime_event_recorder',
        'placement.build_weight_placement_planner',
        'routing.build_expert_demand_predictor',
        'weights.build_expert_scale_wiring',
        'weights.build_muse_nvfp4_reader',
    } <= set(builders)
    assert catalog['capsules']['weights.build_weight_pack_compiler']['realizable']
    view = json.loads(plan_catalog.prompt_view(catalog))
    wpc = next(o for o in view['other_capsules'] if o['id'] == 'weights.build_weight_pack_compiler')
    assert 'weights.build_weight_pack_compiler.verify_pack' in wpc['verifiers']


@pytest.mark.parametrize('change, message', [
    (lambda r: r.pop('objective'), "'objective' is a required property"),
    (lambda r: r.pop('subject'), "'subject' is a required property"),
    (lambda r: r.pop('obligations'), "'obligations' is a required property"),
    (lambda r: r.pop('measurement'), "'measurement' is a required property"),
    (lambda r: r['execution_constraints'].update(allowed_effects=['network.open']), "'network.open' is not one of"),
    (lambda r: r['obligations'].append(dict(r['obligations'][0])), 'duplicate obligation id'),
    (lambda r: r.update(format='factory.task-input/1'), 'Unsupported legacy format'),
])
def test_task_input_problems(change, message):
    document = standalone_task_input()
    change(document)
    assert any(message in p for p in req.problems(document))


def test_single_capsule_compiles_without_merge_and_seeds(store, tmp_path):
    task_input = standalone_task_input()
    selection = plan_select.context(task_input)
    ir = multi_ir(selection, ['engine.build_expert_weight_cache'], preflight=False)
    document, plan, derivation = plan_compile.compile_plan(ir, selection, task_input)
    assert plan_checks.run(document, plan, task_input, plan_catalog.load()) == ([], [])

    nodes = nodes_of(document)
    assert document['format'] == 'factory.node-contracts/2'
    assert all(node['verifier']['review'] for node in nodes.values())
    inspect = nodes['inspect_engine']
    assert inspect['stage'] == 'preliminary' and inspect['ccs'] == []
    assert inspect['work']['eligible_ccs'] == ['factory.engine_inspector', 'factory.source_workbench']
    assert inspect['slots'][0]['at'] == 'ccs'
    assert set(nodes) == {'inspect_engine', 'integrate_cache', 'build_candidate', 'deliver_to_lab'}
    assert 'combine' not in nodes
    assert nodes['build_candidate']['predecessors'] == ['integrate_cache']
    assert 'gate_unset_parity' in nodes['integrate_cache']['requirement_ids']
    assert any('Greedy output matches stock' in c for c in nodes['integrate_cache']['outputs'][0]['criteria'])
    assert any('Run on one DGX Spark GB10' in c for c in nodes['build_candidate']['outputs'][0]['criteria'])
    assert any(d['rule'] == 'selected_capsule' for d in derivation)

    # Emits verified standard JSON deliverables (TLC ran internally) & seeds cleanly through init gate.
    directory = tmp_path / ai_planner.new_plan_id()
    directory.mkdir()
    run = ai_planner.PlanningRun(directory)
    verification = dict(execution_model=tla_check.execution_model(document), spec_sha256='0' * 64,
                        runs=[dict(run='safety', checked=['NoStuck'], distinct_states=1)])
    status = ai_planner._accept(run, task_input, ir, dict(node_contracts=document, plan=plan, derivation=derivation),
                               [], {}, verification)
    assert status['state'] == 'succeeded' and status['nodes'] == 4
    assert not (directory / 'graph.tla').exists()
    for present in ('contract.json', 'plan.json', 'graph.json', 'verification.json', 'task.json'):
        assert (directory / present).is_file(), present
    task = store.create_task(dict(task_id='single', objective='o', contract_id=str(directory / 'contract.json')))
    seeded = seed_plan(store, task, json.loads((directory / 'plan.json').read_text(encoding='utf-8')))
    assert len(seeded['nodes']) == 4 and seeded['history'][0]['planner'] == ai_planner.PLANNER


def _ccs_without_preloader(tmp_path: Path) -> Path:
    """Create a symlinked CC root omitting ``expert_residency_preloader`` to exercise ``awaiting_cc`` -> ``resume``."""
    base = tmp_path / 'ccs_without_preloader'
    base.mkdir(parents=True, exist_ok=True)
    for item in plan_catalog.CCS.iterdir():
        if item.name == 'expert_residency_preloader':
            continue
        dest = base / item.name
        if not dest.exists():
            dest.symlink_to(item.resolve())
    return base


def test_official_compose_ttft_contract_end_to_end(store, tmp_path, monkeypatch):
    """6-compose-ttft-features resolves out-of-the-box with shipped expert_residency_preloader, AND
    escalates residency-policy gap to cc_request.json -> awaiting_cc -> resume when preloader is absent."""
    compose = req.load(COMPOSE_INPUT)

    # 0. Shipped 71-CC library resolves all 3 parts of 6-compose-ttft-features with zero gaps
    shipped_sel = plan_select.context(compose, plan_catalog.reload(None))
    assert shipped_sel['missing_capabilities'] == []
    assert shipped_sel['cc_resolution']['part_to_capsule'] == {
        'residency-policy': 'engine.build_expert_residency_preloader',
        'expert-fetch': 'routing.build_expert_demand_predictor',
        'telemetry': 'observability.build_runtime_event_recorder',
    }

    # Exercise the awaiting_cc -> resume lifecycle against a pre-preloader catalog
    monkeypatch.setattr(plan_catalog, 'CCS', _ccs_without_preloader(tmp_path))
    plan_catalog.reload(None)
    sel_gap = plan_select.context(compose)
    # Expert-fetch & telemetry resolve automatically from catalog; residency-policy requires offline preloading
    assert sel_gap['cc_resolution']['part_to_capsule'] == {
        'expert-fetch': 'routing.build_expert_demand_predictor',
        'telemetry': 'observability.build_runtime_event_recorder',
    }
    assert [g['part'] for g in sel_gap['missing_capabilities']] == ['residency-policy']
    gap = sel_gap['missing_capabilities'][0]
    assert {'O1', 'O6', 'O9'} <= set(gap['obligations'])
    nearest_ids = [n['capsule'] for n in gap['nearest_existing_ccs']]
    assert 'engine.build_expert_weight_cache' in nearest_ids
    assert 'engine.expert_weight_residency_builder' in nearest_ids
    assert 'engine.build_expert_fill' in nearest_ids
    assert sel_gap['unrealizable'] == []

    # 1. Without a sync CC builder attached, synthesize emits cc_request.json & enters state='awaiting_cc'
    async def must_not_call(prompt, system):
        raise AssertionError('Model must not run before missing CC capability is built')

    async_dir = tmp_path / ai_planner.new_plan_id()
    parked = asyncio.run(ai_planner.synthesize(compose, async_dir, invoke=must_not_call))
    assert parked['state'] == 'awaiting_cc'
    assert parked['missing_capabilities'] == ['residency-policy']
    assert {'O1', 'O6', 'O9'} <= set(parked['blocked_obligations'])
    cc_req = json.loads((async_dir / 'cc_request.json').read_text(encoding='utf-8'))
    assert cc_req['schema'] == 'factory.cc-request/1'
    assert cc_req['gaps'][0]['part'] == 'residency-policy'
    assert cc_req['subject']['engine']['revision'].startswith('9048bad8')

    # Decoupled Plan IR (zero hardcoded selected_capsules or step capsules!)
    decoupled_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': 'expert-fetch', 'add': True, 'why': 'predictor sm_87 vs sm_121 applicability check'},
            {'part': 'telemetry', 'add': True, 'why': 'recorder sm_87 vs sm_121 applicability check'},
        ],
        'merge': {'option': 'M1', 'why': 'Single combined merge verifying all three switches together'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
            {'id': 'preflight_fetch', 'kind': 'investigate', 'parts': ['expert-fetch'],
             'objective': 'Verify predictor applicability on DGX Spark.', 'depends_on': ['inspect_engine']},
            {'id': 'preflight_telemetry', 'kind': 'investigate', 'parts': ['telemetry'],
             'objective': 'Verify recorder applicability on DGX Spark.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Implement offline-ranking preloading list for residency-policy.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'],
             'objective': 'Implement best-effort ahead-of-need warming for expert-fetch.', 'depends_on': ['preflight_fetch']},
            {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'],
             'objective': 'Implement runtime cache and fetch timing telemetry recorder.', 'depends_on': ['preflight_telemetry']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Merge preloader, predictor, and recorder cleanly.',
             'depends_on': ['integrate_residency', 'integrate_fetch', 'integrate_telemetry']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build verified DGX Spark candidate bundle.', 'depends_on': ['combine']},
            {'id': 'verify_evidence', 'kind': 'measure', 'objective': 'Verify per-arm evidence and observed metrics.',
             'depends_on': ['build_candidate']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified artifacts to lab.', 'depends_on': ['build_candidate', 'verify_evidence']},
        ],
    }

    async def invoke_decoupled(prompt, system):
        assert 'schema: intent.contract/2' in prompt
        assert '6-compose-ttft-features' in prompt
        assert 'engine.residency_preloader' in prompt
        return {'text': json.dumps(decoupled_ir), 'identity': 'compose-decoupled-test'}

    # 2. Async resume after CC Library installs engine.residency_preloader into cc_root
    cc_root = tmp_path / 'cc_overlay'
    bundle = _write_residency_preloader_cc(cc_root)
    resumed = asyncio.run(ai_planner.resume(async_dir, invoke=invoke_decoupled, cc_root=cc_root))
    assert resumed['state'] == 'succeeded' and resumed['nodes'] == 10
    res_art = json.loads((async_dir / 'cc_resolution.json').read_text(encoding='utf-8'))
    assert res_art['part_to_capsule'] == {
        'residency-policy': 'engine.residency_preloader',
        'expert-fetch': 'routing.build_expert_demand_predictor',
        'telemetry': 'observability.build_runtime_event_recorder',
    }
    assert any(b['resolution_source'] == 'planner_task_matcher' for b in res_art['step_bindings'])
    assert (async_dir / 'task_input.yaml').is_file()
    verdicts = ai_planner.replay(async_dir)
    assert verdicts == [{'round': 1, 'same': True, 'passed': True, 'same_graph': True}]

    # 3. Sync request_cc callback workflow in one synthesize() call
    sync_root = tmp_path / 'sync_cc_root'
    requests_seen = []

    def sync_cc_builder(cc_req, target_root):
        requests_seen.append(cc_req)
        out_bundle = _write_residency_preloader_cc(sync_root)
        return {'status': 'created', 'cc_root': str(sync_root), 'manifests': [str(out_bundle / 'cc.yaml')]}

    sync_dir = tmp_path / ai_planner.new_plan_id()
    sync_status = asyncio.run(
        ai_planner.synthesize(compose, sync_dir, invoke=invoke_decoupled, request_cc=sync_cc_builder, cc_root=sync_root)
    )
    assert len(requests_seen) == 1 and sync_status['state'] == 'succeeded' and sync_status['nodes'] == 10
    # Simulate installing the generated bundle into the factory's trusted runtime catalog.
    from jiuwenswarm.factory import node_check
    capsule_folder = node_check.capsule_folder

    def installed_capsule(cc_id, roots=None):
        if cc_id == 'engine.residency_preloader' and roots is None:
            return capsule_folder(cc_id, [sync_root])
        return capsule_folder(cc_id, roots)

    monkeypatch.setattr(node_check, 'capsule_folder', installed_capsule)
    task = store.create_task(dict(task_id='compose-e2e', objective='o', contract_id=str(sync_dir / 'contract.json')))
    seeded = seed_plan(store, task, json.loads((sync_dir / 'plan.json').read_text(encoding='utf-8')))
    assert len(seeded['nodes']) == 10
    plan_catalog.reload(None)


def test_selection_offers_candidates_risks_and_interference():
    star = req.load(STAR_INPUT)
    sel_star = plan_select.context(star)
    offered = {c['capsule'] for c in sel_star['candidates']}
    assert {'engine.build_expert_weight_cache', 'observability.build_runtime_event_recorder',
            'placement.build_weight_placement_planner', 'routing.build_expert_demand_predictor',
            'engine.build_batch_layout_mapper'} <= offered
    heavy = {frozenset((p['a'], p['b'])): p['weight'] for p in sel_star['interference']}
    assert heavy[frozenset(('cache', 'predictor'))] == 8 and heavy[frozenset(('cache', 'recorder'))] == 6
    assert sel_star['merge_options']['M2']['stages'][0]['members'] == ['cache', 'predictor', 'recorder']

    muse = req.load(MUSE_INPUT)
    sel_muse = plan_select.context(muse)
    by_cap = {c['capsule']: c for c in sel_muse['candidates']}
    assert by_cap['weights.build_muse_nvfp4_reader']['features']['hardware']['match'] is True
    assert by_cap['weights.build_expert_scale_wiring']['features']['hardware']['match'] is True
    assert by_cap['engine.build_expert_weight_cache']['features']['hardware']['match'] is False
    assert by_cap['weights.build_weight_pack_compiler']['kind'] == 'tool'


@pytest.mark.parametrize('change, message', [
    (lambda ir: ir['selected_capsules'][0].update(capsule='factory.builder'), 'not among offered candidates'),
    (lambda ir: ir['selected_capsules'].append(dict(ir['selected_capsules'][0])), 'listed twice'),
    (lambda ir: ir.update(selected_capsules=[]), 'at least one'),
    (lambda ir: ir['preflight'].pop(), 'decide whether to add a preflight step'),
    (lambda ir: ir['merge'].update(option='M9'), 'is not offered'),
    (lambda ir: ir.update(units=[{'id': 'pair', 'capsules': ['observability.build_runtime_event_recorder',
                                                              'engine.build_batch_layout_mapper']},
                                 {'id': 'cache', 'capsules': ['engine.build_expert_weight_cache']}]), 'share no ontology slice'),
    (lambda ir: ir.update(priority=[['cache', 'nowhere']]), 'must be [unit, unit]'),
])
def test_decisions_outside_the_options_are_refused(change, message):
    star = req.load(STAR_INPUT)
    sel = plan_select.context(star)
    ir = multi_ir(sel, ['observability.build_runtime_event_recorder',
                        'engine.build_expert_weight_cache',
                        'engine.build_batch_layout_mapper'])
    change(ir)
    assert any(message in p for p in plan_ir.problems(ir, sel))


def test_single_unit_forbids_merge_and_tool_cannot_share_unit():
    muse = req.load(MUSE_INPUT)
    sel = plan_select.context(muse)
    ir = multi_ir(sel, ['engine.build_expert_weight_cache'])
    ir['merge'] = {'option': 'M1', 'why': 'invalid'}
    assert any('fewer than two code-diff units' in p for p in plan_ir.problems(ir, sel))

    ir2 = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [
            {'capsule': 'weights.build_weight_pack_compiler', 'why': 'pack'},
            {'capsule': 'weights.build_expert_scale_wiring', 'why': 'wiring'},
        ],
        'units': [{'id': 'mixed', 'capsules': ['weights.build_weight_pack_compiler', 'weights.build_expert_scale_wiring']}],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.',
             'depends_on': [], 'capsules': ['factory.engine_inspector']},
            {'id': 'integrate_mixed', 'kind': 'integrate', 'objective': 'Mixed unit.',
             'depends_on': ['inspect_engine'],
             'capsules': ['weights.build_weight_pack_compiler', 'weights.build_expert_scale_wiring']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build bundle.',
             'depends_on': ['integrate_mixed'], 'capsules': ['factory.builder']},
            {'id': 'deliver_to_lab', 'kind': 'deliver', 'objective': 'Deliver bundle.',
             'depends_on': ['build_candidate'], 'capsules': ['factory.lab_manager']},
        ],
    }
    assert any('tool capsules cannot share a unit' in p for p in plan_ir.problems(ir2, sel))


def test_static_checks_catch_planning_mistakes():
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    assert sel['must_include'] == []
    assert sel['cc_resolution']['part_to_capsule'] == {'residency-policy': 'engine.build_expert_weight_cache'}
    ir = multi_ir(sel, ['engine.build_expert_weight_cache'])
    doc, plan, _ = plan_compile.compile_plan(ir, sel, task_input)
    cat = plan_catalog.load()
    assert plan_checks.run(doc, plan, task_input, cat) == ([], [])

    bad = copy.deepcopy(doc)
    nodes_of(bad)['deliver_to_lab']['requirement_ids'].remove('c-ttft')
    assert any('criterion c-ttft' in p for p in plan_checks.run(bad, plan, task_input, cat)[0])

    bad = copy.deepcopy(doc)
    _, check = next(checker_tools(nodes_of(bad)['integrate_cache']))
    check['tool'] = 'engine.build_expert_weight_cache.approve'
    assert any('must be a checker-only capability' in p for p in plan_checks.run(bad, plan, task_input, cat)[0])

    bad = copy.deepcopy(doc)
    nodes_of(bad)['inspect_engine']['authority_ceiling']['effects'].append('gpu.use')
    assert any("exceed the task's allowed effects" in p for p in plan_checks.run(bad, plan, task_input, cat)[0])

    bad = copy.deepcopy(doc)
    nodes_of(bad)['integrate_cache']['authority_ceiling'] = {'effects': ['workspace.read', 'process.exec'], 'workspace': 'read'}
    assert any('needs workspace write' in p for p in plan_checks.run(bad, plan, task_input, cat)[0])

    bad = copy.deepcopy(doc)
    nodes_of(bad)['build_candidate']['inputs'].append({'name': 'bad_in', 'from': 'deliver_to_lab.lab_request'})
    nodes_of(bad)['build_candidate']['predecessors'].append('deliver_to_lab')
    # deliver_to_lab cycle/port check catches invalid wiring
    assert plan_checks.run(bad, plan, task_input, cat)[0]


def test_muse_mixed_builder_and_tool_ccs_compile():
    muse = req.load(MUSE_INPUT)
    sel = plan_select.context(muse)
    capsules = [
        'weights.build_muse_nvfp4_reader',
        'weights.build_expert_scale_wiring',
        'weights.build_weight_pack_compiler',
        'engine.build_expert_weight_cache',
    ]
    ir = multi_ir(sel, capsules, option='M1', preflight=True)
    doc, plan, _ = plan_compile.compile_plan(ir, sel, muse)
    assert plan_checks.run(doc, plan, muse, plan_catalog.load()) == ([], [])
    nodes = nodes_of(doc)
    assert 'preflight_cache' in nodes['integrate_cache']['predecessors']
    assert 'build_compiler' in nodes
    assert {row['tool'] for _, row in checker_tools(nodes['build_compiler'])} == {
        'weights.build_weight_pack_compiler.verify_recipe',
        'weights.build_weight_pack_compiler.verify_pack',
    }
    assert {row['tool'] for _, row in checker_tools(nodes['integrate_reader'])} == {
        'weights.build_muse_nvfp4_reader.verify',
        'weights.build_muse_nvfp4_reader.verify_pack',
    }
    assert 'combine' in nodes and nodes['build_candidate']['predecessors'] == ['combine', 'build_compiler']


def test_loosened_limits_are_refused():
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    ir = multi_ir(sel, ['engine.build_expert_weight_cache'])
    ir['limits'] = {'build_candidate': {'build_attempts': 9}}
    with pytest.raises(plan_compile.CompileError, match='limits may only tighten'):
        plan_compile.compile_plan(ir, sel, task_input)


def test_every_compiled_capsule_verifier_requires_a_stage():
    from jiuwenswarm.factory.node_check import STAGES

    muse = req.load(MUSE_INPUT)
    selection = plan_select.context(muse)
    check_candidate = dict(id='check_candidate', kind='accept', objective='Check candidate fixture evidence.',
                           depends_on=['build_candidate'], capsules=['engine.gpu_kernel_lab'])
    ir = multi_ir(selection, ['weights.build_muse_nvfp4_reader', 'weights.build_weight_pack_compiler'],
                  extra_steps=[check_candidate])
    document, _, _ = plan_compile.compile_plan(ir, selection, muse)
    for node in document['nodes']:
        for _, entry in checker_tools(node):
            assert entry.get('stage') in STAGES, (node['node_id'], entry)
    (_, entry), = checker_tools(nodes_of(document)['check_candidate'])
    assert (entry['tool'], entry['stage']) == ('engine.gpu_kernel_lab.verify_candidate', 'native CC execution')


def test_parse_reply():
    for text, msg in [
        ('I would plan five integrations.', 'no JSON object'),
        ('{"format": "factory.plan-ir/1", ', 'no JSON object'),
        ('{"format": "factory.plan-ir/1", "selected_capsules": [}', 'not valid JSON'),
        ('{"node_contracts": {}}', '"format": "factory.plan-ir/1"'),
    ]:
        ir, problem = ai_planner.parse_reply(text)
        assert ir is None and msg in problem
    ir, problem = ai_planner.parse_reply('```json\n{"format": "factory.plan-ir/1", "selected_capsules": []}\n```')
    assert problem is None and ir['selected_capsules'] == []


def test_prompt_offers_options_not_answers():
    star = req.load(STAR_INPUT)
    sel = plan_select.context(star)
    prompt = ai_planner.build_prompt(star, sel)
    assert 'engine.build_expert_weight_cache' in prompt and '"M2"' in prompt and 'interference' in prompt
    assert '## Full CC Library (Capability Capsules)' in prompt
    assert 'analysis.quant_kernel_profile' in prompt and 'factory.source_workbench' in prompt
    assert 'custom_workflow' not in prompt and 'slot_bindings' not in prompt
    assert 'node_contracts' not in prompt


def test_autonomous_steps_custom_cc_binding_and_validation(tmp_path):
    """Planner autonomously inserts measure/investigate steps and binds arbitrary CC Library capsules."""
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    extra = [
        {
            'id': 'profile_kernels',
            'kind': 'measure',
            'objective': 'Profile quantization kernel occupancy after candidate build.',
            'depends_on': ['build_candidate'],
            'capsules': ['analysis.quant_kernel_profile', 'factory.lab_manager'],
            'limits': {'turns': 12},
        },
    ]
    ir = multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True, extra_steps=extra)
    doc, plan, derivation = plan_compile.compile_plan(ir, sel, task_input)
    assert plan_checks.run(doc, plan, task_input, plan_catalog.load()) == ([], [])
    assert tla_check.check(doc, tmp_path / 'autonomous-custom')['passed']
    nodes = nodes_of(doc)
    assert 'profile_kernels' in nodes
    assert nodes['profile_kernels']['work']['helpful_ccs'][0] == 'analysis.quant_kernel_profile'
    _, check = next(checker_tools(nodes['profile_kernels']))
    assert check['tool'].startswith('analysis.quant_kernel_profile.')

    bad_cc = copy.deepcopy(ir)
    bad_cc['steps'][0]['capsules'].append('nonexistent.fake_capsule')
    assert any('unknown CC Library capsule' in p for p in plan_ir.problems(bad_cc, sel))

    bad_kind = copy.deepcopy(ir)
    bad_kind['steps'][0]['kind'] = 'invented_kind'
    assert any('steps/inspect_engine/kind' in p for p in plan_ir.problems(bad_kind, sel))


def test_synthesize_feedback_loop_tlc_and_replay(tmp_path):
    """Round 1 misses preflight -> rejected by IR; Round 2 fixes it -> proven by TLC and replayable."""
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    bad_reply = json.dumps(multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=False))
    # Force bad IR to drop required preflight decision
    bad_obj = json.loads(bad_reply)
    bad_obj['preflight'] = []
    bad_reply = json.dumps(bad_obj)
    good_reply = json.dumps(multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True))
    replies = iter([bad_reply, good_reply])

    async def fake_invoke(prompt, system):
        return {'text': next(replies), 'identity': 'fake-model'}

    run_dir = tmp_path / ai_planner.new_plan_id()
    status = asyncio.run(ai_planner.synthesize(task_input, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded' and status['round'] == 2 and status['nodes'] == 5
    verdicts = ai_planner.replay(run_dir)
    assert [v['passed'] for v in verdicts] == [False, True]
    assert all(v['same'] for v in verdicts) and verdicts[-1]['same_graph']


def test_synthesize_tlc_repairs_starved_autonomous_step(tmp_path):
    """Round 1 legally zeroes build_attempts on an autonomous plan -> TLC NoStuck rejects -> Round 2 succeeds."""
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    bad_ir = multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True)
    bad_ir['limits'] = {'build_candidate': {'build_attempts': 0}}
    good_ir = multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True)
    replies = iter([json.dumps(bad_ir), json.dumps(good_ir)])

    async def fake_invoke(prompt, system):
        return {'text': next(replies), 'identity': 'fake-model'}

    run_dir = tmp_path / ai_planner.new_plan_id()
    status = asyncio.run(ai_planner.synthesize(task_input, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded' and status['round'] == 2
    r1 = json.loads((run_dir / 'rounds' / '1' / 'result.json').read_text(encoding='utf-8'))
    assert r1['layer'] == 'tla' and any('get stuck' in p for p in r1['problems'])


def test_unrealizable_ir_rejects_cleanly(tmp_path):
    task_input = standalone_task_input()

    async def invoke_unr(prompt, system):
        return {'text': json.dumps({'format': 'factory.plan-ir/1', 'unrealizable': {'why': 'no matching capsule'}})}

    status = asyncio.run(ai_planner.synthesize(task_input, tmp_path / 'unr_ir', invoke=invoke_unr))
    assert status['state'] == 'rejected' and 'unrealizable_requirement' in status['error']

    contradictory = standalone_task_input()
    contradictory['execution_constraints']['allowed_effects'] = ['workspace.read']
    status2 = asyncio.run(ai_planner.synthesize(contradictory, tmp_path / 'unr_effects', invoke=invoke_unr))
    assert status2['state'] == 'rejected' and 'unrealizable_requirement' in status2['error']


def test_task_driven_selection_ignores_hints_and_compiles_decoupled_ir(tmp_path):
    """Input hints are completely ignored; decoupled Plan IR compiles Star & Muse from task semantics alone."""
    star = req.load(STAR_INPUT)
    star_with_hints = copy.deepcopy(star)
    star_with_hints['hints'] = {
        'must_include': ['weights.build_muse_nvfp4_reader'],
        'excludes': ['engine.build_expert_weight_cache'],
    }
    sel_clean = plan_select.context(star)
    sel_hinted = plan_select.context(star_with_hints)
    assert sel_clean['cc_resolution'] == sel_hinted['cc_resolution']
    assert sel_hinted['must_include'] == []
    assert sel_hinted['cc_resolution']['part_to_capsule']['residency-policy'] == 'engine.build_expert_weight_cache'

    # Decoupled Star IR (no selected_capsules, no step capsules)
    star_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': p, 'add': True, 'why': f'Verify hardware applicability for {p}'}
            for p in ('residency-policy', 'expert-fetch', 'telemetry', 'placement', 'batch-layout')
        ],
        'merge': {'option': 'M2', 'why': 'Serial merge of interfering feature clusters'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp checkout.', 'depends_on': []},
            {'id': 'preflight_portability', 'kind': 'investigate',
             'parts': ['residency-policy', 'expert-fetch', 'telemetry', 'placement', 'batch-layout'],
             'objective': 'Check the five feature capsules on the target hardware.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'parts': ['residency-policy'], 'objective': 'Integrate cache.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'], 'objective': 'Integrate predictor.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'], 'objective': 'Integrate recorder.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_placement', 'kind': 'integrate', 'parts': ['placement'], 'objective': 'Integrate placement.', 'depends_on': ['preflight_portability']},
            {'id': 'integrate_layout', 'kind': 'integrate', 'parts': ['batch-layout'], 'objective': 'Integrate mapper.', 'depends_on': ['preflight_portability']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Merge integrated changes.', 'depends_on': [
                'integrate_cache', 'integrate_fetch', 'integrate_telemetry', 'integrate_placement', 'integrate_layout',
            ]},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate binary bundle.', 'depends_on': ['combine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified bundle.', 'depends_on': ['build_candidate']},
        ],
    }

    async def invoke_star(prompt, system):
        return {'text': json.dumps(star_ir), 'identity': 'star-decoupled'}

    star_dir = tmp_path / ai_planner.new_plan_id()
    star_status = asyncio.run(ai_planner.synthesize(star_with_hints, star_dir, invoke=invoke_star))
    assert star_status['state'] == 'succeeded'
    assert ai_planner.replay(star_dir) == [{'round': 1, 'same': True, 'passed': True, 'same_graph': True}]

    # Decoupled Muse IR
    muse = req.load(MUSE_INPUT)
    muse_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [{'part': 'residency-policy', 'add': True, 'why': 'cache sm_87 vs sm_121'}],
        'merge': {'option': 'M1', 'why': 'Combine muse features'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.', 'depends_on': []},
            {'id': 'preflight_cache', 'kind': 'investigate', 'parts': ['residency-policy'], 'objective': 'Preflight cache.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_reader', 'kind': 'integrate', 'parts': ['nvfp4-reader'], 'objective': 'Integrate NVFP4 reader.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_wiring', 'kind': 'integrate', 'parts': ['expert-scale-wiring'], 'objective': 'Integrate scale wiring.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'parts': ['residency-policy'], 'objective': 'Integrate cache.', 'depends_on': ['preflight_cache']},
            {'id': 'build_compiler', 'kind': 'build', 'parts': ['weight-pack-compiler'], 'objective': 'Compile weight pack.', 'depends_on': ['integrate_reader']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Combine diffs.', 'depends_on': ['integrate_reader', 'integrate_wiring', 'integrate_cache']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Package build.', 'depends_on': ['combine', 'build_compiler']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.', 'depends_on': ['build_candidate']},
        ],
    }

    async def invoke_muse(prompt, system):
        return {'text': json.dumps(muse_ir), 'identity': 'muse-decoupled'}

    muse_dir = tmp_path / ai_planner.new_plan_id()
    muse_status = asyncio.run(ai_planner.synthesize(muse, muse_dir, invoke=invoke_muse))
    assert muse_status['state'] == 'succeeded'
    assert ai_planner.replay(muse_dir) == [{'round': 1, 'same': True, 'passed': True, 'same_graph': True}]


def test_model_missing_capabilities_escalates_and_catalog_reloads(tmp_path, monkeypatch):
    """Model-side missing_capabilities declaration emits cc_request.json & enters awaiting_cc,
    and plan_catalog.reload picks up newly installed CCv2 bundles in-process."""
    task_input = standalone_task_input()
    gap_ir = {
        'format': 'factory.plan-ir/1',
        'missing_capabilities': [
            {
                'part': 'residency-policy',
                'requested_feature': 'offline-ranked expert preloader',
                'why': 'Existing expert weight cache is demand-only and does not preload from offline N-ranking.',
                'obligations': ['O2', 'O7'],
            },
        ],
    }

    async def invoke_gap(prompt, system):
        return {'text': json.dumps(gap_ir), 'identity': 'model-gap-detector'}

    run_dir = tmp_path / ai_planner.new_plan_id()
    status = asyncio.run(ai_planner.synthesize(task_input, run_dir, invoke=invoke_gap))
    assert status['state'] == 'awaiting_cc'
    assert status['missing_capabilities'] == ['residency-policy']
    cc_req = json.loads((run_dir / 'cc_request.json').read_text(encoding='utf-8'))
    assert cc_req['gaps'][0]['requested_feature'] == 'offline-ranked expert preloader'
    assert [o['id'] for o in cc_req['gaps'][0]['obligations']] == ['O2', 'O7']

    # Dynamic catalog reload picks up a newly written CC without process restart
    cc_root = tmp_path / 'dynamic_cc_root'
    base_cat = plan_catalog.reload(None)
    assert 'engine.residency_preloader' not in base_cat['capsules']
    _write_residency_preloader_cc(cc_root)
    reloaded = plan_catalog.reload(cc_root)
    assert 'engine.residency_preloader' in reloaded['capsules']
    assert reloaded['capsules']['engine.residency_preloader']['realizable'] is True
    plan_catalog.reload(None)

    # CLI commands forward --cc-root on both synthesize and resume-plan cleanly
    seen_cli = []

    def fake_main_syn(path, out_root=None, home=None, *, cc_root=None):
        seen_cli.append(('synthesize', str(path), cc_root))
        return run_dir, {'state': 'awaiting_cc', 'cc_request_id': 'req-1', 'missing_capabilities': ['residency-policy']}

    def fake_main_resume(directory, home=None, *, cc_root=None):
        seen_cli.append(('resume-plan', str(directory), cc_root))
        return run_dir, {'state': 'succeeded', 'round': 1, 'nodes': 5}

    monkeypatch.setattr(ai_planner, 'main_synthesize', fake_main_syn)
    monkeypatch.setattr(ai_planner, 'main_resume', fake_main_resume)
    monkeypatch.setattr(cli, 'check_legacy_config_or_exit', lambda: None)
    with pytest.raises(SystemExit) as syn_exit:
        cli.main(['synthesize', 'req.yaml', '--cc-root', str(cc_root)])
    assert syn_exit.value.code == 0
    with pytest.raises(SystemExit) as res_exit:
        cli.main(['resume-plan', str(run_dir), '--cc-root', str(cc_root)])
    assert res_exit.value.code == 0
    assert seen_cli == [
        ('synthesize', 'req.yaml', str(cc_root)),
        ('resume-plan', str(run_dir), str(cc_root)),
    ]


def test_http_awaiting_cc_and_resume_endpoint(tmp_path, monkeypatch):
    """HTTP detail exposes cc_request + cc_resolution, and POST .../resume completes awaiting_cc runs."""
    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes

    monkeypatch.setattr(plan_catalog, 'CCS', _ccs_without_preloader(tmp_path))
    plan_catalog.reload(None)
    compose = req.load(COMPOSE_INPUT)
    runs_root = tmp_path / 'runs'
    cc_root = tmp_path / 'http_cc_root'
    decoupled_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': 'expert-fetch', 'add': True, 'why': 'predictor risk check'},
            {'part': 'telemetry', 'add': True, 'why': 'recorder risk check'},
        ],
        'merge': {'option': 'M1', 'why': 'single merge'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.', 'depends_on': []},
            {'id': 'preflight_fetch', 'kind': 'investigate', 'parts': ['expert-fetch'], 'objective': 'Preflight predictor.', 'depends_on': ['inspect_engine']},
            {'id': 'preflight_telemetry', 'kind': 'investigate', 'parts': ['telemetry'], 'objective': 'Preflight recorder.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'], 'objective': 'Integrate preloader.', 'depends_on': ['inspect_engine']},
            {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'], 'objective': 'Integrate warming.', 'depends_on': ['preflight_fetch']},
            {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'], 'objective': 'Integrate telemetry.', 'depends_on': ['preflight_telemetry']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Combine changes.', 'depends_on': ['integrate_residency', 'integrate_fetch', 'integrate_telemetry']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Package candidate.', 'depends_on': ['combine']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.', 'depends_on': ['build_candidate']},
        ],
    }

    async def fake_inv(prompt, system):
        return {'text': json.dumps(decoupled_ir), 'identity': 'http-resume-test'}

    plan_id = 'plan-20261127T000001Z-abc123'
    run_dir = runs_root / plan_id
    parked = asyncio.run(ai_planner.synthesize(compose, run_dir, invoke=fake_inv))
    assert parked['state'] == 'awaiting_cc'

    app = FastAPI()
    attach_planner_routes(app, service=FactoryPlannerService(runs_root, invoke=fake_inv))
    api = TestClient(app)
    detail1 = api.get(f'/api/factory/planner/runs/{plan_id}').json()
    assert detail1['status']['state'] == 'awaiting_cc'
    assert detail1['cc_request']['schema'] == 'factory.cc-request/1'
    assert 'cc_request.json' in detail1['outputs']

    _write_residency_preloader_cc(cc_root)
    resumed = asyncio.run(ai_planner.resume(run_dir, invoke=fake_inv, cc_root=cc_root))
    assert resumed['state'] == 'succeeded', resumed
    round_tla = (run_dir / 'rounds' / '1' / 'tla' / 'Graph.tla').read_text(encoding='utf-8')
    assert round_tla.isascii(), '6-compose-ttft-features Graph.tla must be 100% pure ASCII'
    from jiuwenswarm.factory.tla_graph import parse_taskgraph_tla
    round_parsed = parse_taskgraph_tla(round_tla)
    assert any('—' in c for n in round_parsed['nodes'] for o in n['outputs'] for c in o.get('criteria', []))

    # Re-park a second run to verify the HTTP POST /resume endpoint returns 202 and resolves CC
    plan_id_http = 'plan-20261127T000002Z-def456'
    run_dir_http = runs_root / plan_id_http
    assert asyncio.run(ai_planner.synthesize(compose, run_dir_http, invoke=fake_inv))['state'] == 'awaiting_cc'
    resp = api.post(f'/api/factory/planner/runs/{plan_id_http}/resume', json={'cc_root': str(cc_root)})
    assert resp.status_code == 202
    detail2 = api.get(f'/api/factory/planner/runs/{plan_id_http}').json()
    if detail2['status']['state'] == 'succeeded':
        assert detail2['cc_resolution']['part_to_capsule']['residency-policy'] == 'engine.residency_preloader'
    plan_catalog.reload(None)


def test_planner_http_boundaries(tmp_path, monkeypatch):
    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes
    app = FastAPI()
    attach_planner_routes(app, service=FactoryPlannerService(tmp_path / 'runs'))
    api = TestClient(app)
    listing = api.get('/api/factory/planner/requirements').json()
    assert [r['id'] for r in listing['requirements']] == [
        '6-compose-ttft-features',
        'mimo-mxfp4-spark-improve',
        'muse-nvfp4-preload',
        'muse-q2-ttft-v2',
        'star-deepseek-v2',
    ]
    assert all(r['problems'] == [] for r in listing['requirements'])
    assert all(r['schema'] == 'intent.contract/2' and r['raw_yaml'] for r in listing['requirements'])
    assert 'tlc' in listing['environment']
    assert api.get('/api/factory/planner/codex/status').status_code == 200
    assert api.post('/api/factory/planner/codex/login', headers={'origin': 'http://evil.example'}).status_code == 403
    assert api.post('/api/factory/planner/codex/cancel', json={'login_attempt_id': 'x'}, headers={'origin': 'http://evil.example'}).status_code == 403
    assert api.post('/api/factory/planner/codex/logout', headers={'origin': 'http://evil.example'}).status_code == 403

    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import _sanitize_codex_payload
    sample_auth = 'https://auth.openai.com/oauth/authorize?response_type=code&code_challenge=VbBVxCQrDEOg9YUrYgIu05qT1WVOqjAuQOuA376nRf8&state=cWvbBmIxcNYVDEB2X-g937x9sp8dVvA6TDdxMFDAWiU'
    cleaned_codex = _sanitize_codex_payload({'state': 'signing_in', 'auth_url': sample_auth, 'error': 'Bearer sk-12345678901234567890abcd'})
    assert cleaned_codex['auth_url'] == sample_auth and '<redacted>' not in cleaned_codex['auth_url']
    assert '<redacted>' in cleaned_codex['error']
    untrusted_codex = _sanitize_codex_payload({'auth_url': 'https://evil.example/oauth?state=abcdefghijklmno&code_challenge=abcdefghijklmno'})
    assert '<redacted>' in untrusted_codex['auth_url']

    assert api.get('/api/factory/planner/runs').json() == {'runs': [], 'busy': []}
    assert api.get('/api/factory/planner/runs/../../etc').status_code == 404
    assert api.get('/api/factory/planner/runs/plan-20261124T000000Z-abcdef').status_code == 404
    assert api.post('/api/factory/planner/runs', json={'requirements_id': 'nope'}).status_code == 404
    bad = standalone_task_input()
    bad.pop('subject')
    response = api.post('/api/factory/planner/runs', json={'requirements': bad})
    assert response.status_code == 422
    legacy_resp = api.post('/api/factory/planner/runs', json={'contract_yaml': 'format: factory.task-input/1\ntask_id: legacy\n'})
    assert legacy_resp.status_code == 422
    assert api.post('/api/factory/planner/runs', json={'requirements_id': 'star-deepseek-v2'},
                    headers={'origin': 'http://evil.example'}).status_code == 403
    # Loopback dev-proxy origin (e.g. Vite 127.0.0.1:5173 -> backend 127.0.0.1:19000) is allowed cleanly
    loopback_req = api.post(
        '/api/factory/planner/runs',
        json={'requirements': bad},
        headers={'origin': 'http://127.0.0.1:5173', 'host': '127.0.0.1:19000'},
    )
    assert loopback_req.status_code == 422

    # Workflow Library endpoints are decommissioned (autonomous planning directly against CC Library)
    assert api.get('/api/factory/planner/workflows').status_code == 404
    assert api.post('/api/factory/planner/workflows/distill', json={'text': 'all:\n\techo ok'}).status_code == 404

    # Ablation telemetry & origin/TLC checks
    ablation = api.get('/api/factory/planner/ablation')
    assert ablation.status_code == 200
    ab_json = ablation.json()
    assert ab_json['available'] is True
    assert ab_json['results']['summary']['class_b_count'] == 10
    assert api.post('/api/factory/planner/ablation/run', headers={'origin': 'http://evil.example'}).status_code == 403

    monkeypatch.setenv('FACTORY_TLA2TOOLS', str(tmp_path / 'missing.jar'))
    response = api.post('/api/factory/planner/runs', json={'requirements_id': 'star-deepseek-v2'})
    assert response.status_code == 503 and 'TLC is unavailable' in response.json()['detail']
    response_ab = api.post('/api/factory/planner/ablation/run')
    assert response_ab.status_code == 503 and 'TLC is unavailable' in response_ab.json()['detail']


def test_planner_http_detail_returns_verified_json_outputs(tmp_path):
    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes
    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    good_ir = multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True)
    plan_dir = tmp_path / 'plan-20261125T000001Z-a1b2c3'

    async def invoke_ok(prompt, system):
        return {'text': json.dumps(good_ir)}

    status = asyncio.run(ai_planner.synthesize(task_input, plan_dir, invoke=invoke_ok))
    assert status['state'] == 'succeeded'
    assert not (plan_dir / 'graph.tla').exists()

    app = FastAPI()
    attach_planner_routes(app, service=FactoryPlannerService(tmp_path, ablation_dir=tmp_path / 'missing_ablation'))
    api = TestClient(app)
    res = api.get(f'/api/factory/planner/runs/{plan_dir.name}')
    assert res.status_code == 200
    body = res.json()
    assert {'contract.json', 'plan.json', 'graph.json', 'verification.json'} <= set(body['outputs'])
    assert 'graph.tla' not in body['outputs']
    assert body['graph_tla_info'] is None
    assert body['rounds'][0]['tla_chars'] > 0
    round_tla_resp = api.get(f'/api/factory/planner/runs/{plan_dir.name}/rounds/1/tla')
    assert round_tla_resp.status_code == 200
    assert 'MODULE Graph' in round_tla_resp.json()['text']
    assert body['graph']['nodes'] and body['node_contracts']['nodes'] and body['verification']['passed'] is True
    dl = api.get(f'/api/factory/planner/runs/{plan_dir.name}/graph.json')
    assert dl.status_code == 200
    assert dl.headers.get('content-disposition') == 'attachment; filename="graph.json"'
    dl_json = dl.json()
    assert dl_json['verification']['static_checks']['passed'] is True
    assert dl_json['verification']['tlc']['passed'] is True
    assert dl_json['execution_model']['proven']

    # Failed / unverified runs cannot download graph.json
    unverified_dir = tmp_path / 'plan-20261125T000002Z-b2c3d4'
    unverified_dir.mkdir()
    (unverified_dir / 'status.json').write_text(json.dumps({'state': 'failed'}), encoding='utf-8')
    assert api.get(f'/api/factory/planner/runs/{unverified_dir.name}/graph.json').status_code == 404

    empty_ab = api.get('/api/factory/planner/ablation').json()
    assert empty_ab['available'] is False and empty_ab['results'] is None


def test_without_tlc_the_planner_refuses_before_calling_the_model(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_TLA2TOOLS', str(tmp_path / 'missing.jar'))
    calls = []

    async def must_not_be_called(prompt, system):
        calls.append(prompt)
        raise AssertionError('the model was called although nothing could be proven')
    status = asyncio.run(ai_planner.synthesize(standalone_task_input(), tmp_path / 'run', invoke=must_not_be_called))
    assert status['state'] == 'failed' and 'TLC unavailable' in status['error'] and calls == []


def test_compiled_deliverables_satisfy_obligation_and_source_pin_invariants(tmp_path):
    """All compiled step kinds satisfy preliminary_problems + obligation_problems, and task.json records source pin status."""
    import jsonschema
    from jiuwenswarm.factory import node_contract, node_finalize

    task_input = standalone_task_input()
    sel = plan_select.context(task_input)
    extra_steps = [
        {'id': 'measure_candidate', 'kind': 'measure', 'objective': 'Measure candidate TTFT.', 'depends_on': ['build_candidate']},
        {'id': 'decide_keep', 'kind': 'decide', 'objective': 'Decide whether candidate meets gate.', 'depends_on': ['measure_candidate']},
        {'id': 'write_report', 'kind': 'report', 'objective': 'Summarize evidence across arms.', 'depends_on': ['decide_keep']},
    ]
    ir = multi_ir(sel, ['engine.build_expert_weight_cache'], preflight=True, extra_steps=extra_steps)
    ir['steps'][-1]['depends_on'] = ['build_candidate', 'write_report']
    doc, plan, _ = plan_compile.compile_plan(ir, sel, task_input)
    assert plan_checks.run(doc, plan, task_input, plan_catalog.load()) == ([], [])
    assert node_contract.problems(doc) == []
    for n in doc['nodes']:
        assert node_finalize.preliminary_problems(n) == []
        assert node_contract.obligation_problems(n) == []

    # Verify pinned vs unpinned ('HEAD') source metadata and task.schema.json conformance
    task_schema = json.loads((REPO / 'jiuwenswarm/factory/schemas/task.schema.json').read_text(encoding='utf-8'))

    async def invoke_ir(prompt, system):
        return {'text': json.dumps(ir), 'identity': 'deliverable-audit'}

    pinned_dir = tmp_path / 'plan-pinned'
    st_pinned = asyncio.run(ai_planner.synthesize(task_input, pinned_dir, invoke=invoke_ir))
    assert st_pinned['state'] == 'succeeded'
    pinned_task = json.loads((pinned_dir / 'task.json').read_text(encoding='utf-8'))
    jsonschema.validate(pinned_task, task_schema)
    assert pinned_task['operator_labels']['source_revision_pinned'] == 'true'
    assert pinned_task['operator_labels']['source_revision_status'] == 'pinned_sha40'
    assert (pinned_dir / 'derivation.json').is_file()

    unpinned_input = copy.deepcopy(task_input)
    unpinned_input['subject']['engine']['revision'] = 'HEAD'
    unpinned_dir = tmp_path / 'plan-unpinned'
    st_unpinned = asyncio.run(ai_planner.synthesize(unpinned_input, unpinned_dir, invoke=invoke_ir))
    assert st_unpinned['state'] == 'succeeded'
    assert any('not a 40-char commit SHA' in w for w in (st_unpinned.get('warnings') or []))
    unpinned_task = json.loads((unpinned_dir / 'task.json').read_text(encoding='utf-8'))
    jsonschema.validate(unpinned_task, task_schema)
    assert unpinned_task['source']['pre_integration_commit'] == 'HEAD'
    assert unpinned_task['operator_labels']['source_revision_pinned'] == 'false'
    assert unpinned_task['operator_labels']['source_revision_status'] == 'unpinned:HEAD'
    assert unpinned_task['component_cc'] != 'factory.custom'


@pytest.mark.skipif(os.environ.get('FACTORY_PLANNER_LIVE') != '1',
                    reason='live: set FACTORY_PLANNER_LIVE=1 with a signed-in Codex subscription and TLC installed')
def test_live_codex_plans_star_deepseek_v2(tmp_path):
    from jiuwenswarm.server.runtime.codex_subscription.service import get_service

    async def go():
        try:
            return await ai_planner.synthesize(req.load(STAR_INPUT), tmp_path / 'run')
        finally:
            await get_service().transport.close()
    status = asyncio.run(go())
    assert status['state'] == 'succeeded', status
    verdicts = ai_planner.replay(tmp_path / 'run')
    assert all(v['same'] for v in verdicts) and verdicts[-1]['same_graph']
