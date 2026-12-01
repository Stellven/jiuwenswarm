"""End-to-end Planner + CCv2 verification across all existing ``intent.contract/2`` TaskRequirements.

Covers:
1. ``engine.build_expert_residency_preloader`` CCv2 bundle validation via real CCv2 ``Host`` (``verify`` & ``check_ranking``).
2. All 4 existing official ``intent.contract/2`` TaskRequirements aligned with upstream Intent Compiler output:
   - ``muse-nvfp4-preload`` (``system-ontology/compiler/examples/muse-nvfp4-preload/contract.yaml``)
   - ``6-compose-ttft-features`` (``jiuwenswarm/factory/requirements/6-compose-ttft-features.contract.yaml``)
   - ``muse-q2-ttft-v2`` (``jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml``)
   - ``star-deepseek-v2`` (``jiuwenswarm/factory/requirements/star-deepseek-v2.contract.yaml``)
   Each resolves with **zero missing capabilities** (never stops at ``awaiting_cc``), compiles native
   ``stage: "preliminary"`` node contracts with ``slots``, ``work.eligible_ccs``, and mandatory review coverage,
   renders pure-ASCII ``Graph.tla``, passes 2-pass TLC verification, and produces a ``graph.json`` + 4-file
   deliverable directory cleanly accepted by downstream Stage 3 ``scheduler_handoff`` and ``finalize_node``.
3. Early hardware target validation (``targets.PROFILES``) and unpinned commit SHA warning in Stage 2.
4. Hardened ``check_origin`` and ``.DS_Store`` round guard on Planner & Intent HTTP services.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import subprocess

from fastapi import FastAPI
from fastapi.testclient import TestClient

from jiuwenswarm.ccv2 import ccv2
from jiuwenswarm.factory import (
    ai_planner,
    contract_v2,
    node_contract,
    node_finalize,
    plan_catalog,
    plan_select,
    planner,
    requirements as req,
    scheduler_handoff,
    targets,
    tla_check,
    tla_graph,
)
from jiuwenswarm.gateway.channel_manager.web.factory_intent_http import FactoryIntentService, attach_intent_routes
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService, attach_planner_routes

REPO = Path(__file__).resolve().parents[2]
CCS_DIR = REPO / 'jiuwenswarm' / 'factory' / 'ccs'
PRELOADER_BUNDLE = CCS_DIR / 'expert_residency_preloader'
PRELOAD_EXAMPLE_CONTRACT = REPO / 'system-ontology' / 'compiler' / 'examples' / 'muse-nvfp4-preload' / 'contract.yaml'
COMPOSE_CONTRACT = REPO / 'jiuwenswarm' / 'factory' / 'requirements' / '6-compose-ttft-features.contract.yaml'
MUSE_CONTRACT = REPO / 'jiuwenswarm' / 'factory' / 'requirements' / 'muse-q2-ttft-v2.contract.yaml'
STAR_CONTRACT = REPO / 'jiuwenswarm' / 'factory' / 'requirements' / 'star-deepseek-v2.contract.yaml'


PRELOAD_IR = {
    'format': 'factory.plan-ir/1',
    'preflight': [],
    'steps': [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
        {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
         'objective': 'Implement startup offline-ranking preloader behind off-by-default switch.', 'depends_on': ['inspect_engine']},
        {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build DGX Spark candidate binary.', 'depends_on': ['integrate_residency']},
        {'id': 'verify_preload', 'kind': 'measure', 'objective': 'Measure cold/warm TTFT and switch-off parity.', 'depends_on': ['build_candidate']},
        {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified candidate bundle to lab.', 'depends_on': ['build_candidate', 'verify_preload']},
    ],
}

COMPOSE_DECOUPLED_IR = {
    'format': 'factory.plan-ir/1',
    'preflight': [
        {'part': 'expert-fetch', 'add': True, 'why': 'predictor sm_87 vs sm_121 applicability check'},
        {'part': 'telemetry', 'add': True, 'why': 'recorder sm_87 vs sm_121 applicability check'},
    ],
    'merge': {'option': 'M1', 'why': 'Combine preloader, predictor, and recorder with independent switches'},
    'steps': [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at pinned revision.', 'depends_on': []},
        {'id': 'preflight_fetch', 'kind': 'investigate', 'parts': ['expert-fetch'],
         'objective': 'Verify predictor applicability on DGX Spark.', 'depends_on': ['inspect_engine']},
        {'id': 'preflight_telemetry', 'kind': 'investigate', 'parts': ['telemetry'],
         'objective': 'Verify recorder applicability on DGX Spark.', 'depends_on': ['inspect_engine']},
        {'id': 'integrate_residency', 'kind': 'integrate', 'parts': ['residency-policy'],
         'objective': 'Implement offline N-ranking preloader for residency-policy.', 'depends_on': ['inspect_engine']},
        {'id': 'integrate_fetch', 'kind': 'integrate', 'parts': ['expert-fetch'],
         'objective': 'Implement best-effort ahead-of-need warming for expert-fetch.', 'depends_on': ['preflight_fetch']},
        {'id': 'integrate_telemetry', 'kind': 'integrate', 'parts': ['telemetry'],
         'objective': 'Implement runtime cache/fetch event recorder for telemetry.', 'depends_on': ['preflight_telemetry']},
        {'id': 'combine', 'kind': 'merge', 'objective': 'Merge preloader, predictor, and recorder cleanly.',
         'depends_on': ['integrate_residency', 'integrate_fetch', 'integrate_telemetry']},
        {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build DGX Spark candidate bundle.', 'depends_on': ['combine']},
        {'id': 'verify_evidence', 'kind': 'measure', 'objective': 'Collect per-arm evidence across all six arms.',
         'depends_on': ['build_candidate']},
        {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified candidate bundle to lab.',
         'depends_on': ['build_candidate', 'verify_evidence']},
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


def test_residency_preloader_ccv2_host_execution(tmp_path: Path):
    """Validate expert_residency_preloader manifest & execute both capabilities via real CCv2 Host."""
    decl = ccv2.load(PRELOADER_BUNDLE / 'cc.yaml')
    assert decl['id'] == 'engine.build_expert_residency_preloader'
    assert 'verify' in decl['capabilities'] and 'check_ranking' in decl['capabilities']

    host = ccv2.Host(tmp_path / 'cc-store', session_grants=['workspace.read', 'process.exec'])
    prepared = host.prepare(PRELOADER_BUNDLE)
    rank_call = host.call(
        prepared,
        'check_ranking',
        {
            'ranking': {
                'layers': 62,
                'experts_per_layer': 256,
                'entries': [
                    {'layer': 0, 'expert_id': 4, 'frequency': 0.09},
                    {'layer': 1, 'expert_id': 12, 'frequency': 0.07},
                ],
            },
            'cache_slots': 16,
            'max_preload_share': 0.5,
        },
    )
    assert rank_call['state'] == 'succeeded', rank_call
    assert rank_call['outputs']['done'] is True
    assert rank_call['outputs']['plan']['warming_headroom_slots'] >= 8

    fake_repo = tmp_path / 'owned_llama'
    (fake_repo / 'src').mkdir(parents=True)
    (fake_repo / 'src' / 'llama-context.cpp').write_text('int x = 0;\n', encoding='utf-8')
    subprocess.run(['git', 'init', '-q'], cwd=fake_repo, check=True)
    subprocess.run(['git', 'config', 'user.email', 'ci@example.com'], cwd=fake_repo, check=True)
    subprocess.run(['git', 'config', 'user.name', 'CI'], cwd=fake_repo, check=True)
    subprocess.run(['git', 'add', '.'], cwd=fake_repo, check=True)
    subprocess.run(['git', 'commit', '-q', '-m', 'base'], cwd=fake_repo, check=True)
    (fake_repo / 'src' / 'llama-expert-preload.cpp').write_text(
        '#include <cstdio>\n#include <cstdlib>\n#include <cstring>\n'
        'bool preload_seed(int layer, int n_layer, int expert_id, int n_expert, int lease_count, double max_share) {\n'
        '  const char * g = std::getenv("LLAMA_EXPERT_PRELOAD");\n'
        '  if (!g || std::strcmp(g, "1") != 0) return false;\n'
        '  const char * rk = std::getenv("LLAMA_EXPERT_PRELOAD_RANKING");\n'
        '  if (!rk || layer < 0 || layer >= n_layer || expert_id < 0 || expert_id >= n_expert) {\n'
        '    std::fprintf(stderr, "expert_residency_preloader: inactive (bad_ranking)\\n");\n'
        '    return false;\n'
        '  }\n'
        '  if (lease_count > 0 || max_share <= 0.0) return false;\n'
        '  std::fprintf(stderr, "expert_residency_preloader: active seeded=2 share_cap=0.50\\n");\n'
        '  std::fprintf(stderr, "expert_residency_preloader: stats seeded=2 warming_headroom_slots=8\\n");\n'
        '  return true;\n'
        '}\n',
        encoding='utf-8',
    )
    verify_call = host.call(prepared, 'verify', {'checkout': str(fake_repo)})
    assert verify_call['state'] == 'succeeded', verify_call
    assert verify_call['outputs']['done'] is True, verify_call['outputs']


def test_all_four_known_task_requirements_run_zero_gap_and_pass_downstream_handoff(tmp_path: Path):
    """Every existing official intent.contract/2 TaskRequirements runs with 0 missing CCs and produces a downstream-accepted graph.json."""
    tla_check.tools()
    cat = plan_catalog.reload(None)
    assert len(cat['capsules']) >= 71

    all_cases = [
        ('muse-nvfp4-preload', PRELOAD_EXAMPLE_CONTRACT, PRELOAD_IR, 'engine.build_expert_residency_preloader'),
        ('6-compose-ttft-features', COMPOSE_CONTRACT, COMPOSE_DECOUPLED_IR, 'engine.build_expert_residency_preloader'),
        ('muse-q2-ttft-v2', MUSE_CONTRACT, MUSE_DECOUPLED_IR, 'engine.build_expert_weight_cache'),
        ('star-deepseek-v2', STAR_CONTRACT, STAR_DECOUPLED_IR, 'engine.build_expert_weight_cache'),
    ]

    for expected_id, contract_path, standin_ir, expected_residency_cc in all_cases:
        doc = req.load(contract_path)
        assert req.input_id(doc) == expected_id
        assert req.problems(doc) == [], f'{expected_id} failed req.problems'

        sel = plan_select.context(doc, cat)
        assert sel['missing_capabilities'] == [], f'{expected_id} hit missing_capabilities: {sel["missing_capabilities"]}'
        assert sel['unrealizable'] == [], f'{expected_id} hit unrealizable: {sel["unrealizable"]}'
        assert sel['cc_resolution']['gaps'] == []
        assert sel['cc_resolution']['part_to_capsule']['residency-policy'] == expected_residency_cc

        async def invoke_standin(_prompt: str, _system: str, ir_payload=standin_ir) -> dict:
            return {'text': json.dumps(ir_payload), 'identity': 'standin-mock-planner'}

        plan_dir = tmp_path / f'plan-{expected_id}'
        pstat = asyncio.run(ai_planner.synthesize(doc, plan_dir, invoke=invoke_standin))
        assert pstat['state'] == 'succeeded', (expected_id, pstat)

        # Verify all 4 deliverable files + strict downstream Stage 3 invariants natively satisfied
        graph_doc = json.loads((plan_dir / 'graph.json').read_text(encoding='utf-8'))
        contract_doc = json.loads((plan_dir / 'contract.json').read_text(encoding='utf-8'))
        plan_doc = json.loads((plan_dir / 'plan.json').read_text(encoding='utf-8'))
        task_doc = json.loads((plan_dir / 'task.json').read_text(encoding='utf-8'))

        assert graph_doc['verification']['static_checks']['passed'] is True
        assert graph_doc['verification']['tlc']['passed'] is True
        assert len(graph_doc['execution_model']['proven']) == 2

        contract_v2.validate(contract_doc)
        nc_doc = node_contract.from_contract(contract_doc)
        assert node_contract.problems(nc_doc, contract_doc) == []
        assert planner.check_plan(plan_doc, nc_doc) == []
        for n in nc_doc['nodes']:
            assert n['stage'] == 'preliminary'
            assert n['work'].get('eligible_ccs')
            assert any(s['id'] == 'bind' and s['at'] == 'work.bound_ccs' for s in n.get('slots', []))
            assert node_contract.obligation_problems(n) == []
            assert node_finalize.preliminary_problems(n) == []

        assert task_doc['target'] in targets.PROFILES
        assert task_doc['source']['subpath'] and task_doc['source']['pre_integration_commit']
        assert task_doc['constraints']['parallel']['max_parallel'] >= 1

        # Zero host absolute paths in task.json, graph.json, contract.json, or node inputs
        for fname in ('graph.json', 'task.json', 'contract.json'):
            raw_txt = (plan_dir / fname).read_text(encoding='utf-8')
            assert '/Users/' not in raw_txt and '/home/' not in raw_txt and str(tmp_path) not in raw_txt, (
                f'{expected_id}: leaked host path into {fname}'
            )
        assert all(n['inputs'] == [graph_doc['task_id'], f'contract:{expected_id}'] for n in graph_doc['nodes'])

        # Deliver node preserves 100% of obligation IDs, observed metrics, and open.needs within <=12 criteria
        deliver_node = next(n for n in nc_doc['nodes'] if n['kind'] == 'deliver')
        deliver_crit = deliver_node['outputs'][0]['criteria']
        assert len(deliver_crit) <= 12 and all(len(c) <= 600 for c in deliver_crit)
        deliver_joined = ' \n '.join(deliver_crit)
        for ob in req.obligations_list(doc):
            assert f"[{ob['id']}]" in deliver_joined, f"{expected_id}: missing {ob['id']} in deliver criteria"
        for mid in req.measurement_info(doc)['observed']:
            assert f'[{mid}]' in deliver_joined, f'{expected_id}: missing {mid} in deliver criteria'
        for need in req.open_info(doc)['needs']:
            assert f"[{need['id']}]" in deliver_joined, f"{expected_id}: missing {need['id']} in deliver criteria"

        # Single-feature muse-nvfp4-preload must have zero 6-compose cross-task contamination
        if expected_id == 'muse-nvfp4-preload':
            nc_raw = json.dumps(nc_doc)
            for forbidden in ('on-preload', 'on-prefetch', 'on-telemetry', 'expert-fetch', 'runtime_event_recorder'):
                assert forbidden not in nc_raw, f'muse-nvfp4-preload leaked {forbidden!r}'

        round_tla = (plan_dir / 'rounds' / '1' / 'tla' / 'Graph.tla').read_text(encoding='utf-8')
        assert round_tla.isascii()
        parsed_tla = tla_graph.parse_taskgraph_tla(round_tla)
        assert all(n.get('stage') == 'preliminary' and n.get('slots') for n in parsed_tla['node_contracts']['nodes'])

        # Downstream Stage 3 handoff + root node finalization
        sched_home = tmp_path / f'sched-{expected_id}'
        ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', sched_home)
        assert ingested['task_id']
        seeded_txt = json.dumps(ingested['graph'])
        assert '/Users/' not in seeded_txt and '/home/' not in seeded_txt and str(tmp_path) not in seeded_txt
        fin = scheduler_handoff.finalize_node(sched_home, ingested['task_id'], node_id='inspect_engine')
        assert fin['admitted'] is True, (expected_id, fin)


def test_hardware_target_alignment_and_unpinned_sha_warning(tmp_path: Path):
    """Unsupported hardware fails early in Stage 1/2, and unpinned SHA surfaces an explicit Stage 2 warning."""
    compose = req.load(COMPOSE_CONTRACT)

    bad_hw = copy.deepcopy(compose)
    bad_hw['subject']['machine'] = {
        'name': 'Generic H100 Cluster',
        'hardware': 'hw/h100-sxm5',
        'platform': {'arch': 'x86_64', 'gpu': 'NVIDIA H100', 'cuda': '12.4'},
    }
    probs = req.problems(bad_hw)
    assert any('unsupported target hardware profile' in p and 'spark-gb10' in p for p in probs), probs

    short_sha_doc = copy.deepcopy(compose)
    short_sha_doc['subject']['engine']['revision'] = '9048bad8'

    async def standin_invoke(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(COMPOSE_DECOUPLED_IR)}

    plan_dir = tmp_path / 'plan-short-sha'
    pstat = asyncio.run(ai_planner.synthesize(short_sha_doc, plan_dir, invoke=standin_invoke))
    assert pstat['state'] == 'succeeded'
    assert any('40-char' in w for w in (pstat.get('warnings') or []))


def test_planner_http_lists_all_four_requirements_and_hardens_origin(tmp_path: Path):
    """Planner HTTP exposes all 4 official TaskRequirements and enforces hardened check_origin + .DS_Store guard."""
    intent_root = tmp_path / 'intent'
    planner_root = tmp_path / 'planner'
    intent_root.mkdir()
    planner_root.mkdir()

    app = FastAPI()
    attach_intent_routes(app, FactoryIntentService(root=intent_root))
    attach_planner_routes(app, service=FactoryPlannerService(root=planner_root, intent_root=intent_root))
    api = TestClient(app)

    reqs_resp = api.get('/api/factory/planner/requirements')
    assert reqs_resp.status_code == 200
    req_ids = {r['id'] for r in reqs_resp.json()['requirements']}
    assert {'6-compose-ttft-features', 'muse-nvfp4-preload', 'muse-q2-ttft-v2', 'star-deepseek-v2'} <= req_ids
    assert all(r['problems'] == [] for r in reqs_resp.json()['requirements'])

    for endpoint in ('/api/factory/intent/runs', '/api/factory/planner/runs'):
        assert api.post(endpoint, json={}, headers={'origin': 'http://[::1'}).status_code == 403
        assert api.post(endpoint, json={}, headers={'origin': 'http://[::ffff:8.8.8.8]:5175'}).status_code == 403
        assert api.post(endpoint, json={}, headers={'origin': 'https://evil.example'}).status_code == 403

        r1 = api.post(
            endpoint,
            json={},
            headers={'origin': 'http://[::ffff:127.0.0.1]:5175', 'host': '127.0.0.1:19000'},
        )
        assert r1.status_code == 400, (endpoint, r1.status_code, r1.text)

    intent_id = 'intent-20261130T120000Z-a1b2c3'
    idir = intent_root / intent_id
    (idir / 'rounds' / '1').mkdir(parents=True)
    (idir / 'rounds' / '.DS_Store').write_bytes(b'\x00\x01\x02')
    (idir / 'rounds' / 'notes.txt').write_text('ignore me', encoding='utf-8')
    (idir / 'rounds' / '1' / 'result.json').write_text(json.dumps({'layer': 'passed', 'passed': True}), encoding='utf-8')
    (idir / 'status.json').write_text(json.dumps({'state': 'succeeded'}), encoding='utf-8')

    det = api.get(f'/api/factory/intent/runs/{intent_id}')
    assert det.status_code == 200, det.text
    assert [r['round'] for r in det.json()['rounds']] == [1]
