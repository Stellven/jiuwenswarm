"""End-to-end integration tests for the Unified Software Factory pipeline:
``Intent Compiler (system-ontology) -> Formal TaskGraph Planner (TLC) -> m2-muk-2 Scheduler``.

Covers:
1. Seam 1 (`Intent Compiler -> Planner`):
   - `intent_compile.py doctor` readiness & `muse-nvfp4-preload` ontology contract intake (`requirements.problems == []`).
   - Optional `execution_constraints` fallback when `compile_intent` runs on plain natural-language text.
   - Real `compile_intent(...)` (`ground -> type -> verify` running `assemble_core.py` + 16-check `check_core.py` + `sheet_core.py`)
     feeding directly into `ai_planner.synthesize(...)` (`awaiting_cc` gap detection + CCv2 preloader reload + real 2-pass TLC).
2. Seam 2 (`Planner graph.json -> m2-muk-2 Scheduler`):
   - Fail-closed rejection when `graph.json` lacks static or TLC proof.
   - Shipped contracts (`star-deepseek-v2.contract.yaml`, `muse-q2-ttft-v2.contract.yaml`) and standalone `graph.json`
     ingestion into `Controller` + SQLite `Store`, passing `node_contract.problems` and `node_finalize.preliminary_problems`.
   - Real `scheduler.next_work`, `scheduler.finalize_brief`, and `scheduler.finalize` (`node_contract_final` with `diff`,
     lossless `edits`, `bound_ccs`, `cc_versions`), plus `node_contract_refusal` when a proposal weakens an immutable obligation.
3. Full FastAPI HTTP E2E (`TestClient` with `attach_factory_routes`, `attach_intent_routes`, `attach_planner_routes`, `attach_scheduler_routes`):
   - Stage 1 `POST /api/factory/intent/runs` (`muse-nvfp4-preload` 16-check + `muse-q2-ttft-v2`) ->
     Stage 2 `POST /api/factory/planner/runs` (`{intent_run_id}`) ->
     Stage 3 `POST /api/factory/scheduler/init` (`{plan_id}`) -> `/api/factory/runs/{run_id}` cross-visibility ->
     node `finalize` + operator `hold`/`release` & `pause`/`resume`.
"""
from __future__ import annotations

import asyncio
import copy
from functools import partial
import json
from pathlib import Path
import shutil
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.factory import (
    ai_planner,
    intent_compiler,
    node_contract,
    node_finalize,
    plan_catalog,
    requirements as req,
    scheduler,
    scheduler_handoff,
    tla_check,
)
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService, attach_factory_routes
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes
from jiuwenswarm.gateway.channel_manager.web.factory_scheduler_http import (
    FactorySchedulerService,
    attach_scheduler_routes,
)

REPO = Path(__file__).resolve().parents[2]
ONTOLOGY_EXAMPLE_DIR = REPO / 'system-ontology/compiler/examples/muse-nvfp4-preload'
STAR_CONTRACT = REPO / 'jiuwenswarm/factory/requirements/star-deepseek-v2.contract.yaml'
MUSE_CONTRACT = REPO / 'jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml'

STAR_DECOUPLED_IR = {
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

MUSE_DECOUPLED_IR = {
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
        {'id': 'measure_candidate', 'kind': 'measure', 'capsules': ['analysis.cache_size_pareto'],
         'objective': 'Collect checked per-arm memory and client TTFT evidence.', 'depends_on': ['build_candidate']},
        {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.',
         'depends_on': ['build_candidate', 'measure_candidate']},
    ],
}


def test_seam1_ontology_example_and_preset_pass_planner_intake(tmp_path: Path):
    doc_check = intent_compiler.doctor()
    assert doc_check['ready'] is True, doc_check

    example_contract = yaml.safe_load((ONTOLOGY_EXAMPLE_DIR / 'contract.yaml').read_text(encoding='utf-8'))
    assert example_contract['schema'] == 'intent.contract/2'
    assert 'execution_constraints' not in example_contract
    assert req.problems(example_contract) == []

    # Verify default constraints fallback when execution_constraints is omitted
    cinfo = req.constraints_info(example_contract)
    assert list(cinfo['allowed_effects']) == ['workspace.read', 'workspace.write', 'process.exec']
    assert cinfo['budget']['max_turns'] == 300

    # Materialize preset through Stage 1 (runs real check_core.py + sheet_core.py)
    preset_dir = tmp_path / 'preset-run'
    status = intent_compiler.materialize_preset('muse-nvfp4-preload', preset_dir)
    assert status['state'] == 'succeeded', status
    assert status['planner_compatible'] is True
    assert status['findings'] == 0
    assert (preset_dir / 'contract.yaml').is_file()
    assert (preset_dir / 'sheet.txt').is_file()
    assert '0 findings' in (preset_dir / 'check.txt').read_text(encoding='utf-8')



def stand_in_scheduler(home, task_id, node_id, attempt=1, *, turn=None, q2_pack_inputs=None, **_):
    """Test stand-in for one scheduler agent turn (no model): bind the eligible capsules the catalog holds, keep
    every criterion, verifier and ceiling, and propose the final under the host-issued turn token, as
    scheduler_agent.py does."""
    from jiuwenswarm.factory.store import Store
    with Store(home) as store:
        brief = scheduler.finalize_brief(store, task_id, node_id)
        final = scheduler_handoff.preview_draft(brief)
        if q2_pack_inputs is not None:
            for entry in final['ccs']:
                for tool in entry['checker']['tools']:
                    if tool.get('seal') == 'manifest' and tool['tool'] == 'weights.build_weight_pack_compiler.verify_pack':
                        tool['inputs'].update(q2_pack_inputs)
        result = scheduler.finalize(store, task_id, node_id, final, 'test stand-in: bind the previewed eligible capsules',
                                    turn=turn)
    return 0 if result['admitted'] else 1

def _ids(items: list) -> list[str]:
    return [x['node_id'] if isinstance(x, dict) else str(x) for x in items]


