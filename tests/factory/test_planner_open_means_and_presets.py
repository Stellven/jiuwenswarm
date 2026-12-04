"""Regression tests for open-means `improve` CC selection (MiMo) and all 5 official presets."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path

from jsonschema import Draft202012Validator
import yaml

from jiuwenswarm.factory import (
    ai_planner,
    intent_compiler,
    plan_catalog,
    plan_ir,
    plan_select,
    requirements as req,
    scheduler_handoff,
    tla_check,
)


REPO = Path(__file__).resolve().parents[2]
UPSTREAM_SCHEMA = REPO / 'system-ontology' / 'compiler' / 'references' / 'contract.schema.json'
MIMO_CONTRACT = REPO / 'jiuwenswarm' / 'factory' / 'requirements' / 'mimo-mxfp4-spark-improve.contract.yaml'


def test_all_five_official_presets_pass_upstream_schema_and_planner_intake():
    """Every shipped official preset (4 legacy + MiMo) has 0 upstream contract.schema.json findings and 0 CC gaps."""
    schema = json.loads(UPSTREAM_SCHEMA.read_text(encoding='utf-8'))
    validator = Draft202012Validator(schema)
    cat = plan_catalog.load()

    items = intent_compiler.presets()
    assert [item['id'] for item in items] == [
        '6-compose-ttft-features',
        'muse-nvfp4-preload',
        'muse-q2-ttft-v2',
        'star-deepseek-v2',
        'mimo-mxfp4-spark-improve',
    ]

    for item in items:
        doc = yaml.safe_load(item['contract_yaml'])
        up_errs = [
            f"{'.'.join(str(x) for x in e.path) or '<root>'}: {e.message}"
            for e in sorted(validator.iter_errors(doc), key=lambda e: list(e.path))
        ]
        assert up_errs == [], f"{item['id']} failed upstream contract.schema.json: {up_errs}"
        assert req.problems(doc) == [], f"{item['id']} failed req.problems"

        sel = plan_select.context(doc, cat)
        assert sel['unrealizable'] == [], f"{item['id']} unexpected unrealizable: {sel['unrealizable']}"
        assert sel['missing_capabilities'] == [], f"{item['id']} unexpected missing_capabilities: {sel['missing_capabilities']}"
        if item['id'] == 'mimo-mxfp4-spark-improve':
            assert sel['open_means'] is True
            assert sel['no_code_change'] is False
            assert sel['cc_resolution']['selection_mode'] == 'open_means'
            assert sel['cc_resolution']['part_to_capsule'] == {}
            assert sel['cc_resolution']['open_means_candidates']
        else:
            assert sel['open_means'] is False
            assert sel['cc_resolution']['part_to_capsule']


def test_mimo_open_means_ranks_real_optimizations_and_excludes_irrelevant_ccs():
    """Open-means MiMo improve excludes telemetry-only, Muse NVFP4 converter, and IQ2_XXS CPU repack CCs."""
    doc = req.load(MIMO_CONTRACT)
    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)
    cc_res = sel['cc_resolution']

    assert sel['objective_kind'] == 'improve'
    assert sel['open_means'] is True
    assert sel['no_code_change'] is False
    assert cc_res['part_to_capsule'] == {}
    assert cc_res['gaps'] == []

    cand_ids = [c['capsule'] for c in cc_res['open_means_candidates']]
    assert cand_ids
    assert all(not cid.startswith('observability.') for cid in cand_ids), cand_ids
    assert 'weights.build_muse_nvfp4_reader' not in cand_ids
    assert 'weights.build_expert_scale_wiring' not in cand_ids
    assert 'weights.build_weight_pack_compiler' not in cand_ids
    assert 'backend.build_cpu_weight_repack' not in cand_ids
    # Spark-native memory/MoE optimization builders are offered
    assert 'memory.build_prefix_state_cache' in cand_ids
    assert 'engine.build_host_expert_store' in cand_ids


def test_nvfp4_named_open_means_improve_still_excludes_muse_nvfp4_reader():
    """Mentioning 'NVFP4' in an open-means improve request must not pull in the Muse safetensors converter."""
    doc = copy.deepcopy(req.load(MIMO_CONTRACT))
    doc['contract']['id'] = 'muse-nvfp4-open-improve'
    doc['objective']['request'] = 'Improve Muse Spark Open NVFP4 TTFT and decode rate on one DGX Spark'
    doc['subject']['model']['name'] = 'Muse Spark Open NVFP4'

    sel = plan_select.context(doc, plan_catalog.load())
    cand_ids = [c['capsule'] for c in sel['cc_resolution']['open_means_candidates']]
    assert cand_ids
    assert 'weights.build_muse_nvfp4_reader' not in cand_ids
    assert 'weights.build_expert_scale_wiring' not in cand_ids
    assert 'backend.build_cpu_weight_repack' not in cand_ids
    assert all(not cid.startswith('observability.') for cid in cand_ids)


def test_open_means_improve_rejects_observability_only_ir():
    """Plan IR validation rejects observability-only selection on an `improve` contract."""
    doc = req.load(MIMO_CONTRACT)
    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)

    obs_only_ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [
            {'capsule': 'observability.build_runtime_event_recorder', 'why': 'measure only'}
        ],
        'preflight': [
            {'unit': 'event_recorder', 'add': False, 'why': 'host-portable'}
        ],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp.', 'depends_on': [], 'capsules': ['factory.engine_inspector']},
            {'id': 'integrate_obs', 'kind': 'integrate', 'objective': 'Add recorder.', 'depends_on': ['inspect_engine'], 'capsules': ['observability.build_runtime_event_recorder']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate.', 'depends_on': ['integrate_obs'], 'capsules': ['factory.builder']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver to lab.', 'depends_on': ['build_candidate'], 'capsules': ['factory.lab_manager']},
        ],
    }
    probs = plan_ir.problems(obs_only_ir, sel, catalog=cat)
    assert any('observability' in p.lower() for p in probs), probs


def test_mimo_open_means_end_to_end_synthesis_tlc_and_live_scheduler_handoff(tmp_path: Path):
    """Decoupled open-means MiMo Plan IR compiles, proves 2-pass TLC, and passes live Scheduler handoff."""
    tla_check.tools()
    doc = req.load(MIMO_CONTRACT)

    mimo_ir = {
        'format': 'factory.plan-ir/1',
        'merge': {'option': 'M1', 'why': 'Merge independent prefix state cache and host expert store diffs cleanly.'},
        'steps': [
            {
                'id': 'inspect_engine',
                'kind': 'inspect',
                'objective': 'Inspect stock llama.cpp at pinned revision 9048bad8 for prefix cache and MoE host expert store hooks.',
                'depends_on': [],
            },
            {
                'id': 'integrate_prefix_cache',
                'kind': 'integrate',
                'parts': ['prefix-reuse'],
                'objective': 'Integrate reuse-aware prefix state cache admission and eviction behind a default-off gate.',
                'depends_on': ['inspect_engine'],
            },
            {
                'id': 'integrate_host_expert_store',
                'kind': 'integrate',
                'parts': ['expert-source'],
                'objective': 'Integrate budgeted host-RAM expert store for oversubscribed MXFP4 MoE experts behind a default-off gate.',
                'depends_on': ['inspect_engine'],
            },
            {
                'id': 'combine',
                'kind': 'merge',
                'objective': 'Merge prefix state cache and host expert store diffs into one unified candidate patch.',
                'depends_on': ['integrate_prefix_cache', 'integrate_host_expert_store'],
            },
            {
                'id': 'build_candidate',
                'kind': 'build',
                'objective': 'Build the single DGX Spark candidate binary from pinned revision plus combined diff.',
                'depends_on': ['combine'],
            },
            {
                'id': 'deliver',
                'kind': 'deliver',
                'objective': 'Deliver verified MiMo MXFP4 optimization candidate to the lab manager for TTFT and decode evaluation.',
                'depends_on': ['build_candidate'],
            },
        ],
    }

    async def invoke_standin(_prompt: str, _system: str) -> dict:
        return {'text': json.dumps(mimo_ir), 'identity': 'standin-mimo-planner'}

    plan_dir = tmp_path / 'plan-mimo'
    status = asyncio.run(ai_planner.synthesize(doc, plan_dir, invoke=invoke_standin))
    assert status['state'] == 'succeeded', status

    cc_res_art = json.loads((plan_dir / 'cc_resolution.json').read_text(encoding='utf-8'))
    selected_caps = [s['capsule'] for s in cc_res_art['selected_capsules']]
    assert 'memory.build_prefix_state_cache' in selected_caps
    assert 'engine.build_host_expert_store' in selected_caps
    assert all(not c.startswith('observability.') for c in selected_caps)

    graph_doc = json.loads((plan_dir / 'graph.json').read_text(encoding='utf-8'))
    assert graph_doc['verification']['static_checks']['passed'] is True
    assert graph_doc['verification']['tlc']['passed'] is True
    assert len(graph_doc['execution_model']['proven']) == 2

    sched_home = tmp_path / 'sched-mimo'
    ingested = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', sched_home, mode='live')
    assert ingested['task_id']
    assert ingested['run_id']
    assert ingested['mode'] == 'live'
    assert ingested['graph']['nodes']
    assert ingested['tlc_provenance']['tlc']['passed'] is True
