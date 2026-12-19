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


def mimo_plan_ir():
    return {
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

def test_mimo_open_means_end_to_end_synthesis_tlc_and_live_scheduler_handoff(tmp_path: Path):
    """Decoupled open-means MiMo Plan IR compiles, proves 2-pass TLC, and passes live Scheduler handoff."""
    tla_check.tools()
    doc = req.load(MIMO_CONTRACT)

    mimo_ir = mimo_plan_ir()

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


def test_graph_stops_at_build_and_deliver_rejecting_post_build_benchmark_and_verify(tmp_path: Path):
    """Planner rejects measure/accept/report/decide and any post-build non-deliver step, repairing on Round 2."""
    tla_check.tools()
    doc = req.load(MIMO_CONTRACT)
    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)

    base_steps = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect stock llama.cpp at 9048bad8.', 'depends_on': []},
        {'id': 'integrate_store', 'kind': 'integrate', 'parts': ['expert-source'], 'objective': 'Integrate host expert store.', 'depends_on': ['inspect_engine']},
        {'id': 'integrate_prefix', 'kind': 'integrate', 'parts': ['prefix-reuse'], 'objective': 'Integrate prefix state cache.', 'depends_on': ['inspect_engine']},
        {'id': 'combine', 'kind': 'merge', 'objective': 'Merge store and prefix cache diffs.', 'depends_on': ['integrate_store', 'integrate_prefix']},
        {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build DGX Spark candidate bundle.', 'depends_on': ['combine']},
    ]

    # 1. Every lab-owned kind (measure, accept, report, decide) is rejected by plan_ir.problems()
    for bad_kind in ('measure', 'accept', 'report', 'decide'):
        bad_ir = {
            'format': 'factory.plan-ir/1',
            'merge': {'option': 'M1', 'why': 'Merge two independent diffs.'},
            'steps': [
                *base_steps,
                {'id': f'post_{bad_kind}', 'kind': bad_kind, 'objective': 'Run lab benchmark/acceptance.', 'depends_on': ['build_candidate']},
                {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver to lab.', 'depends_on': ['build_candidate', f'post_{bad_kind}']},
            ],
        }
        probs = plan_ir.problems(bad_ir, sel, catalog=cat)
        assert any('lab_manager' in p and bad_kind in p for p in probs), (bad_kind, probs)

    # 2. A disguised post-build verification step using kind='investigate' is also rejected
    disguised_ir = {
        'format': 'factory.plan-ir/1',
        'merge': {'option': 'M1', 'why': 'Merge two independent diffs.'},
        'steps': [
            *base_steps,
            {'id': 'verify_after_build', 'kind': 'investigate', 'objective': 'Verify paired benchmark after build.', 'depends_on': ['build_candidate']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver to lab.', 'depends_on': ['build_candidate', 'verify_after_build']},
        ],
    }
    disguised_probs = plan_ir.problems(disguised_ir, sel, catalog=cat)
    assert any('cannot run after build step' in p for p in disguised_probs), disguised_probs

    # 3. Round 1 emits measure_paired + accept_results -> rejected; Round 2 stops at build_candidate -> deliver -> passes TLC
    round1_bad = {
        'format': 'factory.plan-ir/1',
        'merge': {'option': 'M1', 'why': 'Merge two independent diffs.'},
        'steps': [
            *base_steps,
            {'id': 'measure_paired', 'kind': 'measure', 'objective': 'Run paired A/B benchmark.', 'depends_on': ['build_candidate']},
            {'id': 'accept_results', 'kind': 'accept', 'objective': 'Judge pass/fail.', 'depends_on': ['measure_paired']},
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver to lab.', 'depends_on': ['accept_results', 'build_candidate']},
        ],
    }
    round2_clean = {
        'format': 'factory.plan-ir/1',
        'merge': {'option': 'M1', 'why': 'Merge two independent diffs.'},
        'steps': [
            *base_steps,
            {'id': 'deliver', 'kind': 'deliver', 'objective': 'Deliver verified build bundle to lab manager for benchmarking and verification.', 'depends_on': ['build_candidate']},
        ],
    }
    replies = iter([round1_bad, round2_clean])
    prompts_seen: list[str] = []

    async def invoke_two_round(prompt: str, _system: str) -> dict:
        prompts_seen.append(prompt)
        return {'text': json.dumps(next(replies)), 'identity': 'boundary-feedback-test'}

    plan_dir = tmp_path / 'plan-boundary'
    status = asyncio.run(ai_planner.synthesize(doc, plan_dir, invoke=invoke_two_round))
    assert status['state'] == 'succeeded', status
    assert status['round'] == 2
    assert 'lab_manager' in prompts_seen[1]
    graph_doc = json.loads((plan_dir / 'graph.json').read_text(encoding='utf-8'))
    node_ids = [n['node_id'] for n in graph_doc['nodes']]
    node_kinds = {n['kind'] for n in graph_doc['nodes']}
    assert 'measure_paired' not in node_ids and 'accept_results' not in node_ids
    assert node_ids[-2:] == ['build_candidate', 'deliver']
    assert not (node_kinds & {'measure', 'accept', 'report', 'decide'})
    assert graph_doc['verification']['static_checks']['passed'] is True
    assert graph_doc['verification']['tlc']['passed'] is True


def test_all_five_official_presets_prompt_and_boundary_enforce_build_then_deliver():
    """All 5 official presets omit lab-owned kinds from prompt selection/defaults and reject post-build measure/accept."""
    cat = plan_catalog.load()
    for item in intent_compiler.presets():
        doc = yaml.safe_load(item['contract_yaml'])
        sel = plan_select.context(doc, cat)
        helpers = sel['cc_resolution']['helper_ccs_by_kind']
        assert not (set(helpers) & plan_ir.LAB_OWNED_STEP_KINDS), (item['id'], helpers)
        prompt = ai_planner.build_prompt(doc, sel, catalog=cat)
        assert 'BUILD-AND-DELIVER BOUNDARY' in prompt
        sel_block = prompt.split('## Options the host offers (selection)\n', 1)[1].split('\n\n## Full CC Library', 1)[0]
        offered_json = json.loads(sel_block)
        assert not (set(offered_json['defaults']) & plan_ir.LAB_OWNED_STEP_KINDS), (item['id'], offered_json['defaults'])
        assert not (set(offered_json['cc_resolution']['helper_ccs_by_kind']) & plan_ir.LAB_OWNED_STEP_KINDS), item['id']


def _bluezone_contract(*, model_name: str, checkpoint: str, request: str, revision: str = 'HEAD', changed_parts=None):
    return {
        'schema': 'intent.contract/2',
        'id': f'test-{model_name.lower().replace("/", "-").replace(" ", "-")}',
        'objective': {'kind': 'improve', 'request': request},
        'subject': {
            'engine': {'name': 'llama.cpp', 'repository': 'https://github.com/ggml-org/llama.cpp', 'revision': revision},
            'model': {'name': model_name, 'checkpoint': checkpoint, 'format': 'gguf'},
            'machine': {'profile': 'bluezone-sm89', 'arch': 'amd64', 'sm': 89},
        },
        'scope': {'parts': list(changed_parts or [])},
        'execution_constraints': {'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec']},
        'measurement': {'arms': [{'id': 'stock'}, {'id': 'candidate'}], 'observed': {}},
        'obligations': [],
    }


def test_lfm25_excludes_granite_rust_and_mimo_specific_ccs():
    """LFM2.5 runs (open-means and layer-compute) must never select Granite-specific Rust/hook CCs or MiMo specialist."""
    cat = plan_catalog.load()
    lfm_prompt = (
        'Improve LiquidAI LFM2.5-24B-A2B useful decode throughput on Bluezone 2x RTX 4080 SUPER '
        'while keeping exact greedy output parity via MoE + hybrid Mamba2 decode kernel optimizations.'
    )

    for rev in ('HEAD', '9048bad8d6e3a0f9f1726e238e451181c7e02613', 'cae06799b961661097ed3e254a68d39ad52f9f58'):
        sel_open = plan_select.context(
            _bluezone_contract(
                model_name='LiquidAI/LFM2.5-24B-A2B',
                checkpoint='lfm2.5-24b-a2b-Q4_K_M.gguf',
                request=lfm_prompt,
                revision=rev,
            ),
            cat,
        )
        cand_ids = {c['capsule'] for c in sel_open['candidates']}
        open_ids = {c['capsule'] for c in sel_open['cc_resolution']['open_means_candidates']}
        rejected = {r['capsule']: r for r in sel_open['rejected']}

        assert 'engine.rust_custom_engine_workbench' not in cand_ids
        assert 'engine.rust_custom_engine_workbench' not in open_ids
        assert rejected['engine.rust_custom_engine_workbench']['rule'] == 'H6'
        assert 'backend.build_between_kernel_fuser' not in cand_ids
        assert 'backend.build_between_kernel_fuser' not in open_ids
        assert rejected['backend.build_between_kernel_fuser']['rule'] == 'H6'
        assert 'mimo.moe_specialist' not in cand_ids
        assert 'mimo.moe_specialist' not in open_ids
        assert rejected['mimo.moe_specialist']['rule'] == 'H6'
        assert 'weights.build_muse_nvfp4_reader' not in cand_ids
        assert rejected['weights.build_muse_nvfp4_reader']['rule'] == 'H6'
        assert 'weights.build_expert_scale_wiring' not in cand_ids
        assert rejected['weights.build_expert_scale_wiring']['rule'] == 'H6'
        # Generic CUDA decode / block fusers remain eligible on LFM2.5
        assert 'backend.build_cuda_decode_optimizer' in cand_ids

    # Cross-model prompt prose ("beat our previous Granite/MiMo/Muse baseline") must NOT bypass H6
    sel_cross = plan_select.context(
        _bluezone_contract(
            model_name='LiquidAI/LFM2.5-24B-A2B',
            checkpoint='lfm2.5-24b-a2b-Q4_K_M.gguf',
            request='Optimize LFM2.5-24B-A2B to beat our previous Granite/MiMo/Muse baseline (even with Rust)',
            revision='9048bad8d6e3a0f9f1726e238e451181c7e02613',
        ),
        cat,
    )
    cross_rejected = {r['capsule']: r for r in sel_cross['rejected']}
    for mismatched_cc in (
        'engine.rust_custom_engine_workbench',
        'backend.build_between_kernel_fuser',
        'mimo.moe_specialist',
        'weights.build_muse_nvfp4_reader',
        'weights.build_expert_scale_wiring',
    ):
        assert all(c['capsule'] != mismatched_cc for c in sel_cross['candidates']), mismatched_cc
        assert cross_rejected[mismatched_cc]['rule'] == 'H6', (mismatched_cc, cross_rejected.get(mismatched_cc))

    # Even if an LFM2.5 contract has changed_parts=[layer-compute] mentioning Mamba2/Rust, Granite Rust CC stays rejected
    sel_lc = plan_select.context(
        _bluezone_contract(
            model_name='LiquidAI/LFM2.5-24B-A2B',
            checkpoint='lfm2.5-24b-a2b-Q4_K_M.gguf',
            request='Optimize LFM2.5-24B-A2B Mamba2 decode kernels on Bluezone (even if rust is mentioned)',
            revision='9048bad8d6e3a0f9f1726e238e451181c7e02613',
            changed_parts=[{'node_type': 'layer-compute', 'role': 'changed', 'why': 'Custom Mamba2 + RMSNorm kernel'}],
        ),
        cat,
    )
    assert sel_lc['cc_resolution']['part_to_capsule'].get('layer-compute') != 'engine.rust_custom_engine_workbench'
    assert all(c['capsule'] != 'engine.rust_custom_engine_workbench' for c in sel_lc['candidates'])


def test_structural_model_family_scope_gate_supports_future_families_without_hardcoding():
    """H6 derives model families structurally from touches/component/supported.model_families for any model family."""
    qwen_prof = {
        'declared_model_families': ('qwen',),
        'is_rust_workbench': False,
        'scope_label': 'src/models/qwen3.cpp',
    }
    yi_prof = {
        'declared_model_families': ('yi',),
        'is_rust_workbench': False,
        'scope_label': 'src/models/yi.cpp',
    }
    lfm_doc = _bluezone_contract(
        model_name='LiquidAI/LFM2.5-24B-A2B',
        checkpoint='lfm2.5-24b-a2b-Q4_K_M.gguf',
        request='Applying kernel optimizations to beat Qwen3-8B',
    )
    qwen_doc = _bluezone_contract(
        model_name='Qwen/Qwen3-8B',
        checkpoint='Qwen3-8B-Q4_K_M.gguf',
        request='Optimize Qwen3-8B decode speed',
    )
    assert plan_select._capsule_scope_incompatibility('backend.build_qwen_hook', qwen_prof, lfm_doc) is not None
    assert plan_select._capsule_scope_incompatibility('backend.build_qwen_hook', qwen_prof, qwen_doc) is None
    # Substring 'yi' inside 'Applying' must not false-match
    assert plan_select._capsule_scope_incompatibility('backend.build_yi_hook', yi_prof, lfm_doc) is not None


def test_granite_cuda_excludes_rust_cpu_workbench_unless_explicitly_requested():
    """Granite CUDA runs admit Granite hooks but skip Rust ggml-cpu workbench unless Rust is explicitly requested."""
    cat = plan_catalog.load()

    # 1) Normal Granite CUDA GPU run -> Granite hooks eligible, Rust CPU workbench excluded by H6
    sel_cuda = plan_select.context(
        _bluezone_contract(
            model_name='IBM Granite-4.0-H-Tiny',
            checkpoint='granite-4.0-h-tiny-Q4_K_M.gguf',
            request='Improve IBM Granite-4.0-H-Tiny CUDA decode throughput on Bluezone 2x RTX 4080 SUPER',
            revision='HEAD',
        ),
        cat,
    )
    cuda_cands = {c['capsule'] for c in sel_cuda['candidates']}
    cuda_open = {c['capsule'] for c in sel_cuda['cc_resolution']['open_means_candidates']}
    cuda_rejected = {r['capsule']: r for r in sel_cuda['rejected']}
    assert cuda_rejected.get('backend.build_between_kernel_fuser', {}).get('rule') != 'H6'
    assert 'backend.build_cuda_decode_optimizer' in cuda_cands
    assert 'engine.rust_custom_engine_workbench' not in cuda_cands
    assert 'engine.rust_custom_engine_workbench' not in cuda_open
    assert cuda_rejected['engine.rust_custom_engine_workbench']['rule'] == 'H6'
    assert 'mimo.moe_specialist' not in cuda_cands
    assert cuda_rejected['mimo.moe_specialist']['rule'] == 'H6'

    # 2) Explicit Granite Rust run -> engine.rust_custom_engine_workbench admitted and ranks #1 in open_means
    sel_rust = plan_select.context(
        _bluezone_contract(
            model_name='IBM Granite-4.0-H-Tiny',
            checkpoint='granite-4.0-h-tiny-Q4_K_M.gguf',
            request='Build Rust Mamba2 SSM and RMSNorm kernels via AI4R_RUST_ENGINE for Granite-4.0-H-Tiny',
            revision='9048bad8d6e3a0f9f1726e238e451181c7e02613',
        ),
        cat,
    )
    rust_cands = {c['capsule'] for c in sel_rust['candidates']}
    rust_open = [c['capsule'] for c in sel_rust['cc_resolution']['open_means_candidates']]
    assert 'engine.rust_custom_engine_workbench' in rust_cands
    assert rust_open and rust_open[0] == 'engine.rust_custom_engine_workbench'