def test_seam1_compile_intent_natural_language_to_tlc_verified_graph(tmp_path: Path, monkeypatch):
    java_bin, jar_path = tla_check.tools()
    assert java_bin and Path(jar_path).is_file()
    assert 'engine.build_expert_residency_preloader' in plan_catalog.load()['capsules']

    # Simulate pre-preloader catalog so request_cc overlay creation is exercised end-to-end
    base_ccs = tmp_path / 'ccs_without_preloader'
    base_ccs.mkdir()
    shipped_preloader = plan_catalog.CCS / 'expert_residency_preloader'
    for item in plan_catalog.CCS.iterdir():
        if item.name == 'expert_residency_preloader':
            continue
        if item.is_dir() and (item / 'cc.yaml').is_file():
            shutil.copytree(item, base_ccs / item.name)
        elif item.name == 'atlas-names.json':
            shutil.copyfile(item, base_ccs / item.name)
    monkeypatch.setattr(plan_catalog, 'CCS', base_ccs)
    plan_catalog.reload(None)

    example_decision = (ONTOLOGY_EXAMPLE_DIR / 'decision.yaml').read_text(encoding='utf-8')
    example_request = json.loads((ONTOLOGY_EXAMPLE_DIR / 'request.json').read_text(encoding='utf-8'))

    async def mock_intent_invoke(_prompt: str, _system: str) -> dict:
        return {'text': f'```yaml\n{example_decision}\n```'}

    intent_dir = tmp_path / 'intent-nl'
    intent_status = asyncio.run(
        intent_compiler.compile_intent(
            example_request['description'],
            intent_dir,
            slug='muse-nvfp4-preload-nl',
            repo=example_request['source']['repository'],
            revision=example_request['source']['revision'],
            invoke=mock_intent_invoke,
        )
    )
    assert intent_status['state'] == 'succeeded', intent_status
    assert intent_status['findings'] == 0
    assert intent_status['planner_compatible'] is True

    compiled_doc = req.load(intent_dir / 'contract.yaml')
    assert req.problems(compiled_doc) == []

    # The builder publishes the missing capsule to an isolated overlay.
    cc_root = tmp_path / 'cc_overlay'
    cc_root.mkdir()

    preload_ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
            {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
             'objective': 'Implement startup offline-ranking preloading list.', 'depends_on': ['inspect_engine']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Compile DGX Spark candidate binary.', 'depends_on': ['integrate_residency']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified bundle to lab.', 'depends_on': ['build_candidate']},
        ],
    }

    def build_missing_cc(cc_req_doc: dict, _target_root) -> dict:
        assert cc_req_doc['gaps'][0]['part'] == 'residency-policy'
        out_bundle = cc_root / shipped_preloader.name
        shutil.copytree(shipped_preloader, out_bundle)
        return {'status': 'created', 'cc_root': str(cc_root), 'manifests': [str(out_bundle / 'cc.yaml')]}

    async def mock_planner_invoke(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(preload_ir)}

    plan_dir = tmp_path / 'plan-from-intent'
    try:
        plan_status = asyncio.run(
            ai_planner.synthesize(
                compiled_doc,
                plan_dir,
                invoke=mock_planner_invoke,
                cc_root=cc_root,
                request_cc=build_missing_cc,
                intent_run_id='intent-20261130T120000Z-a1b2c3',
            )
        )
    finally:
        plan_catalog.reload(None)
    assert plan_status['state'] == 'succeeded', plan_status
    graph = json.loads((plan_dir / 'graph.json').read_text(encoding='utf-8'))
    assert len(graph['nodes']) == 4
    assert graph['intent_run_id'] == 'intent-20261130T120000Z-a1b2c3'
    assert graph['verification']['static_checks']['passed'] is True
    assert graph['verification']['tlc']['passed'] is True
    assert {r['run'] for r in graph['verification']['tlc']['runs']} == {'safety', 'delivery'}

    # Stage 3 Scheduler handoff on the freshly compiled & TLC-proven graph
    sched_home = tmp_path / 'sched-from-nl-intent'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', sched_home)
    fin = scheduler_handoff.finalize_node(sched_home, ingested['task_id'], node_id='inspect_engine',
                                         runner=stand_in_scheduler)
    assert fin['admitted'] is True
    assert 'inspect_engine' in _ids(fin['next_work']['runnable'])

    # Verify causal Stage 1 + Stage 2 Decision Footage was recorded for RSI & Lab
    from jiuwenswarm.factory import footage
    assert (intent_dir / 'footage.jsonl').is_file()
    assert (plan_dir / 'footage.jsonl').is_file()
    intent_evs = [e['event'] for e in footage.read_footage(intent_dir)]
    plan_evs = [e['event'] for e in footage.read_footage(plan_dir)]
    assert {'intent.request', 'intent.grounded', 'intent.round_evaluated', 'intent.completed'} <= set(intent_evs)
    assert {'planner.started', 'planner.selection', 'planner.capability_gap', 'planner.capability_resolved', 'planner.round_evaluated', 'planner.completed'} <= set(plan_evs)


def test_seam2_scheduler_handoff_fails_closed_on_unverified_graph(tmp_path: Path):
    base_graph = {
        'format': 'factory.taskgraph/1',
        'task_id': 'unverified-demo',
        'nodes': [{'node_id': 'inspect_engine', 'kind': 'inspect', 'depends_on': []}],
        'execution_model': {'proven': {'max_parallel': 2, 'default_attempts': 2, 'limits': {}, 'exclusive': {}}},
        'verification': {
            'static_checks': {'passed': True, 'warnings': []},
            'tlc': {'passed': True, 'runs': [{'run': 'safety', 'passed': True}, {'run': 'delivery', 'passed': True}]},
        },
    }

    missing_ver = copy.deepcopy(base_graph)
    del missing_ver['verification']
    with pytest.raises(ValueError, match='verification'):
        scheduler_handoff.ingest_graph_for_scheduler(missing_ver, tmp_path / 'h1')

    failed_tlc = copy.deepcopy(base_graph)
    failed_tlc['verification']['tlc']['passed'] = False
    with pytest.raises(ValueError, match='tlc'):
        scheduler_handoff.ingest_graph_for_scheduler(failed_tlc, tmp_path / 'h2')

    missing_proven = copy.deepcopy(base_graph)
    del missing_proven['execution_model']['proven']
    with pytest.raises(ValueError, match='proven TLC'):
        scheduler_handoff.ingest_graph_for_scheduler(missing_proven, tmp_path / 'h3')


def test_seam2_shipped_and_standalone_graphs_ingest_and_finalize_cleanly(tmp_path: Path):
    tla_check.tools()

    cases = [
        ('star', STAR_CONTRACT, STAR_DECOUPLED_IR),
        ('muse', MUSE_CONTRACT, MUSE_DECOUPLED_IR),
    ]

    for label, contract_path, ir_doc in cases:
        async def invoke_plan(_prompt: str, _system: str, ir=ir_doc) -> dict:
            return {'text': json.dumps(ir)}

        plan_dir = tmp_path / f'plan-{label}'
        pstat = asyncio.run(ai_planner.synthesize(req.load(contract_path), plan_dir, invoke=invoke_plan))
        assert pstat['state'] == 'succeeded', pstat

        home = tmp_path / f'sched-{label}'
        ingested = scheduler_handoff.ingest_graph_for_scheduler(
            plan_dir / 'graph.json',
            home,
            source_plan_id=plan_dir.name,
        )
        assert ingested['task_id']
        assert 'inspect_engine' in _ids(ingested['next_work']['to_finalize'])

        handoff_contract = json.loads((home / 'planner_handoff' / 'contract.json').read_text(encoding='utf-8'))
        nc_doc = node_contract.from_contract(handoff_contract)
        assert node_contract.problems(nc_doc) == []
        for n in nc_doc['nodes']:
            assert node_finalize.preliminary_problems(n) == []

        # Finalize root node through real scheduler.finalize_brief -> issue_turn -> finalize
        fin = scheduler_handoff.finalize_node(home, ingested['task_id'], node_id='inspect_engine',
                                             runner=stand_in_scheduler)
        assert fin['admitted'] is True, fin
        assert len(fin['bound_ccs']) >= 1
        assert len(fin['diff']) >= 1
        assert 'inspect_engine' in _ids(fin['next_work']['runnable'])

    # A bare graph.json without the planner's contract, plan and task cannot start a task: nothing is invented.
    standalone_dir = tmp_path / 'standalone-only'
    standalone_dir.mkdir()
    standalone_graph_path = standalone_dir / 'graph.json'
    standalone_graph_path.write_text(
        (tmp_path / 'plan-muse' / 'graph.json').read_text(encoding='utf-8'),
        encoding='utf-8',
    )
    with pytest.raises(ValueError, match='Incomplete planner deliverable'):
        scheduler_handoff.ingest_graph_for_scheduler(standalone_graph_path, tmp_path / 'sched-standalone')


