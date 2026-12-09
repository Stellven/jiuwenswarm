"""End-to-end Planner projection, grounding replay, and campaign tests for Issue #133.

Covers:
1. Run 1 (#133 / #146 / #143): Actual Software Factory contract with Toronto Uniform IQ2_XS
   pack shard digests, pinned llama.cpp 9048bad8, physical DGX Spark target, delivery.mode=
   source_only (min/max=1), 3 required sequential source-writing CC builders (each later builder
   consuming the preceding accepted diff output), 1 skipped optional missing CC, proposed stock
   report reference & shared-stock policy, explicit stock/candidate arms, candidate-specific
   outputs, real 2-pass TLC, and Scheduler handoff with matching contract digest.
2. #146 / #134 / #138 Grounding Replay & Typed Refusals: Muse misbinding, MiMo-V2-Pro misbinding,
   quantization mismatch, digest mismatch, unresolved compiler disposition/grounding, missing
   required fields, invalid delivery specs, missing required CC builder, and post-admission
   Scheduler rejection routing.
3. Run 2 (#160): Follow-up provenance with accepted Run 1 source as shared parent -> 2 independent
   source lanes (Option B worktree locks) + 2 terminal source deliveries, preserving distinct
   stock / parent / treatment identities, plus typed refusals on missing/contradictory parent.
4. Run 3 (#161): Three distinct staged model pack routes (headroom-gate-up-mxfp4, bpw25,
   headroom-down-iq3) reusing the pinned Run 2 winning engine identity with ZERO source-writing
   nodes, keeping the Uniform IQ2_XS reference separate, plus typed refusals on pack conflicts.
5. Offline Four-Lane Fan-Out Regression (#133 / #146 / #81): Four independent source-only lanes
   kept as a separate offline fan-out regression under Option B worktree locks and real 2-pass TLC.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import (
    ai_planner,
    node_contract,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    requirements as req,
    scheduler_handoff,
    tla_check,
    tla_graph,
)

STOCK_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
RUN1_COMMIT = '1111111111111111111111111111111111111111'
RUN2_COMMIT = '2222222222222222222222222222222222222222'
IQ2_XS_SHARD_1_SHA = 'a' * 64
IQ2_XS_SHARD_2_SHA = 'b' * 64
IQ2_XS_MANIFEST_SHA = 'c' * 64
GATE_UP_MANIFEST_SHA = 'd' * 64
BPW25_MANIFEST_SHA = 'e' * 64
DOWN_IQ3_MANIFEST_SHA = 'f' * 64


def _tlc_ready() -> bool:
    try:
        tla_check.tools()
        return True
    except tla_check.TlaUnavailable:
        return False


needs_tlc = pytest.mark.skipif(not _tlc_ready(), reason='TLC unavailable (Java 11+ and tla2tools.jar required)')


def _base_machine(*, physical_target: str = 'tpc-spark-001') -> dict:
    return {
        'name': 'NVIDIA DGX Spark',
        'physical_target': physical_target,
        'hardware': 'hw/dgx-spark',
        'environment': 'env/dgx-spark-measured-20261119',
        'platform': {
            'arch': 'arm64',
            'gpu': 'NVIDIA GB10 (Blackwell)',
            'cuda': '13.0',
            'sm': '121',
            'unified_memory': True,
            'allocatable_pools': [{'pool': 'mem0', 'kind': 'unified_ram', 'value': 127.25, 'unit': 'GB'}],
        },
    }


def _run1_iq2_xs_contract(*, include_optional_gap: bool = True) -> dict:
    parts = [
        {
            'node_type': 'prefix-reuse',
            'role': 'changed',
            'why': 'Report how many prompt tokens were reused on each request with default-on and independent opt-out.',
            'change': {'form_added': 'prefix state cache token reuse reporting'},
        },
        {
            'node_type': 'expert-cache',
            'role': 'changed',
            'why': 'Fill the GPU expert cache for eligible MoE weights to reduce repeated weight loading.',
            'change': {'form_added': 'expert weight cache in host/GPU memory'},
        },
        {
            'node_type': 'cuda-decode',
            'role': 'changed',
            'why': 'Add a faster IQ2_XS CUDA decode path for small batches on Spark.',
            'change': {'form_added': 'quantized matmul kernel for IQ2_XS CUDA decode'},
        },
    ]
    changes = [
        {'part': 'prefix-reuse', 'form_added': 'prefix state cache token reuse reporting'},
        {'part': 'expert-cache', 'form_added': 'expert weight cache in host/GPU memory'},
        {'part': 'cuda-decode', 'form_added': 'quantized matmul kernel for IQ2_XS CUDA decode'},
    ]
    if include_optional_gap:
        parts.append({
            'node_type': 'optional-quantum-profiler',
            'role': 'changed',
            'optional': True,
            'why': 'Optional extra trace profiler if available in the CC catalog.',
            'change': {'form_added': 'optional quantum profiler hook'},
        })
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': 'mimo-run1-iq2xs-source-lane', 'version': 1, 'state': 'resolved'},
        'basis': {
            'written_by': {'agent': 'intent-compiler', 'assembler': 'intent_compile.py (v5.2)'},
        },
        'delivery': {
            'mode': 'source_only',
            'min_deliveries': 1,
            'max_deliveries': 1,
            'distinct': True,
        },
        'objective': {
            'kind': 'change',
            'request': (
                'For MiMo-V2.6-Flash-MOPD Uniform IQ2_XS on DGX Spark, start from stock llama.cpp '
                '9048bad8 with the same weights. Add three features to one combined source candidate '
                '(prefix token reuse reporting, GPU expert cache fill, faster IQ2_XS CUDA decode), '
                'enable all three by default when applicable with a separate opt-out for each.'
            ),
            'in_target_terms': {'changes': changes},
            'features': [
                {'name': 'prefix_token_reuse_reporting', 'default_on': True, 'opt_out': '--no-prefix-reuse-report'},
                {'name': 'gpu_expert_cache_fill', 'default_on': True, 'opt_out': '--no-expert-cache-fill'},
                {'name': 'iq2_xs_cuda_decode', 'default_on': True, 'opt_out': '--no-iq2-xs-cuda-decode'},
            ],
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': STOCK_REV,
                'stock_revision': STOCK_REV,
                'description_status': 'described at pinned revision (9048bad8)',
            },
            'model': {
                'name': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS',
                'description': 'model/mimo-v2.6-flash-mopd-uniform-iq2_xs',
                'pack_id': 'mimo-v2.6-flash-mopd-uniform-iq2_xs',
                'quant': 'Uniform IQ2_XS',
                'pack_manifest_sha256': IQ2_XS_MANIFEST_SHA,
                'checkpoint': {
                    'value': 'mimo-v2.6-flash-mopd-uniform-iq2_xs',
                    'pack_id': 'mimo-v2.6-flash-mopd-uniform-iq2_xs',
                    'quant': 'IQ2_XS',
                },
                'files': [
                    {'name': 'mimo-v2.6-flash-mopd-iq2_xs-00001-of-00002.gguf', 'size': 47000000000, 'sha256': IQ2_XS_SHARD_1_SHA},
                    {'name': 'mimo-v2.6-flash-mopd-iq2_xs-00002-of-00002.gguf', 'size': 47040000000, 'sha256': IQ2_XS_SHARD_2_SHA},
                ],
            },
            'machine': _base_machine(physical_target='tpc-spark-001'),
        },
        'scope': {'means': 'named', 'parts': parts},
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Implement all three requested features sequentially on one combined source candidate with default-on and independent opt-outs.',
                'deliverable': {'kind': 'source_change'},
                'arms': ['candidate'],
            },
            {
                'id': 'O2',
                'form': 'invariant',
                'level': 'bit_exact',
                'statement': 'Greedy output matches matched stock llama.cpp on fixed multi-turn prompts and opt-outs disable each feature independently.',
                'arms': ['stock', 'candidate'],
            },
            {
                'id': 'O3',
                'form': 'report',
                'statement': 'Report prompt tokens reused, feature activation, warm decode speed, and fresh/reused-prefix TTFT.',
                'arms': ['stock', 'candidate'],
            },
        ],
        'measurement': {
            'workload': {
                'definition': 'Single-user multi-turn session on tpc-spark-001 with fresh request and prefix-reusing follow-up, greedy decoding, 108 GiB cgroup cap.',
            },
            'arms': [
                {'id': 'stock', 'role': 'stock', 'is': 'Unmodified stock llama.cpp 9048bad8 with Uniform IQ2_XS weights.'},
                {'id': 'candidate', 'role': 'candidate', 'from': 'stock', 'is': 'Combined Run 1 source candidate with all three features enabled by default and independent opt-outs.'},
            ],
            'held_equal': ['Identical Uniform IQ2_XS shard digests on tpc-spark-001.', 'Greedy decoding, seed 1234, 108 GiB cgroup cap.'],
            'observed': {
                'c-ttft': {'quantity': 'ttft', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'ms'},
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'polarity': 'higher_is_better', 'unit': 'tok/s'},
            },
            'stock_report_ref': {
                'report_id': 'labreq-b8f7defe8bf3b86e776e7dce',
                'digest': '1' * 64,
                'arm': 'stock',
            },
            'shared_stock_policy': {
                'mode': 'reuse_compatible_or_measure_once',
                'reuse_compatible': True,
                'measure_once_on_miss': True,
                'owner': 'lab_manager',
            },
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
            'budget': {'max_turns': 300, 'wall_clock_s': 21600},
        },
    }


def _run1_sequential_lane_ir() -> dict:
    return {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {
                'id': 'inspect_engine',
                'kind': 'inspect',
                'objective': 'Inspect pinned stock llama.cpp 9048bad8 and verified Uniform IQ2_XS pack anchors.',
                'depends_on': [],
            },
            {
                'id': 'integrate_prefix_reuse',
                'kind': 'integrate',
                'parts': ['prefix-reuse'],
                'objective': 'Add default-on prompt token reuse reporting with independent opt-out.',
                'depends_on': ['inspect_engine'],
            },
            {
                'id': 'integrate_expert_cache',
                'kind': 'integrate',
                'parts': ['expert-cache'],
                'objective': 'Stack GPU expert cache fill on top of accepted prefix-reuse source output.',
                'depends_on': ['integrate_prefix_reuse'],
            },
            {
                'id': 'integrate_iq2_cuda_decode',
                'kind': 'integrate',
                'parts': ['cuda-decode'],
                'objective': 'Stack faster IQ2_XS CUDA decode path on top of accepted expert-cache source output.',
                'depends_on': ['integrate_expert_cache'],
            },
            {
                'id': 'deliver_mimo_run1',
                'kind': 'deliver',
                'arm': 'candidate',
                'candidate_id': 'mimo_run1_combined',
                'objective': 'Deliver combined Run 1 source candidate directly to Lab Manager for Spark build and verification.',
                'depends_on': ['integrate_iq2_cuda_decode'],
                'outputs': [{'name': 'lab_request_run1', 'kind': 'lab_request'}],
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1. Run 1 (#133 + #146 + #143): One sequential source lane with 3 CC builders
# ---------------------------------------------------------------------------


@needs_tlc
def test_run1_sequential_three_cc_source_lane_and_acceptance_replay(tmp_path):
    contract_doc = _run1_iq2_xs_contract(include_optional_gap=True)
    raw_yaml = req.dump_yaml(contract_doc)
    raw_digest = hashlib.sha256(raw_yaml.encode('utf-8')).hexdigest()

    cat = plan_catalog.load()
    sel = plan_select.context(contract_doc, cat)
    p2c = sel['cc_resolution']['part_to_capsule']
    assert p2c['prefix-reuse'] == 'memory.build_prefix_state_cache'
    assert p2c['expert-cache'] == 'engine.build_expert_weight_cache'
    assert p2c['cuda-decode'] == 'backend.build_quantized_matmul_kernel'
    assert sel['missing_capabilities'] == []
    assert [g['part'] for g in sel['optional_missing_capabilities']] == ['optional-quantum-profiler']

    ir = _run1_sequential_lane_ir()
    assert plan_ir.problems(ir, sel, catalog=cat) == []

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-run1-lane'}

    run_dir = tmp_path / 'plan-run1-mimo'
    status = asyncio.run(
        ai_planner.synthesize(
            contract_doc,
            run_dir,
            invoke=fake_invoke,
            expected_contract_digest=raw_digest,
            raw_contract_yaml=raw_yaml,
        )
    )
    assert status['state'] == 'succeeded', status
    assert status['handoff_state'] == 'ready'
    assert status['contract_digest'] == raw_digest
    assert status['graph_id'] == 'plan-run1-mimo'
    assert status['delivery_mode'] == 'source_only'

    # Inspect admitted ir.json, handoff.json, contract.json, graph.json, task.json
    ir_disk = json.loads((run_dir / 'ir.json').read_text(encoding='utf-8'))
    handoff_disk = json.loads((run_dir / 'handoff.json').read_text(encoding='utf-8'))
    contract_disk = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
    graph_disk = json.loads((run_dir / 'graph.json').read_text(encoding='utf-8'))
    task_disk = json.loads((run_dir / 'task.json').read_text(encoding='utf-8'))

    # Enriched admitted IR stays valid under plan_ir.problems
    assert plan_ir.problems(ir_disk, sel, catalog=cat) == []

    # Contract digest, graph ID, producer/consumer versions, delivery mode, stock policy survive
    assert ir_disk['contract']['digest'] == raw_digest
    assert ir_disk['contract']['schema'] == 'intent.contract/2'
    assert ir_disk['contract']['version'] == 1
    assert ir_disk['graph_id'] == 'plan-run1-mimo'
    assert ir_disk['delivery_mode'] == 'source_only'
    assert ir_disk['stock_report_ref']['report_id'] == 'labreq-b8f7defe8bf3b86e776e7dce'
    assert ir_disk['shared_stock_policy']['owner'] == 'lab_manager'
    assert ir_disk['shared_stock_policy']['reuse_compatible'] is True
    assert ir_disk['provenance']['model_pack']['pack_id'] == 'mimo-v2.6-flash-mopd-uniform-iq2_xs'
    assert len(ir_disk['provenance']['model_pack']['files']) == 2
    assert ir_disk['provenance']['target']['physical_target'] == 'tpc-spark-001'
    assert len(ir_disk['cc_bindings']['required']) == 3
    assert [g['part'] for g in ir_disk['cc_bindings']['optional_skipped']] == ['optional-quantum-profiler']

    # Real verified shard digests survived into factory.contract/2 (not collapsed to placeholder sha256: None!)
    model_files = contract_disk['subject']['model']['files']
    assert [f['sha256'] for f in model_files] == [IQ2_XS_SHARD_1_SHA, IQ2_XS_SHARD_2_SHA]
    assert contract_disk['subject']['model']['digest_status'] == 'verified'
    assert contract_disk['target']['requires']['physical_target'] == 'tpc-spark-001'
    assert contract_disk['correctness']['equivalence'] == 'bit_exact_tokens'
    assert contract_disk['extensions']['factory.comparison-policy']['stock_report_ref']['report_id'] == 'labreq-b8f7defe8bf3b86e776e7dce'
    assert task_disk['constraints']['lab_delivery'] == 'custody'
    assert task_disk['operator_labels']['source_contract_digest'] == raw_digest
    assert task_disk['operator_labels']['physical_target'] == 'tpc-spark-001'

    # Sequential source-builder chaining: each later builder consumes the preceding accepted diff output
    nc_doc = node_contract.from_contract(contract_disk)
    by_id = {n['node_id']: n for n in nc_doc['nodes']}
    assert set(by_id) == {
        'inspect_engine',
        'integrate_prefix_reuse',
        'integrate_expert_cache',
        'integrate_iq2_cuda_decode',
        'deliver_mimo_run1',
    }
    assert {i['from'] for i in by_id['integrate_prefix_reuse']['inputs']} == {'inspect_engine.engine_map'}
    assert 'integrate_prefix_reuse.change' in {i['from'] for i in by_id['integrate_expert_cache']['inputs']}
    assert 'integrate_expert_cache.change' in {i['from'] for i in by_id['integrate_iq2_cuda_decode']['inputs']}
    assert by_id['integrate_prefix_reuse']['ccs'][0]['cc'] == 'memory.build_prefix_state_cache'
    assert by_id['integrate_expert_cache']['ccs'][0]['cc'] == 'engine.build_expert_weight_cache'
    assert by_id['integrate_iq2_cuda_decode']['ccs'][0]['cc'] == 'backend.build_quantized_matmul_kernel'
    assert by_id['deliver_mimo_run1']['hands_to'] == 'lab_manager'
    assert by_id['deliver_mimo_run1']['outputs'][0]['name'] == 'lab_request_run1'
    assert 'integrate_iq2_cuda_decode.change' in {i['from'] for i in by_id['deliver_mimo_run1']['inputs']}
    assert 'inspect_engine.engine_map' in {i['from'] for i in by_id['deliver_mimo_run1']['inputs']}

    # Delivery route carries explicit candidate/stock arms, 3 sequential source builders, and candidate output
    assert len(handoff_disk['delivery_routes']) == 1
    route = handoff_disk['delivery_routes'][0]
    assert route['deliver_node_id'] == 'deliver_mimo_run1'
    assert route['arm'] == 'candidate'
    assert route['stock_arm'] == 'stock'
    assert route['delivery_mode'] == 'source_only'
    assert route['pack_id'] == 'mimo-v2.6-flash-mopd-uniform-iq2_xs'
    assert route['outputs'][0]['name'] == 'lab_request_run1'
    assert [b['node_id'] for b in route['source_builders']] == [
        'integrate_prefix_reuse',
        'integrate_expert_cache',
        'integrate_iq2_cuda_decode',
    ]

    # TLC proof & Scheduler handoff preserve contract digest & graph ID
    assert graph_disk['execution_model']['delivers'] == ['deliver_mimo_run1']
    assert graph_disk['contract_digest'] == raw_digest
    sched = scheduler_handoff.ingest_graph_for_scheduler(run_dir / 'graph.json', tmp_path / 'sched_home', mode='rehearse')
    assert sched['source_contract_digest'] == raw_digest
    assert sched['graph_id'] == 'plan-run1-mimo'
    assert sched['delivery_mode'] == 'source_only'
    assert (tmp_path / 'sched_home' / 'planner_handoff' / 'handoff.json').is_file()
    assert (tmp_path / 'sched_home' / 'planner_handoff' / 'ir.json').is_file()


# ---------------------------------------------------------------------------
# 2. #146 / #134 / #138 Grounding Replay & Typed Refusals
# ---------------------------------------------------------------------------


def test_grounding_replay_refuses_muse_and_pro_misbindings_and_mismatches(tmp_path):
    async def fail_if_called(_prompt, _system):
        raise AssertionError('Model invoke must never run when contract admission refuses')

    # Case A: Explicit MiMo request + Muse NVFP4 checkpoint pin -> typed refusal to #134
    muse_misbound = _run1_iq2_xs_contract(include_optional_gap=False)
    muse_misbound['subject']['model']['checkpoint'] = {'value': 'Muse-Spark-Open-816B-A42B-NVFP4'}
    muse_misbound['subject']['model']['description'] = 'model/muse-spark-open'
    st_muse = asyncio.run(ai_planner.synthesize(muse_misbound, tmp_path / 'refuse_muse', invoke=fail_if_called))
    assert st_muse['state'] == 'rejected'
    assert st_muse['handoff_state'] == 'blocked'
    assert st_muse['next_owner'] == 'intent_compiler'
    assert st_muse['next_issue'] == '#134'
    assert any(r['code'] == 'model_binding_conflict' and r['field'] == 'subject.model.checkpoint' for r in st_muse['refusal']['reasons'])
    assert not (tmp_path / 'refuse_muse' / 'graph.json').exists()
    assert (tmp_path / 'refuse_muse' / 'refusal.json').is_file()
    assert (tmp_path / 'refuse_muse' / 'handoff.json').is_file()

    # Case B: Explicit MiMo Flash-MOPD request + MiMo-V2-Pro pin -> typed refusal
    pro_misbound = _run1_iq2_xs_contract(include_optional_gap=False)
    pro_misbound['subject']['model']['name'] = 'MiMo-V2-Pro IQ2_XS'
    pro_misbound['subject']['model']['checkpoint'] = {'value': 'ggml-org/MiMo-V2-Pro-GGUF'}
    st_pro = asyncio.run(ai_planner.synthesize(pro_misbound, tmp_path / 'refuse_pro', invoke=fail_if_called))
    assert st_pro['state'] == 'rejected'
    assert any(r['code'] == 'model_binding_conflict' for r in st_pro['refusal']['reasons'])

    # Case C: Explicit Uniform IQ2_XS request + MXFP4 quant pin -> quantization conflict refusal
    quant_misbound = _run1_iq2_xs_contract(include_optional_gap=False)
    quant_misbound['subject']['model']['quant'] = 'MXFP4'
    quant_misbound['subject']['model']['files'] = [{'name': 'mimo-mxfp4-00001.gguf', 'size': 100, 'sha256': 'a' * 64}]
    st_quant = asyncio.run(ai_planner.synthesize(quant_misbound, tmp_path / 'refuse_quant', invoke=fail_if_called))
    assert st_quant['state'] == 'rejected'
    assert any(r['code'] == 'quantization_binding_conflict' for r in st_quant['refusal']['reasons'])

    # Case D: Contract digest mismatch at handoff -> typed refusal citing contract.digest
    valid_doc = _run1_iq2_xs_contract(include_optional_gap=False)
    raw_yaml = req.dump_yaml(valid_doc)
    st_dig = asyncio.run(
        ai_planner.synthesize(
            valid_doc,
            tmp_path / 'refuse_digest',
            invoke=fail_if_called,
            expected_contract_digest='0' * 64,
            raw_contract_yaml=raw_yaml,
        )
    )
    assert st_dig['state'] == 'rejected'
    assert any(r['code'] == 'digest_mismatch' and r['field'] == 'contract.digest' for r in st_dig['refusal']['reasons'])

    # Case E: Unresolved compiler disposition & unresolved open.undecided model binding
    unresolved_doc = _run1_iq2_xs_contract(include_optional_gap=False)
    unresolved_doc['contract']['disposition'] = 'clarification_required'
    unresolved_doc['open'] = {'undecided': [{'id': 'U-model', 'about': ['subject.model.pack']}]}
    adm = ai_planner.admit_contract(unresolved_doc)
    assert adm['admitted'] is False
    codes = {r['code'] for r in adm['reasons']}
    assert {'unresolved_disposition', 'unresolved_grounding_binding'} <= codes

    # Case E2 (#146 live E2E regression): deferred Spark build/evaluation open.undecided items
    # MUST NOT trigger unresolved_grounding_binding when model, pack, target, and revision are pinned
    deferred_eval_doc = _run1_iq2_xs_contract(include_optional_gap=False)
    deferred_eval_doc['open'] = {
        'undecided': [
            {'id': 'U-spark-evaluation', 'in': 'the request', 'about': ['target build', 'Spark evaluation']},
            {'id': 'U-streaming', 'in': 'the target', 'about': ['interface.streaming']},
            {'id': 'U-target-measurement', 'in': 'the target', 'about': ['target measurement', 'model benchmark']},
        ],
    }
    adm_deferred = ai_planner.admit_contract(deferred_eval_doc)
    assert adm_deferred['admitted'] is True, adm_deferred

    # Genuine unresolved target/model/host/revision bindings MUST still be refused
    for bad_item in (
        {'id': 'U-target-binding', 'about': ['target binding']},
        {'id': 'U-spark-host', 'about': ['physical spark host']},
        {'id': 'U-revision', 'about': ['subject.engine.revision']},
        {'id': 'U-model-binding'},
    ):
        bad_undec = _run1_iq2_xs_contract(include_optional_gap=False)
        bad_undec['open'] = {'undecided': [bad_item]}
        adm_bad = ai_planner.admit_contract(bad_undec)
        assert adm_bad['admitted'] is False, bad_item
        assert any(r['code'] == 'unresolved_grounding_binding' for r in adm_bad['reasons']), bad_item

    # Case F: Missing required field (subject.engine.revision) -> precise refusal
    missing_rev = _run1_iq2_xs_contract(include_optional_gap=False)
    missing_rev['subject']['engine'].pop('revision', None)
    adm_missing = ai_planner.admit_contract(missing_rev)
    assert adm_missing['admitted'] is False
    assert any(r['code'] == 'missing_required_field' and 'subject.engine' in r['field'] for r in adm_missing['reasons'])

    # Case G: Invalid delivery block (whole float 2.0, min > max, empty {})
    bad_deliv = _run1_iq2_xs_contract(include_optional_gap=False)
    bad_deliv['delivery'] = {'min_deliveries': 2.0, 'max_deliveries': 1, 'mode': 'source_only'}
    adm_deliv = ai_planner.admit_contract(bad_deliv)
    assert adm_deliv['admitted'] is False
    assert any(r['code'] == 'invalid_delivery_spec' for r in adm_deliv['reasons'])

    # Case H: source_only delivery rejects build_candidate step in Plan IR
    sel = plan_select.context(valid_doc, plan_catalog.load())
    bad_ir = _run1_sequential_lane_ir()
    bad_ir['steps'].insert(4, {
        'id': 'build_candidate',
        'kind': 'build',
        'objective': 'Build engine image in Factory.',
        'depends_on': ['integrate_iq2_cuda_decode'],
    })
    bad_ir['steps'][-1]['depends_on'] = ['build_candidate']
    ir_probs = plan_ir.problems(bad_ir, sel)
    assert any('source_only' in p for p in ir_probs)


@needs_tlc
def test_missing_required_builder_capability_blocks_and_post_admission_routes_to_scheduler(tmp_path):
    # Missing required CC builder capability -> parked in awaiting_cc with blocked handoff.json
    doc_gap = _run1_iq2_xs_contract(include_optional_gap=False)
    doc_gap['scope']['parts'].append({
        'node_type': 'hypothetical-cuda-graph-replayer',
        'role': 'changed',
        'why': 'Required builder capability not present in CC catalog.',
        'change': {'form_added': 'hypothetical cuda graph replayer'},
    })

    async def fail_if_called(_prompt, _system):
        raise AssertionError('Should park before model round when required CC is missing')

    gap_dir = tmp_path / 'plan_missing_cc'
    st_gap = asyncio.run(ai_planner.synthesize(doc_gap, gap_dir, invoke=fail_if_called))
    assert st_gap['state'] == 'awaiting_cc'
    assert st_gap['handoff_state'] == 'blocked'
    assert st_gap['next_owner'] == 'cc_library'
    handoff_gap = json.loads((gap_dir / 'handoff.json').read_text(encoding='utf-8'))
    assert handoff_gap['state'] == 'blocked'
    assert handoff_gap['refusal']['code'] == 'missing_required_capability'
    assert 'hypothetical-cuda-graph-replayer' in handoff_gap['refusal']['missing_capabilities']

    # Valid admitted IR rejected post-admission -> routed to Scheduler with identical contract digest & ir.json
    valid_doc = _run1_iq2_xs_contract(include_optional_gap=False)
    ir = _run1_sequential_lane_ir()

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-valid'}

    ok_dir = tmp_path / 'plan_admitted'
    st_ok = asyncio.run(ai_planner.synthesize(valid_doc, ok_dir, invoke=fake_invoke))
    assert st_ok['state'] == 'succeeded'

    report = scheduler_handoff.post_admission_rejection_report(ok_dir, 'Scheduler rejected node contract constraint')
    assert report['state'] == 'blocked'
    assert report['next_owner'] == 'scheduler'
    assert report['contract_digest'] == st_ok['contract_digest']
    assert report['graph_id'] == 'plan_admitted'
    assert report['last_durable_evidence']['ir_sha256']


# ---------------------------------------------------------------------------
# 3. Run 2 (#160): Shared Run 1 Parent -> Two Independent Source Lanes & Deliveries
# ---------------------------------------------------------------------------


def _run2_two_lane_contract() -> dict:
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': 'mimo-run2-two-lanes', 'version': 1, 'state': 'resolved'},
        'basis': {'written_by': {'agent': 'intent-compiler', 'assembler': 'intent_compile.py (v5.2)'}},
        'delivery': {
            'mode': 'source_only',
            'min_deliveries': 2,
            'max_deliveries': 2,
            'distinct': True,
        },
        'provenance': {
            'stock_revision': STOCK_REV,
            'parent': {
                'commit': RUN1_COMMIT,
                'tree': '9' * 40,
                'run_id': 'run1-mimo-iq2xs-001',
                'arm_id': 'run1_parent',
                'report_ref': {'report_id': 'labreq-run1-accepted', 'digest': '2' * 64},
                'inherited_features': ['prefix_token_reuse_reporting', 'gpu_expert_cache_fill', 'iq2_xs_cuda_decode'],
                'inherited_opt_outs': ['--no-prefix-reuse-report', '--no-expert-cache-fill', '--no-iq2-xs-cuda-decode'],
            },
            'stock_report_ref': {'report_id': 'labreq-b8f7defe8bf3b86e776e7dce', 'digest': '1' * 64},
        },
        'objective': {
            'kind': 'change',
            'request': (
                'Build on the accepted Run 1 MiMo-V2.6-Flash-MOPD Uniform IQ2_XS engine on DGX Spark. '
                'Fork two independent llama.cpp variants (decode lane and TTFT lane), preserve all Run 1 features '
                'and opt-outs, and send two separate source-only deliveries.'
            ),
            'in_target_terms': {
                'changes': [
                    {'part': 'expert-fetch', 'form_added': 'expert demand predictor for decode lane'},
                    {'part': 'storage-reader', 'form_added': 'expert demand fill for decode lane'},
                    {'part': 'prefix-reuse', 'form_added': 'bounded prefix retention for TTFT lane'},
                    {'part': 'batch-layout', 'form_added': 'batch layout mapper for long-prompt prefill'},
                ],
            },
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': RUN1_COMMIT,
                'stock_revision': STOCK_REV,
                'description_status': 'accepted Run 1 source commit derived from 9048bad8',
            },
            'model': {
                'name': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS',
                'pack_id': 'mimo-v2.6-flash-mopd-uniform-iq2_xs',
                'quant': 'Uniform IQ2_XS',
                'pack_manifest_sha256': IQ2_XS_MANIFEST_SHA,
                'files': [
                    {'name': 'mimo-v2.6-flash-mopd-iq2_xs-00001-of-00002.gguf', 'size': 47000000000, 'sha256': IQ2_XS_SHARD_1_SHA},
                    {'name': 'mimo-v2.6-flash-mopd-iq2_xs-00002-of-00002.gguf', 'size': 47040000000, 'sha256': IQ2_XS_SHARD_2_SHA},
                ],
            },
            'machine': _base_machine(physical_target='tpc-spark-001'),
        },
        'scope': {
            'means': 'named',
            'parts': [
                {'node_type': 'expert-fetch', 'role': 'changed', 'why': 'Anticipate expert use on decode lane.'},
                {'node_type': 'storage-reader', 'role': 'changed', 'why': 'Stream demand-filled experts on decode lane.'},
                {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Retain useful prompt prefixes on TTFT lane.'},
                {'node_type': 'batch-layout', 'role': 'changed', 'why': 'Improve long-prompt prefill batching on TTFT lane.'},
            ],
        },
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Produce two distinct accepted source trees from the Run 1 parent commit preserving all inherited Run 1 features and opt-outs.',
                'deliverable': {'kind': 'source_change'},
                'arms': ['decode_lane', 'ttft_lane'],
            },
            {
                'id': 'O2',
                'form': 'invariant',
                'level': 'bit_exact',
                'statement': 'Keep greedy parity against matched stock and report incremental improvement against Run 1 parent.',
                'arms': ['stock', 'run1_parent', 'decode_lane', 'ttft_lane'],
            },
        ],
        'measurement': {
            'workload': {'definition': 'Single-user fresh and multi-turn streaming comparison against Run 1 parent and matched stock.'},
            'arms': [
                {'id': 'stock', 'role': 'stock', 'is': 'Matched stock llama.cpp 9048bad8 reference.'},
                {'id': 'run1_parent', 'role': 'parent', 'from': 'stock', 'is': 'Accepted Run 1 combined engine parent.'},
                {'id': 'decode_lane', 'role': 'candidate', 'from': 'run1_parent', 'is': 'Lane A decode-focused variant.'},
                {'id': 'ttft_lane', 'role': 'candidate', 'from': 'run1_parent', 'is': 'Lane B TTFT-focused variant.'},
            ],
            'held_equal': ['Uniform IQ2_XS pack on tpc-spark-001', '108 GiB cgroup cap, swap disabled'],
            'observed': {
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'polarity': 'higher_is_better', 'unit': 'tok/s'},
                'c-ttft': {'quantity': 'ttft', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'ms'},
            },
            'shared_stock_policy': {'mode': 'reuse_compatible_or_measure_once', 'owner': 'lab_manager'},
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'workspace.write', 'process.exec'],
            'budget': {'max_turns': 300, 'wall_clock_s': 21600},
        },
    }


@needs_tlc
def test_run2_parent_provenance_two_independent_lanes_and_typed_refusals(tmp_path):
    doc = _run2_two_lane_contract()
    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)
    # H2 revision check honors stock_revision ancestor lineage for Run 2
    assert sel['missing_capabilities'] == []
    assert set(sel['cc_resolution']['part_to_capsule']) == {'expert-fetch', 'storage-reader', 'prefix-reuse', 'batch-layout'}

    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': p, 'add': False, 'why': 'Targeted Spark SM121 adaptation verified inline.'}
            for p in ('expert-fetch', 'storage-reader', 'prefix-reuse', 'batch-layout')
            if sel['cc_resolution']['part_to_capsule'][p] in {r['capsule'] for r in sel['risks']}
        ],
        'steps': [
            {
                'id': 'inspect_parent',
                'kind': 'inspect',
                'objective': 'Inspect accepted Run 1 parent commit and shared Uniform IQ2_XS weights.',
                'depends_on': [],
            },
            {
                'id': 'integrate_decode_predictor',
                'kind': 'integrate',
                'branch': 'decode_lane',
                'parts': ['expert-fetch'],
                'objective': 'Add expert demand prediction on decode lane.',
                'depends_on': ['inspect_parent'],
            },
            {
                'id': 'integrate_decode_fill',
                'kind': 'integrate',
                'branch': 'decode_lane',
                'parts': ['storage-reader'],
                'objective': 'Stack demand fill on accepted decode predictor diff.',
                'depends_on': ['integrate_decode_predictor'],
            },
            {
                'id': 'deliver_decode',
                'kind': 'deliver',
                'branch': 'decode_lane',
                'arm': 'decode_lane',
                'objective': 'Deliver decode lane source candidate directly to Lab Manager.',
                'depends_on': ['integrate_decode_fill'],
                'outputs': [{'name': 'lab_request_decode', 'kind': 'lab_request'}],
            },
            {
                'id': 'integrate_ttft_prefix',
                'kind': 'integrate',
                'branch': 'ttft_lane',
                'parts': ['prefix-reuse'],
                'objective': 'Extend bounded prefix retention on TTFT lane.',
                'depends_on': ['inspect_parent'],
            },
            {
                'id': 'integrate_ttft_batch',
                'kind': 'integrate',
                'branch': 'ttft_lane',
                'parts': ['batch-layout'],
                'objective': 'Stack batch layout prefill optimization on accepted TTFT prefix diff.',
                'depends_on': ['integrate_ttft_prefix'],
            },
            {
                'id': 'deliver_ttft',
                'kind': 'deliver',
                'branch': 'ttft_lane',
                'arm': 'ttft_lane',
                'objective': 'Deliver TTFT lane source candidate directly to Lab Manager.',
                'depends_on': ['integrate_ttft_batch'],
                'outputs': [{'name': 'lab_request_ttft', 'kind': 'lab_request'}],
            },
        ],
    }

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-run2'}

    run_dir = tmp_path / 'plan-run2'
    status = asyncio.run(ai_planner.synthesize(doc, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    ir_disk = json.loads((run_dir / 'ir.json').read_text(encoding='utf-8'))
    graph_disk = json.loads((run_dir / 'graph.json').read_text(encoding='utf-8'))
    contract_disk = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
    task_disk = json.loads((run_dir / 'task.json').read_text(encoding='utf-8'))

    # Distinct stock, parent, and two treatment identities preserved
    assert ir_disk['comparison_policy']['stock_arm'] == 'stock'
    assert ir_disk['comparison_policy']['parent_arm'] == 'run1_parent'
    assert ir_disk['comparison_policy']['candidate_arms'] == ['decode_lane', 'ttft_lane']
    assert ir_disk['provenance']['parent']['commit'] == RUN1_COMMIT
    assert ir_disk['provenance']['stock_revision'] == STOCK_REV
    assert task_disk['source']['pre_integration_commit'] == RUN1_COMMIT
    assert task_disk['operator_labels']['parent_commit'] == RUN1_COMMIT
    assert task_disk['operator_labels']['stock_revision'] == STOCK_REV

    # Option B branch-scoped locks & independent terminal deliveries
    assert graph_disk['execution_model']['delivers'] == ['deliver_decode', 'deliver_ttft']
    assert graph_disk['execution_model']['exclusive']['integrate_decode_predictor'] == ['checkout:decode_lane']
    assert graph_disk['execution_model']['exclusive']['integrate_decode_fill'] == ['checkout:decode_lane']
    assert graph_disk['execution_model']['exclusive']['integrate_ttft_prefix'] == ['checkout:ttft_lane']
    assert graph_disk['execution_model']['exclusive']['integrate_ttft_batch'] == ['checkout:ttft_lane']

    # Branch isolation & sequential chaining inside each lane
    by_id = {n['node_id']: n for n in node_contract.from_contract(contract_disk)['nodes']}
    assert 'integrate_decode_predictor.change' in {i['from'] for i in by_id['integrate_decode_fill']['inputs']}
    assert 'integrate_ttft_prefix.change' in {i['from'] for i in by_id['integrate_ttft_batch']['inputs']}
    assert 'integrate_decode_fill.change' in {i['from'] for i in by_id['deliver_decode']['inputs']}
    assert not any('ttft' in i['from'] for i in by_id['deliver_decode']['inputs'])
    assert 'integrate_ttft_batch.change' in {i['from'] for i in by_id['deliver_ttft']['inputs']}
    assert not any('decode' in i['from'] for i in by_id['deliver_ttft']['inputs'])

    # Scheduler handoff succeeds
    handoff = scheduler_handoff.ingest_graph_for_scheduler(run_dir / 'graph.json', tmp_path / 'sched_run2', mode='rehearse')
    assert handoff['source_contract_digest'] == status['contract_digest']

    # Typed refusals for missing or contradictory parent bindings
    missing_parent = copy.deepcopy(doc)
    missing_parent['provenance']['parent']['commit'] = ''
    missing_parent['provenance']['parent']['tree'] = ''
    adm_mp = ai_planner.admit_contract(missing_parent)
    assert adm_mp['admitted'] is False
    assert any(r['code'] == 'missing_parent_binding' for r in adm_mp['reasons'])

    contradictory_parent = copy.deepcopy(doc)
    contradictory_parent['provenance']['parent']['commit'] = STOCK_REV
    contradictory_parent['subject']['engine']['revision'] = STOCK_REV
    adm_cp = ai_planner.admit_contract(contradictory_parent)
    assert adm_cp['admitted'] is False
    assert any(r['code'] == 'contradictory_provenance_binding' for r in adm_cp['reasons'])


# ---------------------------------------------------------------------------
# 4. Run 3 (#161): Three Pack Routes Reusing Run 2 Engine, Zero Source-Writing Nodes
# ---------------------------------------------------------------------------


def _run3_three_pack_routes_contract() -> dict:
    return {
        'schema': 'intent.contract/2',
        'contract': {'id': 'mimo-run3-quant-pack-routes', 'version': 1, 'state': 'resolved'},
        'basis': {'written_by': {'agent': 'intent-compiler', 'assembler': 'intent_compile.py (v5.2)'}},
        'delivery': {
            'mode': 'source_only',
            'min_deliveries': 3,
            'max_deliveries': 3,
            'distinct': True,
        },
        'provenance': {
            'stock_revision': STOCK_REV,
            'parent': {
                'commit': RUN2_COMMIT,
                'tree': '8' * 40,
                'run_id': 'run2-winner-decode',
                'engine_identity': f'llama.cpp@{RUN2_COMMIT[:12]}',
                'arm_id': 'uniform_iq2_xs_ref',
                'report_ref': {'report_id': 'labreq-run2-winner-iq2xs', 'digest': '3' * 64},
            },
        },
        'objective': {
            'kind': 'deliver',
            'request': (
                'Take the best working Run 2 llama.cpp engine on DGX Spark and compare three staged '
                'MiMo-V2.6-Flash-MOPD quantizations (gate/up MXFP4, BPW2.5, selective down-IQ3) with '
                'the Run 2 engine on Uniform IQ2_XS kept separate as the reference. Keep engine fixed.'
            ),
        },
        'subject': {
            'engine': {
                'name': 'llama.cpp',
                'repository': 'https://github.com/ggml-org/llama.cpp',
                'revision': RUN2_COMMIT,
                'stock_revision': STOCK_REV,
                'description_status': 'accepted Run 2 winning engine held fixed across all three pack routes',
            },
            'model': {
                'name': 'MiMo-V2.6-Flash-MOPD Staged Quantization Comparison',
                'reference_pack': {
                    'pack_id': 'uniform-iq2_xs',
                    'label': 'Uniform IQ2_XS Reference',
                    'recipe': 'Uniform IQ2_XS',
                    'arm': 'uniform_iq2_xs_ref',
                    'role': 'cross_quant_reference',
                    'manifest_sha256': IQ2_XS_MANIFEST_SHA,
                },
                'packs': [
                    {
                        'pack_id': 'headroom-gate-up-mxfp4',
                        'label': 'Gate/up MXFP4 mix',
                        'recipe': 'headroom-gate-up-mxfp4',
                        'arm': 'gate_up_mxfp4',
                        'manifest_sha256': GATE_UP_MANIFEST_SHA,
                        'files': [{'name': 'mimo-gate-up-mxfp4-00001.gguf', 'size': 98000000000, 'sha256': GATE_UP_MANIFEST_SHA}],
                    },
                    {
                        'pack_id': 'bpw25',
                        'label': 'BPW2.5',
                        'recipe': 'bpw25',
                        'arm': 'bpw25',
                        'manifest_sha256': BPW25_MANIFEST_SHA,
                        'files': [{'name': 'mimo-bpw25-00001.gguf', 'size': 95000000000, 'sha256': BPW25_MANIFEST_SHA}],
                    },
                    {
                        'pack_id': 'headroom-down-iq3',
                        'label': 'Selective down-IQ3 mix',
                        'recipe': 'headroom-down-iq3',
                        'arm': 'down_iq3',
                        'manifest_sha256': DOWN_IQ3_MANIFEST_SHA,
                        'files': [{'name': 'mimo-down-iq3-00001.gguf', 'size': 99000000000, 'sha256': DOWN_IQ3_MANIFEST_SHA}],
                    },
                ],
            },
            'machine': _base_machine(physical_target='waterloo-spark-001'),
        },
        'scope': {'means': 'none', 'parts': []},
        'obligations': [
            {
                'id': 'O1',
                'form': 'provide',
                'statement': 'Emit three terminal handoffs reusing the pinned Run 2 engine identity for the three staged packs without new source edits.',
                'deliverable': {'kind': 'evidence'},
                'arms': ['gate_up_mxfp4', 'bpw25', 'down_iq3'],
            },
            {
                'id': 'O2',
                'form': 'report',
                'statement': 'Compare load/memory, decode speed, fresh/reused-prefix TTFT, and fixed-panel quality against the separate Uniform IQ2_XS reference.',
                'arms': ['uniform_iq2_xs_ref', 'gate_up_mxfp4', 'bpw25', 'down_iq3'],
            },
        ],
        'measurement': {
            'workload': {'definition': 'Single-user multi-turn comparison on waterloo-spark-001 with 108 GiB cgroup cap.'},
            'arms': [
                {'id': 'uniform_iq2_xs_ref', 'role': 'cross_quant_reference', 'pack': 'uniform-iq2_xs', 'is': 'Winning Run 2 engine on Uniform IQ2_XS reference.'},
                {'id': 'gate_up_mxfp4', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'headroom-gate-up-mxfp4', 'is': 'Run 2 engine with headroom-gate-up-mxfp4 pack.'},
                {'id': 'bpw25', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'bpw25', 'is': 'Run 2 engine with bpw25 pack.'},
                {'id': 'down_iq3', 'role': 'candidate', 'from': 'uniform_iq2_xs_ref', 'pack': 'headroom-down-iq3', 'is': 'Run 2 engine with headroom-down-iq3 pack.'},
            ],
            'held_equal': ['Fixed Run 2 winning engine commit and launch settings.', '108 GiB cgroup cap, swap disabled.'],
            'observed': {
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'polarity': 'higher_is_better', 'unit': 'tok/s'},
                'c-ttft': {'quantity': 'ttft', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'ms'},
                'c-peak': {'quantity': 'peak_memory', 'kind': 'report', 'polarity': 'lower_is_better', 'unit': 'GB'},
            },
            'shared_stock_policy': {'mode': 'reuse_compatible_or_measure_once', 'owner': 'lab_manager'},
        },
        'execution_constraints': {
            'allowed_effects': ['workspace.read', 'process.exec'],
            'budget': {'max_turns': 120, 'wall_clock_s': 7200},
        },
    }


@needs_tlc
def test_run3_three_pack_routes_no_source_writing_nodes_and_pack_refusals(tmp_path):
    doc = _run3_three_pack_routes_contract()
    cat = plan_catalog.load()
    sel = plan_select.context(doc, cat)
    assert sel['no_code_change'] is True
    assert sel['missing_capabilities'] == []

    ir = {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {
                'id': 'inspect_engine',
                'kind': 'inspect',
                'objective': 'Verify pinned Run 2 winning engine revision held fixed across all three pack routes.',
                'depends_on': [],
                'capsules': ['factory.engine_inspector', 'factory.source_workbench'],
            },
            {
                'id': 'verify_pack_gate_up_mxfp4',
                'kind': 'investigate',
                'pack': 'headroom-gate-up-mxfp4',
                'arm': 'gate_up_mxfp4',
                'objective': 'Verify headroom-gate-up-mxfp4 staged pack manifest and Run 2 engine compatibility.',
                'depends_on': ['inspect_engine'],
                'capsules': ['factory.engine_inspector'],
                'outputs': [{'name': 'pack_manifest', 'kind': 'evidence'}],
            },
            {
                'id': 'deliver_gate_up_mxfp4',
                'kind': 'deliver',
                'pack': 'headroom-gate-up-mxfp4',
                'arm': 'gate_up_mxfp4',
                'objective': 'Deliver gate/up MXFP4 route handoff reusing pinned Run 2 engine.',
                'depends_on': ['verify_pack_gate_up_mxfp4'],
                'outputs': [{'name': 'lab_request_gate_up', 'kind': 'lab_request'}],
            },
            {
                'id': 'verify_pack_bpw25',
                'kind': 'investigate',
                'pack': 'bpw25',
                'arm': 'bpw25',
                'objective': 'Verify bpw25 staged pack manifest and Run 2 engine compatibility.',
                'depends_on': ['inspect_engine'],
                'capsules': ['factory.engine_inspector'],
                'outputs': [{'name': 'pack_manifest', 'kind': 'evidence'}],
            },
            {
                'id': 'deliver_bpw25',
                'kind': 'deliver',
                'pack': 'bpw25',
                'arm': 'bpw25',
                'objective': 'Deliver BPW2.5 route handoff reusing pinned Run 2 engine.',
                'depends_on': ['verify_pack_bpw25'],
                'outputs': [{'name': 'lab_request_bpw25', 'kind': 'lab_request'}],
            },
            {
                'id': 'verify_pack_down_iq3',
                'kind': 'investigate',
                'pack': 'headroom-down-iq3',
                'arm': 'down_iq3',
                'objective': 'Verify headroom-down-iq3 staged pack manifest and Run 2 engine compatibility.',
                'depends_on': ['inspect_engine'],
                'capsules': ['factory.engine_inspector'],
                'outputs': [{'name': 'pack_manifest', 'kind': 'evidence'}],
            },
            {
                'id': 'deliver_down_iq3',
                'kind': 'deliver',
                'pack': 'headroom-down-iq3',
                'arm': 'down_iq3',
                'objective': 'Deliver selective down-IQ3 route handoff reusing pinned Run 2 engine.',
                'depends_on': ['verify_pack_down_iq3'],
                'outputs': [{'name': 'lab_request_down_iq3', 'kind': 'lab_request'}],
            },
        ],
    }

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-run3'}

    run_dir = tmp_path / 'plan-run3'
    status = asyncio.run(ai_planner.synthesize(doc, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    contract_disk = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
    graph_disk = json.loads((run_dir / 'graph.json').read_text(encoding='utf-8'))
    handoff_disk = json.loads((run_dir / 'handoff.json').read_text(encoding='utf-8'))
    nodes = node_contract.from_contract(contract_disk)['nodes']

    # Zero source-writing nodes!
    assert not any(n['kind'] in {'integrate', 'merge', 'tune'} for n in nodes)
    assert not any((n.get('authority_ceiling') or {}).get('workspace') == 'write' for n in nodes)

    # Three distinct terminal deliveries sharing the same Run 2 engine identity, Uniform IQ2_XS kept separate
    assert graph_disk['execution_model']['delivers'] == ['deliver_bpw25', 'deliver_down_iq3', 'deliver_gate_up_mxfp4']
    routes = {r['deliver_node_id']: r for r in handoff_disk['delivery_routes']}
    assert routes['deliver_gate_up_mxfp4']['pack_id'] == 'headroom-gate-up-mxfp4'
    assert routes['deliver_gate_up_mxfp4']['pack_manifest_sha256'] == GATE_UP_MANIFEST_SHA
    assert routes['deliver_bpw25']['pack_id'] == 'bpw25'
    assert routes['deliver_bpw25']['pack_manifest_sha256'] == BPW25_MANIFEST_SHA
    assert routes['deliver_down_iq3']['pack_id'] == 'headroom-down-iq3'
    assert routes['deliver_down_iq3']['pack_manifest_sha256'] == DOWN_IQ3_MANIFEST_SHA
    assert all(r['cross_quant_reference_arm'] == 'uniform_iq2_xs_ref' for r in routes.values())
    assert handoff_disk['provenance']['model_pack']['reference_pack']['pack_id'] == 'uniform-iq2_xs'
    assert handoff_disk['provenance']['engine']['revision'] == RUN2_COMMIT

    # Scheduler handoff succeeds cleanly
    sched = scheduler_handoff.ingest_graph_for_scheduler(run_dir / 'graph.json', tmp_path / 'sched_run3', mode='rehearse')
    assert sched['source_contract_digest'] == status['contract_digest']

    # Typed refusals for duplicate pack / reference collision / missing digest
    dup_pack = copy.deepcopy(doc)
    dup_pack['subject']['model']['packs'][1]['pack_id'] = 'headroom-gate-up-mxfp4'
    assert any(r['code'] == 'duplicate_pack_route' for r in ai_planner.admit_contract(dup_pack)['reasons'])

    ref_collision = copy.deepcopy(doc)
    ref_collision['subject']['model']['packs'][0]['pack_id'] = 'uniform-iq2_xs'
    assert any(r['code'] == 'contradictory_pack_reference' for r in ai_planner.admit_contract(ref_collision)['reasons'])


# ---------------------------------------------------------------------------
# 5. Offline Four-Lane Fan-Out Regression (#133 / #146 / #81)
# ---------------------------------------------------------------------------


@needs_tlc
def test_four_lane_offline_fanout_regression(tmp_path):
    doc = _run1_iq2_xs_contract(include_optional_gap=False)
    doc['contract']['id'] = 'mimo-offline-four-lane-fanout'
    doc['delivery'] = {'mode': 'source_only', 'min_deliveries': 4, 'max_deliveries': 4, 'distinct': True}
    doc['scope'] = {
        'means': 'named',
        'parts': [{'node_type': 'expert-cache', 'role': 'changed', 'why': 'Fan out 4 independent expert-cache source variants.'}],
    }
    doc['objective']['in_target_terms'] = {'changes': [{'part': 'expert-cache', 'form_added': 'expert weight cache'}]}
    doc['measurement']['arms'] = [
        {'id': 'stock', 'role': 'stock', 'is': 'Matched stock llama.cpp 9048bad8.'},
        {'id': 'lane_1', 'role': 'candidate', 'from': 'stock', 'is': 'Variant 1.'},
        {'id': 'lane_2', 'role': 'candidate', 'from': 'stock', 'is': 'Variant 2.'},
        {'id': 'lane_3', 'role': 'candidate', 'from': 'stock', 'is': 'Variant 3.'},
        {'id': 'lane_4', 'role': 'candidate', 'from': 'stock', 'is': 'Variant 4.'},
    ]

    steps = [
        {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect stock llama.cpp and Uniform IQ2_XS pack.', 'depends_on': []},
    ]
    for i in range(1, 5):
        steps.append({
            'id': f'integrate_lane_{i}',
            'kind': 'integrate',
            'branch': f'lane_{i}',
            'parts': ['expert-cache'],
            'objective': f'Implement expert-cache treatment variant {i}.',
            'depends_on': ['inspect_engine'],
        })
        steps.append({
            'id': f'deliver_lane_{i}',
            'kind': 'deliver',
            'branch': f'lane_{i}',
            'arm': f'lane_{i}',
            'objective': f'Deliver source variant {i} independently to Lab Manager.',
            'depends_on': [f'integrate_lane_{i}'],
            'outputs': [{'name': f'lab_request_lane_{i}', 'kind': 'lab_request'}],
        })
    ir = {'format': 'factory.plan-ir/1', 'preflight': [], 'steps': steps}

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-4lane'}

    run_dir = tmp_path / 'plan-4lane'
    status = asyncio.run(ai_planner.synthesize(doc, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    graph_disk = json.loads((run_dir / 'graph.json').read_text(encoding='utf-8'))
    contract_disk = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
    assert graph_disk['execution_model']['delivers'] == [
        'deliver_lane_1', 'deliver_lane_2', 'deliver_lane_3', 'deliver_lane_4',
    ]
    by_id = {n['node_id']: n for n in node_contract.from_contract(contract_disk)['nodes']}
    for i in range(1, 5):
        assert graph_disk['execution_model']['exclusive'][f'integrate_lane_{i}'] == [f'checkout:lane_{i}']
        refs = {inp['from'] for inp in by_id[f'deliver_lane_{i}']['inputs']}
        assert f'integrate_lane_{i}.change' in refs
        for j in range(1, 5):
            if j != i:
                assert not any(r.startswith(f'integrate_lane_{j}.') for r in refs)
