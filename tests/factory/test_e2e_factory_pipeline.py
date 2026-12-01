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
import json
from pathlib import Path
import shutil
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
import yaml

from jiuwenswarm.ccv2 import ccv2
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
        {'id': 'preflight_cache', 'kind': 'investigate', 'parts': ['residency-policy'], 'objective': 'Preflight cache.', 'depends_on': ['inspect_engine']},
        {'id': 'preflight_fetch', 'kind': 'investigate', 'parts': ['expert-fetch'], 'objective': 'Preflight predictor.', 'depends_on': ['inspect_engine']},
        {'id': 'preflight_telemetry', 'kind': 'investigate', 'parts': ['telemetry'], 'objective': 'Preflight recorder.', 'depends_on': ['inspect_engine']},
        {'id': 'preflight_placement', 'kind': 'investigate', 'parts': ['placement'], 'objective': 'Preflight placement.', 'depends_on': ['inspect_engine']},
        {'id': 'preflight_layout', 'kind': 'investigate', 'parts': ['batch-layout'], 'objective': 'Preflight mapper.', 'depends_on': ['inspect_engine']},
        {'id': 'integrate_cache', 'kind': 'integrate', 'parts': ['residency-policy'], 'objective': 'Integrate cache.', 'depends_on': ['preflight_cache']},
        {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'], 'objective': 'Integrate predictor.', 'depends_on': ['preflight_fetch']},
        {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'], 'objective': 'Integrate recorder.', 'depends_on': ['preflight_telemetry']},
        {'id': 'integrate_placement', 'kind': 'integrate', 'parts': ['placement'], 'objective': 'Integrate placement.', 'depends_on': ['preflight_placement']},
        {'id': 'integrate_layout', 'kind': 'integrate', 'parts': ['batch-layout'], 'objective': 'Integrate mapper.', 'depends_on': ['preflight_layout']},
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
        {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver bundle.', 'depends_on': ['build_candidate']},
    ],
}


def _write_residency_preloader_cc(cc_root: Path, *, cc_id: str = 'engine.residency_preloader') -> Path:
    """Create a valid CCv2 ``engine.residency_preloader`` capsule under ``cc_root``."""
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
    manifest = bundle / 'cc.yaml'
    manifest.write_text(
        f"cc: '2'\nid: {cc_id}\nversion: 1.0.0\n"
        'materials:\n  guide:\n    path: GUIDE.md\n  method:\n    path: METHOD.md\n'
        '  ontology:\n    path: ONTOLOGY.yaml\n  spec:\n    path: components/residency_preloader/component.yaml\n'
        "bindings:\n  default:\n    kind: native\n    command:\n      - '{python}'\n      - '-c'\n      - 'print(1)'\n"
        'capabilities:\n  verify:\n    does: Verify offline-ranked residency-policy expert preloader diff, default-off switch parity, and activation markers.\n'
        '    takes:\n      checkout: text\n    gives:\n      done: json\n    needs: [python]\n    changes: [workspace.read, process.exec]\n',
        encoding='utf-8',
    )
    ccv2.load(manifest)
    return bundle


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



def stand_in_scheduler(home, task_id, node_id, attempt=1, *, turn=None, **_):
    """Test stand-in for one scheduler agent turn (no model): bind the first eligible capsule, give every output
    without a mandatory judge a blocking review, keep every criterion, verifier and ceiling, and propose the final
    under the host-issued turn token, as scheduler_agent.py does."""
    from jiuwenswarm.factory.store import Store
    with Store(home) as store:
        brief = scheduler.finalize_brief(store, task_id, node_id)
        final = copy.deepcopy(brief['preliminary'])
        final['stage'] = 'final'
        final.pop('slots', None)
        final.pop('bounds', None)
        work = final.setdefault('work', {})
        eligible = list(work.get('eligible_ccs') or work.get('helpful_ccs') or [])
        work['bound_ccs'] = [c for c in eligible if c in (brief.get('capsules') or {})][:2] or eligible[:2]
        # An output with criteria but no mandatory judge gets a blocking review: stricter, as the agent would.
        for verifier in final.get('verifiers') or []:
            if not verifier.get('verifier') and verifier.get('review') is not True:
                verifier['review'] = True
        result = scheduler.finalize(store, task_id, node_id, final, 'test stand-in: bind the first eligible capsule',
                                    turn=turn)
    return 0 if result['admitted'] else 1

def _ids(items: list) -> list[str]:
    return [x['node_id'] if isinstance(x, dict) else str(x) for x in items]


def test_seam1_compile_intent_natural_language_to_tlc_verified_graph(tmp_path: Path):
    java_bin, jar_path = tla_check.tools()
    assert java_bin and Path(jar_path).is_file()
    assert len(plan_catalog.load()['capsules']) == 70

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

    # Isolated overlay CC root so request_cc can drop residency_preloader on top of shipped 70-CC catalog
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
        out_bundle = _write_residency_preloader_cc(cc_root)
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
            source_plan_id=f'plan-20261130T000000Z-{label:0<6}'[:27],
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
    bad_final['work']['bound_ccs'] = ['nonexistent.rogue_capsule']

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
        return {'text': json.dumps(MUSE_DECOUPLED_IR)}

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
        for _ in range(50):
            d = client.get(f'/api/factory/intent/runs/{onto_intent_id}').json()
            if d['status']['state'] not in {'pending', 'running'}:
                break
            time.sleep(0.1)
        assert d['status']['state'] == 'succeeded'
        assert d['planner_compatible'] is True
        assert d['sheet_txt']

        # 1B. Stage 1 -> Stage 2 -> Stage 3 full live run on stock 70-CC catalog (`muse-q2-ttft-v2`)
        start_intent = client.post(
            '/api/factory/intent/runs',
            json={'preset_id': 'muse-q2-ttft-v2'},
            headers=origin,
        )
        assert start_intent.status_code in (200, 201, 202), start_intent.text
        intent_id = start_intent.json()['id']

        intent_detail = None
        for _ in range(40):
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
        for _ in range(120):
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