def test_seam2_scheduler_finalize_refuses_weakened_proposal(tmp_path: Path):
    async def invoke_plan(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(MUSE_DECOUPLED_IR)}

    plan_dir = tmp_path / 'plan-refusal'
    pstat = asyncio.run(ai_planner.synthesize(req.load(MUSE_CONTRACT), plan_dir, invoke=invoke_plan))
    assert pstat['state'] == 'succeeded'

    home = tmp_path / 'sched-refusal'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', home)
    task_id = ingested['task_id']

    brief = scheduler_handoff.finalize_node(home, task_id, node_id='inspect_engine', preview_only=True)['brief']
    bad_final = node_finalize.draft_final(brief['preliminary'])
    # Tamper with immutable node kind AND bind a capsule outside eligible_ccs
    bad_final['kind'] = 'deliver'
    bad_final['ccs'] = [dict(cc='nonexistent.rogue_capsule',
                             outputs=[output['name'] for output in bad_final['outputs']], checker=dict(tools=[]))]

    res = scheduler_handoff.finalize_node(home, task_id, node_id='inspect_engine', final=bad_final)
    assert res['admitted'] is False
    assert len(res['problems']) >= 1

    ctrl = Controller(home)
    try:
        rows = ctrl.store._db.execute(
            'SELECT COUNT(*) FROM observations WHERE task_id=? AND kind=?',
            (task_id, scheduler.REFUSAL_KIND),
        ).fetchone()
        assert rows[0] == 1
    finally:
        ctrl.store.close()


def test_http_e2e_unified_software_factory_pipeline(tmp_path: Path):
    intent_root = tmp_path / 'http-intent'
    planner_root = tmp_path / 'http-planner'
    scheduler_root = tmp_path / 'http-scheduler'
    intent_root.mkdir()
    planner_root.mkdir()
    scheduler_root.mkdir()

    async def mock_planner_invoke(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(NVFP4_PRELOAD_IR)}

    app = FastAPI()
    factory_svc = attach_factory_routes(app, service=FactoryHttpService(roots=[scheduler_root]))
    attach_intent_routes(app, FactoryIntentService(root=intent_root))
    attach_planner_routes(
        app,
        service=FactoryPlannerService(root=planner_root, intent_root=intent_root, invoke=mock_planner_invoke),
    )
    scheduler_svc = FactorySchedulerService(root=scheduler_root, planner_root=planner_root, factory_service=factory_svc)
    scheduler_svc.scheduler_runner = stand_in_scheduler  # one scheduler agent turn without a model
    attach_scheduler_routes(app, scheduler_svc)

    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        # 1A. Stage 1 — Ontology example (`muse-nvfp4-preload`: 16-check check_core.py + sheet_core.py)
        env_r = client.get('/api/factory/intent/environment')
        assert env_r.status_code == 200
        assert env_r.json()['ready'] is True

        presets_r = client.get('/api/factory/intent/presets')
        assert presets_r.status_code == 200
        preset_ids = {p['id'] for p in presets_r.json()['presets']}
        assert {'muse-nvfp4-preload', 'muse-q2-ttft-v2', 'star-deepseek-v2'} <= preset_ids

        onto_intent = client.post(
            '/api/factory/intent/runs',
            json={'preset_id': 'muse-nvfp4-preload'},
            headers=origin,
        )
        assert onto_intent.status_code in (200, 201, 202)
        onto_intent_id = onto_intent.json()['id']
        for _ in range(300):
            d = client.get(f'/api/factory/intent/runs/{onto_intent_id}').json()
            if d['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(0.1)
        assert d['status']['state'] == 'succeeded'
        assert d['planner_compatible'] is True
        assert d['sheet_txt']

        # 1B. Run Stage 1 -> Stage 2 -> Stage 3 on a preset the compiler fully verifies (`muse-nvfp4-preload`).
        # Shipped presets that are not compiler output now fail Stage 1 against contract.schema.json (#53).
        start_intent = client.post(
            '/api/factory/intent/runs',
            json={'preset_id': 'muse-nvfp4-preload'},
            headers=origin,
        )
        assert start_intent.status_code in (200, 201, 202), start_intent.text
        intent_id = start_intent.json()['id']

        intent_detail = None
        for _ in range(300):
            r = client.get(f'/api/factory/intent/runs/{intent_id}')
            assert r.status_code == 200
            intent_detail = r.json()
            if intent_detail['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(0.1)
        assert intent_detail is not None
        assert intent_detail['status']['state'] == 'succeeded', intent_detail
        assert intent_detail['planner_compatible'] is True
        assert intent_detail['sheet_txt']

        yaml_r = client.get(f'/api/factory/intent/runs/{intent_id}/contract.yaml')
        assert yaml_r.status_code == 200
        assert 'intent.contract/2' in yaml_r.text

        # 2. Stage 2 — Formal TaskGraph Planner (direct handoff via intent_run_id)
        start_plan = client.post(
            '/api/factory/planner/runs',
            json={'intent_run_id': intent_id},
            headers=origin,
        )
        assert start_plan.status_code in (200, 201, 202), start_plan.text
        plan_id = start_plan.json()['id']

        plan_detail = None
        for _ in range(300):
            r = client.get(f'/api/factory/planner/runs/{plan_id}')
            assert r.status_code == 200
            plan_detail = r.json()
            if plan_detail['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(0.2)
        assert plan_detail is not None
        assert plan_detail['status']['state'] == 'succeeded', plan_detail
        assert plan_detail['status']['intent_run_id'] == intent_id
        assert plan_detail['verification']['passed'] is True

        graph_r = client.get(f'/api/factory/planner/runs/{plan_id}/graph.json')
        assert graph_r.status_code == 200
        assert graph_r.json()['verification']['tlc']['passed'] is True

        # 3. Stage 3 — m2-muk-2 Scheduler (direct handoff via plan_id)
        init_sched = client.post(
            '/api/factory/scheduler/init',
            json={'plan_id': plan_id, 'intent_run_id': intent_id},
            headers=origin,
        )
        assert init_sched.status_code == 201, init_sched.text
        run_id = init_sched.json()['run_id']

        sched_r = client.get(f'/api/factory/scheduler/runs/{run_id}')
        assert sched_r.status_code == 200
        sched_detail = sched_r.json()
        assert sched_detail['source_plan_id'] == plan_id
        assert sched_detail['source_intent_id'] == intent_id
        assert 'inspect_engine' in _ids(sched_detail['next_work']['to_finalize'])

        # Verify unified FactoryHttpService inspector sees the exact same run_id
        inspector_r = client.get(f'/api/factory/runs/{run_id}')
        assert inspector_r.status_code == 200

        # Live brief + Preliminary -> Final contract admission
        brief_r = client.get(f'/api/factory/scheduler/runs/{run_id}/nodes/inspect_engine/brief')
        assert brief_r.status_code == 200
        assert brief_r.json()['node_id'] == 'inspect_engine'

        fin_r = client.post(
            f'/api/factory/scheduler/runs/{run_id}/finalize',
            json={'node_id': 'inspect_engine'},
            headers=origin,
        )
        assert fin_r.status_code == 200, fin_r.text
        fin_body = fin_r.json()
        assert fin_body['admitted'] is True
        assert 'inspect_engine' in _ids(fin_body['next_work']['runnable'])

        # Operator controls: hold -> release & pause -> resume
        hold_r = client.post(
            f'/api/factory/scheduler/runs/{run_id}/operator',
            json={'action': 'hold', 'node_id': 'inspect_engine', 'reason': 'E2E hold check'},
            headers=origin,
        )
        assert hold_r.status_code == 200
        assert 'inspect_engine' in str(hold_r.json()['next_work']['waiting'].get('inspect_engine', '')) or 'inspect_engine' in _ids(hold_r.json()['next_work'].get('held', []))

        rel_r = client.post(
            f'/api/factory/scheduler/runs/{run_id}/operator',
            json={'action': 'release', 'node_id': 'inspect_engine', 'reason': 'E2E release check'},
            headers=origin,
        )
        assert rel_r.status_code == 200
        assert 'inspect_engine' in _ids(rel_r.json()['next_work']['runnable'])

        pause_r = client.post(
            f'/api/factory/scheduler/runs/{run_id}/operator',
            json={'action': 'pause', 'reason': 'E2E pause'},
            headers=origin,
        )
        assert pause_r.status_code == 200
        resume_r = client.post(
            f'/api/factory/scheduler/runs/{run_id}/operator',
            json={'action': 'resume', 'reason': 'E2E resume'},
            headers=origin,
        )
        assert resume_r.status_code == 200


COMPOSE_6_DECOUPLED_IR = {
    'format': 'factory.plan-ir/1',
    'preflight': [
        {'part': 'residency-policy', 'add': True, 'why': 'Verify residency cache preload bounds on GB10'},
        {'part': 'expert-fetch', 'add': True, 'why': 'Verify prefetch predictor compatibility on GB10'},
        {'part': 'telemetry', 'add': True, 'why': 'Verify event recorder overhead on GB10'},
    ],
    'merge': {'option': 'M1', 'why': 'Merge three independent feature-gated changes cleanly'},
    'steps': [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
        {'id': 'preflight_features', 'kind': 'investigate',
         'parts': ['residency-policy', 'expert-fetch', 'telemetry'],
         'objective': 'Check GB10 applicability of residency, prefetch, and telemetry capsules.', 'depends_on': ['inspect_engine']},
        {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
         'objective': 'Integrate startup expert preload list.', 'depends_on': ['preflight_features']},
        {'id': 'integrate_prefetch', 'kind': 'integrate', 'parts': ['expert-fetch'],
         'objective': 'Integrate best-effort expert warming predictor.', 'depends_on': ['preflight_features']},
        {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'],
         'objective': 'Integrate runtime event recorder.', 'depends_on': ['preflight_features']},
        {'id': 'combine_features', 'kind': 'merge',
         'objective': 'Combine all three gated changes into one candidate tree.',
         'depends_on': ['integrate_residency', 'integrate_prefetch', 'integrate_telemetry']},
        {'id': 'build_candidate', 'kind': 'build',
         'objective': 'Package combined DGX Spark candidate source bundle.', 'depends_on': ['combine_features']},
        {'id': 'deliver', 'kind': 'deliver',
         'objective': 'Deliver sealed candidate release to lab manager.', 'depends_on': ['build_candidate']},
    ],
}

NVFP4_PRELOAD_IR = {
    'format': 'factory.plan-ir/1',
    'preflight': [],
    'steps': [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
        {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
         'objective': 'Implement bounded offline-ranked NVFP4 expert preloader.', 'depends_on': ['inspect_engine']},
        {'id': 'build_candidate', 'kind': 'build',
         'objective': 'Package DGX Spark candidate source bundle.', 'depends_on': ['integrate_residency']},
        {'id': 'deliver', 'kind': 'deliver',
         'objective': 'Deliver sealed candidate release to lab manager.', 'depends_on': ['build_candidate']},
    ],
}

OFFICIAL_FOUR_TASK_IRS = {
    '6-compose-ttft-features': COMPOSE_6_DECOUPLED_IR,
    'muse-nvfp4-preload': NVFP4_PRELOAD_IR,
    'muse-q2-ttft-v2': MUSE_DECOUPLED_IR,
    'star-deepseek-v2': STAR_DECOUPLED_IR,
}


class LocalLabAndWorkerStub:
    """Explicit test/local-lab stand-in for ``Controller.facade`` (separated from live DGX Spark runs).

    Executes real ``NodeChecks`` (with ``RoleReviewer``), real git edits + ``LabManager.source_bundle``,
    real OCI image + GGUF pack sealing via ``LabManager.release`` (``factory.release/1``), real
    ``LabManager.draft_task`` / ``compose`` / ``send``, real ``factory.lab-report/1`` admission &
    measurement ingestion via ``LabManager.report``, and a terminal ``accept`` decision.
    """

    EXECUTABLE = b'\x7fELF local-lab-stub llama-server'

    def __init__(self, scratch_root: Path):
        self.scratch_root = scratch_root
        self.scratch_root.mkdir(parents=True, exist_ok=True)
        self._oci_dir = self._make_oci_layout(self.scratch_root / 'oci-arm64')
        self._pack_files = self._make_pack(self.scratch_root / 'pack')
        from jiuwenswarm.factory.ccs.weight_pack_compiler.tests import wpc_gguf_fixture as gguf
        q2_dir = self.scratch_root / 'q2'
        q2_dir.mkdir()
        self._q2_files = gguf.make_q2(q2_dir)
        source_files = gguf.make_source(self.scratch_root)
        q2_bytes = sum(path.stat().st_size for path in self._q2_files)
        self.q2_pack_inputs = dict(source_pack=str(source_files[0]), expect_bytes_range=[q2_bytes, q2_bytes])

    @staticmethod
    def _git(repo: Path, *args: str) -> str:
        import subprocess
        res = subprocess.run(['git', '-C', str(repo), *args], check=True, capture_output=True, text=True)
        return res.stdout.strip()

    @classmethod
    def _ensure_local_checkout(cls, home: Path, subpath: str) -> tuple[Path, str]:
        checkout = home / 'agent-workspace' / subpath
        if not (checkout / '.git').exists():
            checkout.mkdir(parents=True, exist_ok=True)
            cls._git(checkout, 'init', '-q')
            cls._git(checkout, 'config', 'user.email', 'factory-test@local')
            cls._git(checkout, 'config', 'user.name', 'Factory Test')
            (checkout / 'README.md').write_text('stock llama.cpp test tree\n', encoding='utf-8')
            cls._git(checkout, 'add', 'README.md')
            cls._git(checkout, 'commit', '-qm', 'base commit')
        base = cls._git(checkout, 'rev-list', '--max-parents=0', 'HEAD').splitlines()[0]
        return checkout, base

    @classmethod
    def _make_oci_layout(cls, root: Path) -> Path:
        import hashlib
        import io
        import tarfile

        if (root / 'index.json').is_file():
            return root
        blobs = root / 'blobs' / 'sha256'
        blobs.mkdir(parents=True, exist_ok=True)

        def put(data: bytes) -> tuple[str, int]:
            sha = hashlib.sha256(data).hexdigest()
            (blobs / sha).write_bytes(data)
            return 'sha256:' + sha, len(data)

        layer = io.BytesIO()
        with tarfile.open(fileobj=layer, mode='w:gz') as tar:
            info = tarfile.TarInfo('opt/llamacpp/llama-server')
            info.size = len(cls.EXECUTABLE)
            tar.addfile(info, io.BytesIO(cls.EXECUTABLE))
        layer_digest, layer_size = put(layer.getvalue())
        cfg = json.dumps({
            'architecture': 'arm64',
            'os': 'linux',
            'config': {'Entrypoint': ['/opt/llamacpp/llama-server']},
            'rootfs': {'type': 'layers', 'diff_ids': ['sha256:' + '0' * 64]},
        }).encode()
        cfg_digest, cfg_size = put(cfg)
        manifest = json.dumps({
            'schemaVersion': 2,
            'mediaType': 'application/vnd.oci.image.manifest.v1+json',
            'config': {'mediaType': 'application/vnd.oci.image.config.v1+json', 'digest': cfg_digest, 'size': cfg_size},
            'layers': [{'mediaType': 'application/vnd.oci.image.layer.v1.tar+gzip', 'digest': layer_digest, 'size': layer_size}],
        }).encode()
        man_digest, man_size = put(manifest)
        (root / 'index.json').write_text(json.dumps({
            'schemaVersion': 2,
            'manifests': [{
                'mediaType': 'application/vnd.oci.image.manifest.v1+json',
                'digest': man_digest,
                'size': man_size,
                'platform': {'os': 'linux', 'architecture': 'arm64'},
            }],
        }), encoding='utf-8')
        (root / 'oci-layout').write_text('{"imageLayoutVersion":"1.0.0"}', encoding='utf-8')
        return root

    @staticmethod
    def _make_pack(pack_dir: Path) -> list[Path]:
        pack_dir.mkdir(parents=True, exist_ok=True)
        s1 = pack_dir / 'model-00001-of-00002.gguf'
        s2 = pack_dir / 'model-00002-of-00002.gguf'
        s1.write_bytes(b'GGUF local stub shard 1 ' * 128)
        s2.write_bytes(b'GGUF local stub shard 2 ' * 128)
        return [s1, s2]

    def _lab_report(self, store, task, gnode, checkout, base_commit):
        import hashlib
        import os
        from unittest.mock import patch

        from jiuwenswarm.factory import contract as contract_mod, muse_q2_pack, node_check, taskgraph
        from jiuwenswarm.factory.lab_agent import LabAgent
        from jiuwenswarm.factory.lab_build import read_bundle
        from jiuwenswarm.factory.lab_mailbox import Mailbox
        from jiuwenswarm.factory.lab_manager import LabManager, contract_view

        task_id, node_id = task['task_id'], gnode['node_id']
        mgr = LabManager(store, Mailbox(store.home / 'fixture-lab-mailbox'), route='mailbox')
        source = store._db.execute(
            "SELECT artifact_id FROM artifacts WHERE task_id=? AND artifact_id LIKE 'lab-source:%' "
            "ORDER BY rowid DESC LIMIT 1",
            (task_id,),
        ).fetchone()
        if source:
            src_aid, = source
            src_art = store.read_artifact(task_id, src_aid)
            bdoc = read_bundle(store.home / src_art['location'])
            cand_subject = {
                'kind': 'source',
                'transfer': 'attach',
                'identity': {
                    'base_commit': bdoc['source']['base_commit'],
                    'head_tree': bdoc['source']['head_tree'],
                    'artifact_id': src_aid,
                },
            }
        else:
            bundled = mgr.source_bundle(
                task_id, str(checkout), base_commit, 'llama-server-cuda-sm121', include_base=True,
            )
            src_aid = bundled['artifact_id']
            cand_subject = bundled['subject']

        c_doc = contract_mod.load_for_task(task, task['contract_id'])
        arms = [a['id'] for a in c_doc['arms']]
        pack_options = {'pack_files': self._pack_files}
        first_shard = self._pack_files[0].name
        if edge := muse_q2_pack.compiled_pack_edge(c_doc):
            producer, port = edge.split('.')
            compiler, = [row for row in taskgraph.plan_get(store, task_id)['nodes']
                         if row.get('node_contract') == producer]
            receipt, = [row for row in node_check.accepted_tool_receipts(store, task_id, compiler, port)
                        if row['entry'].get('seal') == 'manifest']
            manifest = store.read_artifact(task_id, receipt['verifier']['sealed_artifact'])
            pack_options = {'pack_manifest': store.home / manifest['location'],
                            'pack_root': self._q2_files[0].parent}
            first_shard = self._q2_files[0].name
        exec_sha = hashlib.sha256(self.EXECUTABLE).hexdigest()
        launch_arms = {
            arm: {
                'argv': ['-m', '{pack}/' + first_shard, '--arm', arm],
                'env': {'FACTORY_FEATURE_ON': '0' if arm in {'reference', 'off', 'stock'} else '1'},
                'mounts': [{'role': 'pack', 'target': '/models', 'readonly': True}],
                'limits': {'memory_bytes': 64 << 30, 'swap_bytes': 0},
            }
            for arm in arms
        }
        sealed = mgr.release(
            task_id,
            source_artifact=src_aid,
            **pack_options,
            shard_parts=False,
            engine={
                'oci_layout': str(self._oci_dir),
                'platform': 'linux/arm64',
                'profile': task.get('target') or 'spark-gb10',
                'executable': {'path': '/opt/llamacpp/llama-server', 'sha256': exec_sha},
            },
            launch=launch_arms,
        )
        subjects = {
            'stock_engine': {'kind': 'stock', 'identity': {'name': 'stock llama.cpp'}},
            'candidate_engine': cand_subject,
        }
        arm_subjects = {
            arm: ('stock_engine' if arm in {'reference', 'stock'} else 'candidate_engine')
            for arm in arms
        }
        drafted = mgr.draft_task(task_id, arm_subjects=arm_subjects, subjects=subjects)
        assert drafted['problems'] == [], drafted['problems']
        composed = mgr.compose(
            task_id, drafted['lab_task'], node_id=node_id, release=sealed['release_digest'],
        )
        with patch.dict(os.environ, {'FACTORY_NODE_ID': node_id}):
            request_id = mgr.send(task_id, composed['package_id'], node_id)['request_id']

        package = mgr.mailbox.package(request_id)
        lab_task = package['lab_task']
        agent = LabAgent(mgr.mailbox, name='local-lab-stub', kind='command', profile=task['target'],
                         cache=self.scratch_root / 'receiver-cache')
        agent.accept(request_id, 'Inspect fixture bytes without loading the model')
        admission = agent.admit(request_id)
        assert admission['decision'] == 'admitted', admission
        assert admission['release_digest'] == sealed['release_digest']
        assert admission['image']['manifest_digest'] == sealed['document']['engine']['manifest']['digest']

        units = contract_view(c_doc)['metrics']
        results, checks = [], []
        for test in lab_task['tests']:
            for arm in test['arms']:
                if 'check' in test:
                    checks.append(dict(test_id=test['id'], check=test['check'], arm=arm, verdict='pass'))
                for metric in test.get('measure', []):
                    for request in test.get('requests') or [None]:
                        unit = units[metric]
                        control = arm in {'reference', 'off', 'stock'}
                        baseline, candidate = (80.0, 72.0) if unit == 'GiB' else (420.0, 285.0)
                        value = baseline if control else candidate
                        results.append(dict(test_id=test['id'], arm=arm, metric=metric, unit=unit,
                                            value=value, samples=[value, value + 2.0],
                                            **({'request': request} if request else {})))
        sections = {'setup': 'Isolated local-lab fixture.',
                    'results': 'Synthetic samples and check verdicts cover the requested matrix.',
                    'deviations': 'Hardware execution is simulated.'}
        if edge:
            manifest_sha = manifest['sha256']
            assert package['compiled_q2_pack']['manifest_sha256'] == manifest_sha
            assert admission['pack']['manifest_sha256'] == manifest_sha
            sections[muse_q2_pack.REPORT_SECTION] = json.dumps(dict.fromkeys(arms, manifest_sha))
        report = dict(outcome='completed', summary='Local-lab fixture verified release admission.',
                      sections=sections, results=results, checks=checks,
                      limits=['Synthetic timings and check verdicts.'])
        files = {}
        if gnode['kind'] == 'measure':
            samples = self.scratch_root / f'{request_id}-samples.json'
            samples.write_text(json.dumps(results), encoding='utf-8')
            files['samples.json'] = samples
        agent.report(request_id, report, files=files)
        recorded = mgr.report(task_id, request_id)
        assert recorded['valid'] and recorded['report']['verdict'] == 'pass', recorded
        return recorded

    async def __call__(self, request_event):
        import hashlib
        from jiuwenswarm.factory import contract as contract_mod, node_check, taskgraph
        from jiuwenswarm.factory.lab_manager import LabManager
        from jiuwenswarm.factory.store import Store

        class _LocalRoleReviewer:
            identity = 'local-e2e-stub-reviewer'

            def __call__(self, prompt: str, *, role: str, workspace=None) -> str:
                packet = json.loads(prompt.split('\n')[-1])
                if role == 'checker':
                    return json.dumps({
                        'verdict': 'pass',
                        'rules': [{'rule': packet['rules'], 'status': 'pass', 'evidence': packet['step_claim']}],
                        'findings': [],
                    })
                return json.dumps({
                    'verdict': 'pass',
                    'outputs': [{'output': k, 'status': 'pass', 'evidence': k} for k in packet['artifacts']],
                    'issues': [],
                })

        raw_query = request_event.params['query']
        parsed = json.loads(raw_query) if raw_query.strip().startswith('{') else None
        task_id = request_event.params.get('task_id') or (parsed or {}).get('task_id')

        # Determine factory_home from request_event or registered contract base
        home = None
        if isinstance(parsed, dict) and parsed.get('checkout'):
            home = Path(parsed['checkout']).resolve().parents[1]
        if home is None and task_id in contract_mod._TASK_LATEST_BASE:
            home = contract_mod._TASK_LATEST_BASE[task_id]
        assert home is not None, f'Could not resolve factory_home for {task_id}'

        with Store(home) as store:
            task = store.get_task(task_id)
            subpath = (task.get('source') or {}).get('subpath') or 'llama.cpp'
            checkout, base_commit = self._ensure_local_checkout(home, subpath)

            if isinstance(parsed, dict) and 'node_id' in parsed:
                node_id = parsed['node_id']
                graph = taskgraph.plan_get(store, task_id)
                gnode = next(n for n in graph['nodes'] if n['node_id'] == node_id)
                spec = gnode['check']
                class _LocalStubNodeChecks(node_check.NodeChecks):
                    def _call_verifier(self, request, work):
                        ver = request['verifier']
                        if request['entry'].get('seal') == 'manifest':
                            return super()._call_verifier(request, work)
                        req_stage = request['entry'].get('stage') or 'native CC execution'
                        return {
                            'cc': '2',
                            'call': f'local-stub-{request["key"][:12]}',
                            'release': ver['release'],
                            'capability': ver['capability'],
                            'state': 'succeeded',
                            'reason': 'COMPLETED',
                            'outputs': {
                                'done': True,
                                'verified': True,
                                'stage_reached': req_stage,
                                'checks': [{
                                    'name': 'local_stub_verification',
                                    'status': 'pass',
                                    'stage': req_stage,
                                    'detail': 'Verified in isolated local-lab E2E stub',
                                }],
                            },
                        }

                checks = _LocalStubNodeChecks(store, reviewer=_LocalRoleReviewer())
                candidates: dict[str, dict] = {}
                extra_evidence: list[str] = []

                needed_ports = {
                    o['name'] for o in spec['outputs'] if o.get('required', True)
                } | {p for cc_e in spec['ccs'] for p in cc_e['outputs']}

                for out in spec['outputs']:
                    oname = out['name']
                    okind = out['kind']
                    if oname not in needed_ports:
                        continue
                    if okind == 'evidence':
                        if gnode['kind'] == 'measure':
                            report = self._lab_report(store, task, gnode, checkout, base_commit)
                            evidence_id = report['evidence_id']
                        else:
                            values = {'node_id': node_id, 'output': oname, 'status': 'verified'}
                            if oname == 'compiled_pack' and any(
                                tool.get('seal') == 'manifest' for cc in spec['ccs'] for tool in cc['checker']['tools']
                            ):
                                values['pack'] = str(self._q2_files[0])
                            obs = store.append_observation(task_id, {'kind': 'measurement', 'values': values})
                            evidence_id = obs['obs_id']
                        candidates[oname] = {'refs': {'evidence_ids': [evidence_id]}}
                    elif okind == 'image':
                        attempt_id = f'build-{node_id}'
                        image_id = 'sha256:' + hashlib.sha256(self.EXECUTABLE).hexdigest()
                        store._insert('attempts', {
                            'attempt_id': attempt_id,
                            'task_id': task_id,
                            'kind': 'build',
                            'idem_key': f'idem-{node_id}',
                            'fingerprint': f'fp-{node_id}',
                            'request': {'node_id': node_id},
                            'state': 'succeeded',
                            'jobq_id': None,
                            'owner': {},
                            'started': time.time(),
                            'ended': time.time(),
                            'resources': {},
                            'result_refs': [],
                            'cleanup_state': 'clean',
                            'history': [],
                        })
                        store.put_artifact(
                            task_id,
                            f'{attempt_id}:receipt',
                            json.dumps({'image_id': image_id}).encode('utf-8'),
                            'application/json',
                            attempt_id,
                        )
                        candidates[oname] = {'refs': {'build_attempt_id': attempt_id, 'image_id': image_id}}
                    elif okind == 'diff':
                        target_c = checkout / f'{node_id}.cpp'
                        target_c.write_text(
                            f'// local-stub feature implementation for {node_id}\nint {node_id}_flag = 0;\n',
                            encoding='utf-8',
                        )
                        candidates[oname] = {'checkout': str(checkout)}
                    elif okind == 'source_bundle':
                        (checkout / 'candidate_build_stamp.h').write_text(
                            f'#define CANDIDATE_NODE "{node_id}"\n', encoding='utf-8',
                        )
                        mgr = LabManager(store, route='mailbox')
                        bundled = mgr.source_bundle(
                            task_id, str(checkout), base_commit, 'llama-server-cuda-sm121', include_base=True,
                        )
                        candidates[oname] = {'refs': {'artifact_ids': [bundled['artifact_id']]}}
                    elif okind == 'lab_request':
                        rep_out = self._lab_report(store, task, gnode, checkout, base_commit)
                        extra_evidence.append(rep_out['evidence_id'])
                        candidates[oname] = {'refs': {'request_id': rep_out['request_id'],
                                                      'report_id': rep_out['evidence_id']}}

                ev_ids: list[str] = []
                orig_scoped_runner = node_check._scoped_runner
                node_check._scoped_runner = lambda req: (
                    None if (req.get('verifier') or {}).get('cc') == 'weights.build_expert_scale_wiring'
                    else orig_scoped_runner(req)
                )
                try:
                    for cc_entry in spec['ccs']:
                        sub_cand = {k: dict(candidates[k]) for k in cc_entry['outputs']}
                        for tool in cc_entry['checker']['tools']:
                            port, = tool['outputs']
                            if tool.get('seal') == 'manifest':
                                sub_cand[port]['verifier_inputs'] = {'pack': str(self._q2_files[0])}
                            elif gnode['kind'] == 'measure':
                                file, = report['report']['files']
                                artifact = store.read_artifact(task_id, file['artifact_id'])
                                sub_cand[port]['verifier_inputs'] = {
                                    'evidence': {'uri': (store.home / artifact['location']).as_uri(),
                                                 'sha256': file['sha256']},
                                }
                        part = checks.start(
                            task_id, node_id, 'cc:' + cc_entry['cc'],
                            candidates=sub_cand, step_claim=f'completed {node_id}', background=False,
                        )
                        assert part['passed'], part
                        ev_ids.append(part['obs_id'])
                    verdict = checks.start(task_id, node_id, 'node', candidates=candidates, background=False)
                    assert verdict['passed'], verdict
                    ev_ids.append(verdict['obs_id'])
                    ev_ids.extend(extra_evidence)

                    cur_task = store.get_task(task_id)
                    dec = store.advance_decision(
                        task_id,
                        cur_task['current_decision_rev'],
                        {
                            'hypothesis': f'Close node {node_id}',
                            'evidence_ids': ev_ids,
                        },
                    )
                    cur_graph = taskgraph.plan_get(store, task_id)
                    taskgraph.plan_patch(
                        store,
                        task_id,
                        {'update': [{'node_id': node_id, 'state': 'done', 'evidence_ids': ev_ids}]},
                        cur_graph['rev'],
                        dec['rev'],
                    )
                finally:
                    node_check._scoped_runner = orig_scoped_runner
            else:
                # Task-level completion turn after all nodes are done -> publish terminal `accept` decision
                cur_task = store.get_task(task_id)
                lab_rows = store._db.execute(
                    'SELECT obs_id FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC LIMIT 1',
                    (task_id, 'lab_report'),
                ).fetchall()
                verdict_rows = store._db.execute(
                    "SELECT obs_id FROM observations WHERE task_id=? AND kind='node_check' ORDER BY rowid DESC LIMIT 3",
                    (task_id,),
                ).fetchall()
                refs = [r[0] for r in lab_rows] + [r[0] for r in verdict_rows]
                store.advance_decision(
                    task_id,
                    cur_task['current_decision_rev'],
                    {
                        'hypothesis': 'All graph nodes, parity checks, and lab metrics passed; accept candidate release.',
                        'action': {'type': 'accept', 'rationale': 'All parity checks and TTFT targets satisfied.'},
                        'evidence_ids': refs,
                    },
                )

        yield {'event': 'chat.final'}


def test_seam2_live_owned_checkout_mirror_and_in_process_replanner(tmp_path: Path, monkeypatch):
    import subprocess
    from jiuwenswarm.factory import scheduler_actions

    # 1. Create a real local git mirror for llama.cpp and capture its 40-char commit SHA
    mirror_root = tmp_path / 'git-mirrors'
    llama_mirror = mirror_root / 'llama.cpp'
    llama_mirror.mkdir(parents=True)
    subprocess.run(['git', '-C', str(llama_mirror), 'init', '-q'], check=True)
    subprocess.run(['git', '-C', str(llama_mirror), 'config', 'user.email', 'mirror@local'], check=True)
    subprocess.run(['git', '-C', str(llama_mirror), 'config', 'user.name', 'Mirror'], check=True)
    (llama_mirror / 'CMakeLists.txt').write_text('project(llama_cpp)\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(llama_mirror), 'add', 'CMakeLists.txt'], check=True)
    subprocess.run(['git', '-C', str(llama_mirror), 'commit', '-qm', 'pinned mirror base'], check=True)
    mirror_sha = subprocess.run(
        ['git', '-C', str(llama_mirror), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True,
    ).stdout.strip()
    assert len(mirror_sha) == 40

    # Verify prepare_owned_checkout both fails upfront without mirror and clones cleanly from FACTORY_SOURCE_MIRROR_DIR
    monkeypatch.delenv('FACTORY_SOURCE_MIRROR_DIR', raising=False)
    with pytest.raises(ValueError, match='FACTORY_SOURCE_MIRROR_DIR'):
        scheduler_handoff.prepare_owned_checkout(
            tmp_path / 'mirror-missing',
            {'subpath': 'llama.cpp', 'pre_integration_commit': mirror_sha},
            {'source_repository': 'https://github.com/ggml-org/llama.cpp'},
            require=True,
        )

    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(mirror_root))
    cloned_home = tmp_path / 'mirror-cloned'
    co_info = scheduler_handoff.prepare_owned_checkout(
        cloned_home,
        {'subpath': 'llama.cpp', 'pre_integration_commit': mirror_sha[:12]},
        {'source_repository': 'https://github.com/ggml-org/llama.cpp'},
        require=True,
    )
    assert co_info['prepared'] is True
    assert co_info['commit'] == mirror_sha
    assert (cloned_home / 'agent-workspace' / 'llama.cpp' / 'CMakeLists.txt').is_file()
    probe_ctrl = Controller(cloned_home)
    try:
        src_dict = {'subpath': 'llama.cpp', 'pre_integration_commit': mirror_sha[:10]}
        probe_ctrl._init_owned_source(src_dict)
        assert src_dict['pre_integration_commit'] == mirror_sha
    finally:
        probe_ctrl.store.close()

    doc = req.load(MUSE_CONTRACT)

    async def invoke_initial(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(MUSE_DECOUPLED_IR)}

    plan_dir = tmp_path / 'plan-live-mirror'
    pstat = asyncio.run(
        ai_planner.synthesize(doc, plan_dir, invoke=invoke_initial, intent_run_id='intent-20261201T000000Z-abcdef')
    )
    assert pstat['state'] == 'succeeded', pstat

    # Verify full Seam 1 provenance in status.json, graph.json, task.json, and footage.jsonl
    task_json = json.loads((plan_dir / 'task.json').read_text(encoding='utf-8'))
    assert task_json['operator_labels']['source_intent_id'] == 'intent-20261201T000000Z-abcdef'
    assert task_json['operator_labels']['intent_run_id'] == 'intent-20261201T000000Z-abcdef'

    # Explicit prepare_checkout=True when pinned commit is absent from mirror fails upfront with clear readiness diagnostic
    with pytest.raises(ValueError, match='FACTORY_SOURCE_MIRROR_DIR'):
        scheduler_handoff.ingest_graph_for_scheduler(
            plan_dir / 'graph.json',
            tmp_path / 'sched-missing-commit',
            mode='live',
            prepare_checkout=True,
        )

    sched_home = tmp_path / 'sched-live-ready'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(
        plan_dir / 'graph.json',
        sched_home,
        mode='live',
    )
    assert ingested['mode'] == 'live'

    # 2. Default in-process FACTORY_REPLANNER (`ai_planner:replan_for_scheduler`) synthesizes TLC-proven v2 contract
    monkeypatch.delenv('FACTORY_REPLANNER', raising=False)
    replanned_ir = copy.deepcopy(MUSE_DECOUPLED_IR)
    replanned_ir['steps'].insert(
        2,
        {
            'id': 'audit_alignment',
            'kind': 'investigate',
            'parts': ['nvfp4-reader'],
            'objective': 'Verify tensor alignment invariants before reader integration.',
            'depends_on': ['inspect_engine'],
        },
    )
    replanned_ir['steps'][3]['depends_on'] = ['audit_alignment']

    async def invoke_replan(prompt: str, _system: str) -> dict:
        assert 'Runtime scheduler requested a replan' in prompt
        return {'text': json.dumps(replanned_ir)}

    monkeypatch.setattr(ai_planner, 'REPLANNER_INVOKE', invoke_replan)

    ctrl = Controller(sched_home)
    try:
        tid = ingested['task_id']
        ev = ctrl.store.append_observation(tid, {'kind': 'node_check', 'host_run': {'by': 'test'}, 'values': {'passed': False}})
        req_out = scheduler_actions.request_replan(
            ctrl.store, tid, 'integrate_reader', 'Split tensor alignment investigation before reader integration', [ev['obs_id']],
        )
        assert req_out['admitted'] is True
        done = scheduler_actions.run_replans(ctrl.store, tid)
        assert len(done) == 1
        assert done[0]['outcome'] == 'revised', done
        assert not (sched_home / 'REPLAN.md').exists()
        updated_graph = {n['node_id'] for n in ctrl.store._db.execute(
            "SELECT record FROM evidence WHERE task_id=? AND type='plan' ORDER BY cursor DESC LIMIT 1", (tid,)
        ).fetchall() for n in json.loads(n[0]).get('nodes', [])}
        from jiuwenswarm.factory import taskgraph
        live_nodes = {n['node_id'] for n in taskgraph.plan_get(ctrl.store, tid)['nodes']}
        assert 'audit_alignment' in live_nodes
    finally:
        ctrl.store.close()


def test_e2e_all_four_official_tasks_intent_to_planner_to_live_scheduler_final_outputs(tmp_path: Path):
    """Exercise ALL 4 official tasks end-to-end:
    Intent Compiler -> Planner (real 2-pass TLC, 0 CC gaps) -> Scheduler init(mode='live') -> start -> terminal output.
    """
    tla_check.tools()
    intent_root = tmp_path / 'all4-intent'
    planner_root = tmp_path / 'all4-planner'
    scheduler_root = tmp_path / 'all4-scheduler'
    intent_root.mkdir()
    planner_root.mkdir()
    scheduler_root.mkdir()

    active_ir_box: dict[str, dict] = {'ir': COMPOSE_6_DECOUPLED_IR}

    async def planner_invoke(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(active_ir_box['ir'])}

    stub = LocalLabAndWorkerStub(tmp_path / 'local-lab-fixtures')

    app = FastAPI()
    factory_svc = attach_factory_routes(app, service=FactoryHttpService(roots=[scheduler_root]))
    attach_intent_routes(app, FactoryIntentService(root=intent_root))
    attach_planner_routes(
        app,
        service=FactoryPlannerService(root=planner_root, intent_root=intent_root, invoke=planner_invoke),
    )
    scheduler_svc = FactorySchedulerService(root=scheduler_root, planner_root=planner_root, factory_service=factory_svc)
    scheduler_svc.scheduler_runner = partial(stand_in_scheduler, q2_pack_inputs=stub.q2_pack_inputs)
    scheduler_svc.controller_facade = stub
    attach_scheduler_routes(app, scheduler_svc)

    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        # Preflight check on Stage 3 environment endpoint
        sched_env = client.get('/api/factory/scheduler/environment')
        assert sched_env.status_code == 200
        env_body = sched_env.json()
        assert env_body['git_available'] is True
        assert env_body['replanner_configured'] is True
        assert env_body['ready_for_live'] is True

        # Verify all 4 official tasks appear in Stage 1 presets with full Auto-Fill metadata & 0 problems
        presets_resp = client.get('/api/factory/intent/presets')
        assert presets_resp.status_code == 200
        presets_list = presets_resp.json()['presets']
        by_id = {p['id']: p for p in presets_list}
        assert set(OFFICIAL_FOUR_TASK_IRS.keys()) <= set(by_id.keys())
        for task_key in OFFICIAL_FOUR_TASK_IRS:
            p = by_id[task_key]
            assert p['planner_problems'] == []
            assert p['text'] and p['objective'] and p['target'] and p['repo'] and p['revision']

        # Drive every single one of the 4 official tasks end-to-end to terminal `accepted` + sealed `factory.release/1`
        for task_key, ir_doc in OFFICIAL_FOUR_TASK_IRS.items():
            active_ir_box['ir'] = ir_doc

            # Stage 1: Intent Compiler
            r1 = client.post('/api/factory/intent/runs', json={'preset_id': task_key}, headers=origin)
            assert r1.status_code in (200, 201, 202), (task_key, r1.text)
            intent_id = r1.json()['id']

            d1 = None
            for _ in range(300):
                d1 = client.get(f'/api/factory/intent/runs/{intent_id}').json()
                if d1['status']['state'] not in {'pending', 'running'}:
                    break
                time.sleep(0.05)
            assert d1 is not None and d1['status']['state'] == 'succeeded', (task_key, d1)
            assert d1['planner_compatible'] is True

            # Stage 2: Formal TaskGraph Planner (0 missing CCs, real 2-pass TLC)
            r2 = client.post('/api/factory/planner/runs', json={'intent_run_id': intent_id}, headers=origin)
            assert r2.status_code in (200, 201, 202), (task_key, r2.text)
            plan_id = r2.json()['id']

            d2 = None
            for _ in range(400):
                d2 = client.get(f'/api/factory/planner/runs/{plan_id}').json()
                if d2['status']['state'] not in {'pending', 'running'}:
                    break
                time.sleep(0.1)
            assert d2 is not None and d2['status']['state'] == 'succeeded', (task_key, d2)
            assert d2['status']['intent_run_id'] == intent_id
            assert (d2.get('cc_resolution') or {}).get('missing_capabilities', []) == []
            assert d2['verification']['passed'] is True

            # Stage 3: Scheduler init (`mode: 'live'`) + immediate auto-start (`POST /runs/{run_id}/start`)
            r3 = client.post(
                '/api/factory/scheduler/init',
                json={'plan_id': plan_id, 'intent_run_id': intent_id, 'mode': 'live'},
                headers=origin,
            )
            assert r3.status_code == 201, (task_key, r3.text)
            run_id = r3.json()['run_id']
            assert r3.json()['mode'] == 'live'

            start_r = client.post(f'/api/factory/scheduler/runs/{run_id}/start', json={}, headers=origin)
            assert start_r.status_code == 202, (task_key, start_r.text)

            d3 = None
            for _ in range(2400):
                d3 = client.get(f'/api/factory/scheduler/runs/{run_id}').json()
                fo = d3.get('final_outputs') or {}
                if not d3['controller_running'] and (fo.get('terminal_decision') or {}).get('status') in {
                    'accepted', 'rejected', 'paused', 'partial',
                }:
                    break
                time.sleep(0.1)

            assert d3 is not None, task_key
            assert d3['mode'] == 'live'
            assert d3['source_plan_id'] == plan_id
            assert d3['source_intent_id'] == intent_id
            assert d3['next_work']['delivered'] is True, (task_key, d3.get('final_outputs'), d3['next_work'])

            fo = d3['final_outputs']
            assert fo['terminal_decision']['status'] == 'accepted', (task_key, fo['terminal_decision'])
            assert fo['release'] is not None, task_key
            assert len(fo['release']['release_digest']) == 64
            assert fo['release']['source_bundle']['sha256']
            assert fo['release']['image']['manifest_digest'].startswith('sha256:')
            assert fo['release']['image']['profile'] == 'spark-gb10'
            assert len(fo['release']['launch']['arms']) >= 1

            assert fo['lab_report'] is not None, task_key
            assert fo['lab_report']['valid'] is True
            assert fo['lab_report']['verdict'] == 'pass'
            assert len(fo['lab_report']['arms']) >= 1
            assert len(fo['lab_report']['metrics']) >= 1

            assert fo['run_record']['available'] is True
            assert fo['run_record']['schema'] == 'factory.run-record/2'
            assert fo['audit_links']['graph_json_url'].endswith(f'/{plan_id}/graph.json')
            assert fo['audit_links']['intent_footage_url'].startswith(f'/api/factory/intent/runs/{intent_id}/footage')
            assert fo['audit_links']['planner_footage_url'].startswith(f'/api/factory/planner/runs/{plan_id}/footage')

            rr_resp = client.get(f'/api/factory/scheduler/runs/{run_id}/run-record?download=true')
            assert rr_resp.status_code == 200
            rr_doc = rr_resp.json()
            assert rr_doc['schema'] == 'factory.run-record/2'
            assert rr_doc['task']['planner_handoff']['source_plan_id'] == plan_id
            assert rr_doc['task']['planner_handoff']['source_intent_id'] == intent_id

            if task_key == 'muse-q2-ttft-v2':
                from jiuwenswarm.factory import node_check, taskgraph
                from jiuwenswarm.factory.store import Store

                home, task_id, _ = scheduler_svc._resolve(run_id)
                with Store(home) as store:
                    nodes = {node['node_id']: node for node in taskgraph.plan_get(store, task_id)['nodes']}
                    measures = node_check.accepted_entries(
                        store, task_id, nodes['measure_candidate'], 'measure_candidate_out',
                    )
                    measurement_id, = {ref for row in measures for ref in row['refs']['evidence_ids']}
                    measurement = store.read(task_id, measurement_id)['values']
                    delivered = node_check.accepted_entries(store, task_id, nodes['deliver'], 'lab_request')
                    delivery_id, = {row['refs']['report_id'] for row in delivered}
                    delivery = store.read(task_id, delivery_id)['values']
                    compiler, = [row for row in node_check.accepted_tool_receipts(
                        store, task_id, nodes['build_compiler'], 'compiled_pack',
                    ) if row['entry'].get('seal') == 'manifest']
                    manifest = store.read_artifact(task_id, compiler['verifier']['sealed_artifact'])
                    assert measurement['request_id'] != delivery['request_id']
                    for report in (measurement, delivery):
                        assert report['valid'] and report['verdict'] == 'pass'
                        assert report['admitted_pack_manifest_sha256'] == manifest['sha256']
                        assert report['admitted_image']['manifest_digest'] == fo['release']['image']['manifest_digest']
                    assert delivery['release_digest'] == fo['release']['release_digest']
                    assert fo['release']['pack']['manifest_sha256'] == manifest['sha256']
                    assert fo['lab_report']['request_id'] == delivery['request_id']

