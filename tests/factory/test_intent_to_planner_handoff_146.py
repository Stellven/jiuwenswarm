"""End-to-end Stage 1 (Intent Compiler) -> Stage 2 (M2 Planner) handoff tests (#134, #146)."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from jiuwenswarm.factory import (
    ai_planner,
    intent_compiler,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_select,
    requirements as req,
    tla_check,
    tla_graph,
)

REPO_URL = 'https://github.com/ggml-org/llama.cpp'
STOCK_REV = '9048bad8d6e3a0f9f1726e238e451181c7e02613'
RUN1_COMMIT = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
RUN2_COMMIT = 'b2c3d4e5f60718293a4b5c6d7e8f90123456789a'
RUN1_TREE = '111122223333444455556666777788889999aaaa'
RUN2_TREE = 'bbbbccccddddeeeeffff00001111222233334444'

TARGET_IQ2XS = 'spec/mimo-uniform-iq2-xs-on-dgx-spark/target'
TARGET_MXFP4 = 'spec/mimo-mxfp4-on-dgx-spark/target'

STOCK_REP = {'id': 'labreq-stock-iq2xs-r1', 'sha256': hashlib.sha256(b'stock-iq2xs-report-v1').hexdigest(), 'arm': 'stock'}
RUN1_REP = {'id': 'labreq-cand-iq2xs-r1', 'sha256': hashlib.sha256(b'run1-iq2xs-report-v1').hexdigest(), 'arm': 'parent'}
RUN2_REP = {'id': 'labreq-cand-r2', 'sha256': hashlib.sha256(b'run2-report-v1').hexdigest(), 'arm': 'parent'}
SHARED_POLICY = {'mode': 'reuse_when_matching', 'reuse_compatible': True, 'measure_once_on_miss': True, 'stock_arm': 'stock'}

# Exact verified digests from system-ontology/compiler/references/spark-pack-catalog.json.
IQ2XS_MANIFEST_SHA = 'ad4bbce706df1599a65247a6f958b192532c1b86ae356c210e56a57513ec248c'
IQ2XS_SHARDS = (
    ('MiMo-MOPD-uniform-iq2-xs-00001-of-00002.gguf', '7d38b45f8e70346d0d9d7d88862c1f9b76c655c330fad426889d4bf61b1e6df1'),
    ('MiMo-MOPD-uniform-iq2-xs-00002-of-00002.gguf', '2c90f3ac6f5d5cf7d7a8e46005e34e229b6051153252b57b3569c44998629384'),
)
STAGED_PACK_EXPECTATIONS = {
    'headroom-gate-up-mxfp4': (
        '05ddbcc8a9f17b57c8200dd375ddbc1bd719372a0d813875c6308ba8eb9044e4',
        [('MiMo-MOPD-headroom-gate-up-mxfp4.gguf', 'c1b29147f743e2ca184542aebc0370c5fe65cdda5b9597da2e9756a2e92d5445')],
    ),
    'bpw25': (
        'd32dce3ce8a57005730922fb7609e2425a64c7885b737e5ddddcb77621260cb1',
        [
            ('MiMo-V2.6-Flash-MOPD-BPW2.5-00001-of-00003.gguf', '6df053289eda85149e675c9fea9ba4af686cc65d222c7aed32908b34ce046b07'),
            ('MiMo-V2.6-Flash-MOPD-BPW2.5-00002-of-00003.gguf', 'd9f0aaa92061139854a8b2d08efa1a02f468ba19aae11a762487f4111679d9c5'),
            ('MiMo-V2.6-Flash-MOPD-BPW2.5-00003-of-00003.gguf', 'b85b2fc09303ad08fb48137da832700f0bcf8e557fb8d09c0504fa1c167eb10b'),
        ],
    ),
    'headroom-down-iq3': (
        '29f5ec66723ede8039e16854fa883d0116b6ae070179ea531734251687b517c7',
        [('MiMo-MOPD-headroom-down-iq3.gguf', 'cdfbb24674b05a8faccf50304686ccec46fd2d55897da4ce1141870c45595abe')],
    ),
}

RUN1_PROMPT = (
    'Improve MiMo-V2.6-Flash (Uniform IQ2_XS) decode throughput and TTFT on DGX Spark '
    '(tpc-spark-001) using three default-on source features with independent opt-outs: '
    'prefix KV state reuse, MoE expert weight cache, and quantized matmul CUDA decode kernel.'
)
RUN3_PROMPT = (
    'Evaluate verified MiMo-V2.6-Flash headroom staged packs against Uniform IQ2_XS baseline '
    'on tpc-spark-001 using the Run 2 engine without source changes.'
)

HOST_PATH_RE = re.compile(r'(?:^|[\s"\'])([A-Za-z]:\\|/Users/|/home/|/tmp/|/var/)')


def _tlc_available() -> bool:
    try:
        tla_check.tools()
    except tla_check.TlaUnavailable:
        return False
    return True


needs_tlc = pytest.mark.skipif(not _tlc_available(), reason='TLC (tla2tools.jar) not installed in this worktree')


def _stub_yaml_invoke(doc: dict[str, Any], calls_out: list[str] | None = None):
    payload = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)

    async def _invoke(prompt: str, system: str) -> dict[str, str]:
        if calls_out is not None:
            calls_out.append(prompt)
        return {'text': f'```yaml\n{payload}\n```'}

    return _invoke


def _stub_json_invoke(doc: dict[str, Any]):
    payload = json.dumps(doc, indent=2)

    async def _invoke(prompt: str, system: str) -> dict[str, str]:
        return {'text': f'```json\n{payload}\n```'}

    return _invoke


def _assert_no_host_paths(run_dir: Path, names: tuple[str, ...]) -> None:
    for name in names:
        p = run_dir / name
        if p.is_file():
            text = p.read_text(encoding='utf-8')
            assert not HOST_PATH_RE.search(text), f'Host path leaked in {name}: {text[:240]}'


def _read_events(run_dir: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in (run_dir / 'footage.jsonl').read_text(encoding='utf-8').splitlines() if line.strip()]


def _change_obligations(
    arm_ids: list[str],
    *,
    cand_arm: str = 'candidate',
    ref_arm: str = 'stock',
    part_desc: str = 'prefix-reuse, expert-cache, and layer-compute',
    extra_dep: list[str] | None = None,
) -> list[dict[str, Any]]:
    all_reqs = ['c-mem', 'c-context', 'c-ttft', 'c-decode', 'c-peak']
    o1: dict[str, Any] = {
        'id': 'O1', 'form': 'provide',
        'statement': f'Provide source changes against pinned llama.cpp modifying {part_desc}.',
        'from': {'origin': 'kind', 'item': 'SOURCE'}, 'deliverable': {'kind': 'source_change'},
        'judged_by': 'inspection',
        'verdict': {'rule': 'Patch applies cleanly and compiles on DGX Spark.', 'instrument': 'git apply and cmake build'},
    }
    if extra_dep:
        o1['depends_on'] = list(extra_dep)
    return [
        o1,
        {'id': 'O2', 'form': 'provide', 'statement': 'Build changed llama.cpp engine from O1 on DGX Spark.',
         'from': {'origin': 'kind', 'item': 'BUILD'}, 'deliverable': {'kind': 'build'}, 'judged_by': 'inspection',
         'verdict': {'rule': 'Runnable engine binary builds and passes unit checks.', 'instrument': 'llama-cli binary'}, 'depends_on': ['O1']},
        {'id': 'O3', 'form': 'provide', 'statement': 'Collect per-arm measurement evidence covering all observed requirements across declared arms.',
         'from': {'origin': 'kind', 'item': 'EVIDENCE'}, 'arms': arm_ids,
         'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': all_reqs},
         'judged_by': 'inspection', 'verdict': {'rule': 'Evidence files exist for every arm covering all requirements.', 'instrument': 'bench runner'}, 'depends_on': ['O2']},
        {'id': 'O4', 'form': 'invariant', 'statement': 'With feature opt-out switches disabled, output matches the reference arm bit-for-bit.',
         'from': {'origin': 'kind', 'item': 'OPT-OFF'}, 'observe': 'greedy token identity and output parity with opt-out flags active',
         'arms': [cand_arm, ref_arm], 'level': 'bit_exact', 'judged_by': 'comparison',
         'verdict': {'rule': 'With opt-outs switched off, output matches reference arm bit-for-bit.', 'instrument': 'token comparator'}, 'depends_on': ['O3']},
        {'id': 'O5', 'form': 'bound', 'statement': f'With features default-on, {cand_arm} outperforms {ref_arm} and emits activation telemetry.',
         'from': {'origin': 'kind', 'item': 'OPT-ON', 'quote': 'default-on'},
         'bound': {'relation': 'above_ref', 'basis': 'relative_to_ref', 'quantity': 'feature_activation', 'against': ref_arm},
         'observe': f'feature activation telemetry and throughput gain between {cand_arm} and {ref_arm}',
         'arms': [cand_arm, ref_arm], 'judged_by': 'comparison',
         'verdict': {'rule': 'Feature counters confirm activation when default-on vs baseline.', 'instrument': 'engine telemetry'}, 'depends_on': ['O3']},
        {'id': 'O6', 'form': 'bound', 'statement': 'Keep c-mem memory usage no worse than reference arm within 108 GB limit.',
         'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'guard'},
         'bound': {'relation': 'no_worse_than_ref', 'basis': 'relative_to_ref', 'quantity': 'memory_budget', 'against': ref_arm},
         'observe': 'c-mem cgroup peak GB', 'arms': arm_ids, 'judged_by': 'measurement',
         'verdict': {'rule': 'Every arm stays <= 108 GB and no worse than ref.', 'instrument': 'cgroup monitor'}, 'depends_on': ['O3']},
        {'id': 'O7', 'form': 'bound', 'statement': 'Keep c-context offered length no worse than reference arm (>= 4096 tokens).',
         'from': {'origin': 'target_requirement', 'requirement': 'c-context', 'as': 'guard'},
         'bound': {'relation': 'no_worse_than_ref', 'basis': 'relative_to_ref', 'quantity': 'context_length', 'against': ref_arm},
         'observe': 'configured context tokens', 'arms': arm_ids, 'judged_by': 'measurement',
         'verdict': {'rule': 'Every arm preserves ctx >= 4096 tokens.', 'instrument': 'engine config'}, 'depends_on': ['O3']},
        {'id': 'O8', 'form': 'report', 'statement': 'Report c-decode steady-state throughput across arms.',
         'from': {'origin': 'target_requirement', 'requirement': 'c-decode', 'as': 'report'},
         'observe': 'c-decode tok/s across arms', 'arms': arm_ids, 'judged_by': 'measurement',
         'verdict': {'none': 'c-decode is reported across candidate and reference arms.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O3']},
        {'id': 'O9', 'form': 'report', 'statement': 'Report c-ttft first-token latency across arms.',
         'from': {'origin': 'target_requirement', 'requirement': 'c-ttft', 'as': 'report'},
         'observe': 'c-ttft ms across arms', 'arms': arm_ids, 'judged_by': 'measurement',
         'verdict': {'none': 'c-ttft is report-only in target.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O3']},
        {'id': 'O10', 'form': 'report', 'statement': 'Report c-peak container memory across all benchmark phases.',
         'from': {'origin': 'target_requirement', 'requirement': 'c-peak', 'as': 'report'},
         'observe': 'c-peak across phases', 'arms': arm_ids, 'judged_by': 'measurement',
         'verdict': {'none': 'c-peak is report-only in target.', 'who_could': 'project owner', 'instrument': 'memory monitor'}, 'depends_on': ['O3']},
        {'id': 'O11', 'form': 'invariant', 'statement': 'Output equivalence between candidate and reference stays within allowed_transformations.',
         'from': {'origin': 'output_level'}, 'observe': 'greedy token and logit match', 'arms': [cand_arm, ref_arm],
         'judged_by': 'comparison',
         'verdict': {'rule': 'Outputs satisfy target allowed_transformations placement/caching/scheduling floor.', 'instrument': 'token comparator'}, 'depends_on': ['O3']},
    ]


def _run1_decision(request_id: str = 'run1-iq2xs') -> dict[str, Any]:
    return {
        'schema': 'intent.decision/1',
        'request_id': request_id,
        'objective': {
            'kind': 'change',
            'in_target_terms': {'changes': [{'part': 'prefix-reuse'}, {'part': 'expert-cache'}, {'part': 'layer-compute'}], 'optional': True},
            'not_also': {'kind': 'improve', 'because': 'Request names three default-on features with opt-outs.'},
            'features': [
                {'name': 'prefix_state_cache', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_PREFIX_CACHE=1'},
                {'name': 'expert_weight_cache', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_EXPERT_CACHE=1'},
                {'name': 'quantized_matmul_kernel', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_IQ2XS_KERNEL=1'},
            ],
        },
        'scope': {'parts': [
            {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Add default-on prefix KV state cache.',
             'change': {'takes': 'stored state and what it is valid for', 'gives': 'restored state',
                        'owns_state': 'the stored states with what each is valid for, and an index of them where one is kept'}},
            {'node_type': 'expert-cache', 'role': 'changed', 'why': 'Add default-on MoE expert weight cache.',
             'change': {'takes': 'incoming weights', 'gives': 'for each requested block: its slot, or that it is absent',
                        'owns_state': 'which block is in which slot'}},
            {'node_type': 'layer-compute', 'role': 'changed', 'why': 'Add default-on quantized_matmul_kernel IQ2_XS CUDA decode matmul kernel with opt-out switch.',
             'change': {'takes': 'weights or rows brought in for this step', 'gives': 'updated per-sequence state'}},
            {'node_type': 'expert-fetch', 'role': 'relied_on', 'why': 'Fetch uncached experts on miss.'},
            {'node_type': 'memory-planning', 'role': 'relied_on', 'why': 'Budget caches and decode buffers within 108 GB.'},
            {'node_type': 'configuration', 'role': 'relied_on', 'why': 'Expose opt-outs for prefix-reuse, expert-cache, and layer-compute.'},
            {'node_type': 'device-backend', 'role': 'relied_on', 'why': 'Execute CUDA kernels.'},
        ]},
        'arms': {
            'list': [
                {'id': 'stock', 'role': 'stock', 'settings': 'Upstream llama.cpp at 9048bad8 on Uniform IQ2_XS.'},
                {'id': 'candidate', 'role': 'candidate', 'settings': 'Changed llama.cpp with prefix_state_cache, expert_weight_cache, and quantized_matmul_kernel default-on and opt-out flags.'},
            ],
            'held_equal': ['Uniform IQ2_XS pack', 'tpc-spark-001', 'ctx=4096 greedy'],
            'recorded_settings': ['prefix-reuse opt_out', 'expert-cache opt_out', 'layer-compute opt_out'],
        },
        'obligations': _change_obligations(['candidate', 'stock']),
    }


def _run1_ir() -> dict[str, Any]:
    return {
        'format': 'factory.plan-ir/1',
        'merge': {'option': 'M1', 'why': '1 sequential source lane combining all 3 builders cleanly.'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect llama.cpp at 9048bad8d on Uniform IQ2_XS.', 'depends_on': []},
            {'id': 'build_prefix', 'kind': 'integrate', 'parts': ['prefix-reuse'], 'objective': 'Build prefix KV state cache.', 'depends_on': ['inspect_engine']},
            {'id': 'build_expert_cache', 'kind': 'integrate', 'parts': ['expert-cache'], 'objective': 'Build MoE expert weight cache.', 'depends_on': ['build_prefix']},
            {'id': 'build_matmul', 'kind': 'integrate', 'parts': ['layer-compute'], 'objective': 'Build IQ2_XS quantized matmul CUDA decode kernel.', 'depends_on': ['build_expert_cache']},
            {'id': 'combine_source', 'kind': 'merge', 'objective': 'Deliver single source-only candidate patch set.', 'depends_on': ['build_matmul']},
            {'id': 'deliver_source', 'kind': 'deliver', 'arm': 'candidate', 'objective': 'Export single source-only candidate delivery without GPU build.', 'depends_on': ['combine_source']},
        ],
    }


def _run2_decision() -> dict[str, Any]:
    return {
        'schema': 'intent.decision/1',
        'request_id': 'run2-iq2xs-2lanes',
        'objective': {
            'kind': 'change',
            'in_target_terms': {
                'changes': [{'part': 'expert-fetch'}, {'part': 'storage-reader'}, {'part': 'memory-planning'}, {'part': 'draft-proposal'}],
                'optional': True,
            },
            'not_also': {'kind': 'improve', 'because': 'Stacked Run 2 targets four components across 2 lanes on Run 1 parent.'},
            'features': [
                {'name': 'expert_demand_predictor', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_PREDICTOR=1'},
                {'name': 'async_expert_fill', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_ASYNC_FILL=1'},
                {'name': 'workspace_allocator', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_WS_ALLOC=1'},
                {'name': 'speculative_decoder', 'default_on': True, 'opt_out': 'LLAMA_MIMO_NO_SPEC_DECODE=1'},
            ],
        },
        'scope': {'parts': [
            {'node_type': 'expert-fetch', 'role': 'changed', 'why': 'Add MoE expert demand predictor.',
             'change': {'form_added': 'best-effort warming ahead of need', 'gives': 'the blocks in fast memory, and a signal when each is ready', 'owns_state': 'what is staged or in flight'}},
            {'node_type': 'storage-reader', 'role': 'changed', 'why': 'Add async storage reader fill.',
             'change': {'takes': 'read requests from several nodes', 'gives': 'the bytes read, and failures', 'owns_state': 'queued and in-flight reads'}},
            {'node_type': 'memory-planning', 'role': 'changed', 'why': 'Optimize decode workspace allocator.',
             'change': {'takes': "the budget and the operator's limits", 'gives': 'sizes for caches, state pools and work areas'}},
            {'node_type': 'draft-proposal', 'role': 'changed', 'why': 'Add speculative draft token proposal.',
             'change': {'form_added': 'a draft head of the model', 'gives': 'proposed tokens'}},
            {'node_type': 'expert-cache', 'role': 'relied_on', 'why': 'Cache hot MoE experts on GPU.'},
            {'node_type': 'configuration', 'role': 'relied_on', 'why': 'Expose opt-out switches for expert-fetch, storage-reader, memory-planning, and draft-proposal.'},
        ]},
        'arms': {
            'list': [
                {'id': 'stock', 'role': 'stock', 'settings': 'Upstream llama.cpp at 9048bad8 on Uniform IQ2_XS.'},
                {'id': 'parent', 'role': 'parent', 'settings': f'Run 1 winning tree at {RUN1_COMMIT}.'},
                {'id': 'cand_lane1', 'role': 'candidate', 'settings': 'Run 2 Lane 1 (expert-fetch + storage-reader) on Run 1 parent.'},
                {'id': 'cand_lane2', 'role': 'candidate', 'settings': 'Run 2 Lane 2 (memory-planning + draft-proposal) on Run 1 parent.'},
            ],
            'held_equal': ['Uniform IQ2_XS pack', 'tpc-spark-001', 'ctx=4096 greedy'],
            'recorded_settings': ['parent commit', 'expert-fetch & storage-reader', 'memory-planning & draft-proposal'],
        },
        'obligations': _change_obligations(
            ['cand_lane1', 'cand_lane2', 'parent', 'stock'],
            cand_arm='cand_lane1',
            part_desc='expert-fetch, storage-reader, memory-planning, and draft-proposal',
            extra_dep=['N-desc'],
        ),
        'extra_needs': [{
            'id': 'N-desc', 'need': 'description',
            'says': f'Re-extract engine description at {RUN1_COMMIT[:8]}.',
            'met': False, 'owner': 'engine inventory owner',
            'settled_by': f'Extract inventory at {RUN1_COMMIT[:8]}.',
        }],
    }


def _run3_decision() -> dict[str, Any]:
    pack_arms = ['cand_gate_up_mxfp4', 'cand_bpw25', 'cand_down_iq3', 'ref_iq2xs']
    return {
        'schema': 'intent.decision/1',
        'request_id': 'run3-staged-packs',
        'objective': {'kind': 'characterize', 'in_target_terms': {'requirements': ['c-decode']}},
        'scope': {'parts': [
            {'node_type': 'model-loading', 'role': 'relied_on', 'why': 'Load each staged GGUF quant pack without editing engine source.'},
            {'node_type': 'memory-planning', 'role': 'relied_on', 'why': 'Budget resident weights and KV cache within 108 GB across packs.'},
            {'node_type': 'configuration', 'role': 'relied_on', 'why': 'Select staged pack path per arm without source edits.'},
            {'node_type': 'layer-compute', 'role': 'relied_on', 'why': 'Execute built engine decode across verified GGUF quant packs.'},
        ]},
        'arms': {
            'list': [
                {'id': 'ref_iq2xs', 'role': 'cross_quant_reference', 'pack_id': 'uniform-iq2-xs', 'settings': 'Built Run 2 engine running verified Uniform IQ2_XS cross-quant reference pack.'},
                {'id': 'cand_gate_up_mxfp4', 'role': 'candidate', 'pack_id': 'headroom-gate-up-mxfp4', 'settings': 'Built Run 2 engine running headroom-gate-up-mxfp4.'},
                {'id': 'cand_bpw25', 'role': 'candidate', 'pack_id': 'bpw25', 'settings': 'Built Run 2 engine running 3-shard bpw25 pack.'},
                {'id': 'cand_down_iq3', 'role': 'candidate', 'pack_id': 'headroom-down-iq3', 'settings': 'Built Run 2 engine running headroom-down-iq3.'},
            ],
            'held_equal': ['Run 2 engine binary', 'tpc-spark-001 hardware', 'ctx=4096 seed=1234 greedy'],
            'recorded_settings': ['pack manifest_sha256', 'shard sha256s', 'built binary digest'],
        },
        'obligations': [
            {'id': 'O1', 'form': 'provide',
             'statement': 'Collect measurement evidence across staged packs for model-loading, memory-planning, configuration, and layer-compute.',
             'from': {'origin': 'kind', 'item': 'EVIDENCE'}, 'arms': pack_arms,
             'deliverable': {'kind': 'evidence', 'per_arm': True, 'verifies': ['c-mem', 'c-context', 'c-ttft', 'c-decode', 'c-peak']},
             'judged_by': 'inspection', 'verdict': {'rule': 'Measured telemetry exists for ref_iq2xs and all 3 staged candidate packs.', 'instrument': 'bench runner'}},
            {'id': 'O2', 'form': 'report', 'statement': 'Report whether built Run 2 engine loads every staged pack and completes the workload.',
             'from': {'origin': 'kind', 'item': 'CHAR-COMPLETES'}, 'observe': 'load success and completion across pack arms',
             'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'none': 'Characterization reports completion boundary across all pack arms.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O1']},
            {'id': 'O3', 'form': 'report', 'statement': 'Report spread across repeated runs of ref_iq2xs and bit-exact repeatability.',
             'from': {'origin': 'kind', 'item': 'CHAR-REPEAT'}, 'observe': 'run-to-run decode variance on ref_iq2xs',
             'arms': ['ref_iq2xs'], 'judged_by': 'measurement',
             'verdict': {'none': 'Characterization reports repeat spread on ref_iq2xs.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O1']},
            {'id': 'O4', 'form': 'report', 'statement': 'Report c-decode steady-state tok/s across staged packs vs ref_iq2xs.',
             'from': {'origin': 'kind', 'item': 'CHAR-REPORT', 'requirement': 'c-decode'}, 'observe': 'c-decode tok/s across packs',
             'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'none': 'c-decode is characterized across staged packs.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O1']},
            {'id': 'O5', 'form': 'bound', 'statement': 'Check c-mem within 108 GB limit across every pack arm.',
             'from': {'origin': 'target_requirement', 'requirement': 'c-mem', 'as': 'guard'},
             'bound': {'relation': 'at_most', 'basis': 'absolute', 'quantity': 'memory_budget'},
             'observe': 'c-mem cgroup peak GB', 'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'rule': 'Every pack arm stays <= 108 GB binary.', 'instrument': 'cgroup monitor'}, 'depends_on': ['O1']},
            {'id': 'O6', 'form': 'bound', 'statement': 'Check c-context >= 4096 tokens across every pack arm.',
             'from': {'origin': 'target_requirement', 'requirement': 'c-context', 'as': 'guard'},
             'bound': {'relation': 'at_least', 'basis': 'absolute', 'quantity': 'context_length'},
             'observe': 'configured context tokens', 'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'rule': 'Every pack arm runs with ctx >= 4096 tokens.', 'instrument': 'engine config'}, 'depends_on': ['O1']},
            {'id': 'O7', 'form': 'report', 'statement': 'Report c-ttft ms across staged pack arms.',
             'from': {'origin': 'target_requirement', 'requirement': 'c-ttft', 'as': 'report'},
             'observe': 'c-ttft ms across pack arms', 'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'none': 'c-ttft is report-only in target.', 'who_could': 'project owner', 'instrument': 'bench runner'}, 'depends_on': ['O1']},
            {'id': 'O8', 'form': 'report', 'statement': 'Report c-peak unified memory across staged pack arms.',
             'from': {'origin': 'target_requirement', 'requirement': 'c-peak', 'as': 'report'},
             'observe': 'c-peak unified memory across pack arms', 'arms': pack_arms, 'judged_by': 'measurement',
             'verdict': {'none': 'c-peak is report-only in target.', 'who_could': 'project owner', 'instrument': 'memory monitor'}, 'depends_on': ['O1']},
        ],
    }


async def test_run1_uniform_iq2xs_normal_admission_and_planner_projection(tmp_path: Path) -> None:
    run_dir = tmp_path / 'run1'
    res = await intent_compiler.compile_intent(
        RUN1_PROMPT,
        run_dir,
        slug='run1-iq2xs',
        target=TARGET_IQ2XS,
        repo=REPO_URL,
        revision=STOCK_REV,
        physical_target='tpc-spark-001',
        stock_report_ref=STOCK_REP,
        shared_stock_policy=SHARED_POLICY,
        delivery_mode='source_only',
        delivery_count=1,
        invoke=_stub_yaml_invoke(_run1_decision()),
        rounds=1,
    )
    raw = (run_dir / 'contract.yaml').read_bytes()
    cdoc = yaml.safe_load(raw.decode('utf-8'))
    digests = req.contract_digest(cdoc, raw_yaml=raw)
    status = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))

    for obj in (res, status):
        assert obj['state'] == 'succeeded'
        assert obj['schema'] == 'intent.contract/2'
        assert obj['disposition'] == 'resolved'
        assert obj['contract_path'] == 'contract.yaml'
        assert obj['contract_sha256'] == hashlib.sha256(raw).hexdigest() == digests['raw_sha256']
        assert obj['canonical_contract_sha256'] == digests['canonical_sha256']
        assert obj['planner_compatible'] is True
        assert obj['planner_problems'] == []
        assert obj['grounding_problems'] == []

    completed = [e for e in _read_events(run_dir) if e['event'] == 'intent.completed'][-1]
    assert completed['schema'] == 'factory.footage/1'
    c_pay = completed['payload']
    assert c_pay['schema'] == 'intent.contract/2'
    assert c_pay['disposition'] == 'resolved'
    assert c_pay['contract_sha256'] == res['contract_sha256']
    assert c_pay['canonical_contract_sha256'] == res['canonical_contract_sha256']
    assert c_pay['grounding_problems'] == []

    mdl = cdoc['subject']['model']
    assert cdoc['objective']['request'] == RUN1_PROMPT
    assert mdl['pack_id'] == 'uniform-iq2-xs'
    assert mdl['pack_manifest_sha256'] == IQ2XS_MANIFEST_SHA
    assert [(f['name'], f['sha256']) for f in mdl['files']] == list(IQ2XS_SHARDS)
    assert cdoc['subject']['machine']['physical_target'] == 'tpc-spark-001'
    assert cdoc['delivery'] == {'mode': 'source_only', 'min_deliveries': 1, 'max_deliveries': 1, 'distinct': True}
    assert len(cdoc['objective']['features']) == 3
    assert all(f.get('default_on') is True and f.get('opt_out') for f in cdoc['objective']['features'])
    assert cdoc['measurement']['stock_report_ref']['sha256'] == STOCK_REP['sha256']
    assert cdoc['measurement']['shared_stock_policy']['mode'] == 'reuse_when_matching'

    assert req.problems(cdoc) == []
    assert req.grounding_problems(cdoc, expected_digest=res['contract_sha256'], raw_yaml=raw) == []
    admission = ai_planner.admit_contract(cdoc, expected_contract_digest=res['contract_sha256'], raw_contract_yaml=raw)
    assert admission['admitted'] is True
    assert admission['contract_digest'] == digests['digest']

    catalog = plan_catalog.load()
    sel = plan_select.context(cdoc, catalog)
    assert sel['cc_resolution']['resolved_capsules'] == [
        'memory.build_prefix_state_cache',
        'engine.build_expert_weight_cache',
        'backend.build_quantized_matmul_kernel',
    ]
    assert sel['missing_capabilities'] == []

    graph_doc, plan, _, _ = plan_compile.compile_plan_with_resolution(_run1_ir(), sel, cdoc, catalog=catalog)
    probs, warns = plan_checks.run(graph_doc, plan, cdoc, catalog, contract=cdoc)
    assert probs == [] and warns == []
    integrate_nodes = [n for n in graph_doc['nodes'] if n.get('kind') == 'integrate' and n.get('ccs')]
    assert all('factory.source_workbench' in [c['cc'] for c in (n.get('ccs') or [])] for n in integrate_nodes)
    ccs = [c['cc'] for n in integrate_nodes for c in (n.get('ccs') or []) if c['cc'] != 'factory.source_workbench']
    assert ccs == [
        'memory.build_prefix_state_cache',
        'engine.build_expert_weight_cache',
        'backend.build_quantized_matmul_kernel',
    ]
    preds = {n['node_id']: n.get('predecessors') or [] for n in graph_doc['nodes']}
    assert 'inspect_engine' in preds['build_prefix']
    assert 'build_prefix' in preds['build_expert_cache']
    assert 'build_expert_cache' in preds['build_matmul']
    assert 'build_matmul' in preds['combine_source']
    assert 'combine_source' in preds['deliver_source']
    tla_src = tla_graph.render_graph_tla(graph_doc, cdoc, plan)
    assert 'deliver_source' in tla_src and 'build_matmul' in tla_src
    _assert_no_host_paths(run_dir, ('status.json', 'contract.yaml', 'ground.yaml', 'footage.jsonl', 'rounds/1/prompt.txt'))


@needs_tlc
async def test_run1_real_synthesize_with_tlc(tmp_path: Path) -> None:
    c_dir = tmp_path / 'compile'
    res = await intent_compiler.compile_intent(
        RUN1_PROMPT, c_dir, slug='run1-synth', target=TARGET_IQ2XS, repo=REPO_URL, revision=STOCK_REV,
        physical_target='tpc-spark-001', stock_report_ref=STOCK_REP, shared_stock_policy=SHARED_POLICY,
        delivery_mode='source_only', delivery_count=1, invoke=_stub_yaml_invoke(_run1_decision('run1-synth')), rounds=1,
    )
    raw = (c_dir / 'contract.yaml').read_bytes()
    cdoc = yaml.safe_load(raw.decode('utf-8'))
    p_res = await ai_planner.synthesize(
        cdoc, tmp_path / 'plan', invoke=_stub_json_invoke(_run1_ir()), rounds=1,
        expected_contract_digest=res['contract_sha256'], raw_contract_yaml=raw,
    )
    assert p_res['state'] == 'succeeded'
    graph = json.loads((tmp_path / 'plan' / 'graph.json').read_text(encoding='utf-8'))
    assert [c['cc'] for n in graph['nodes'] if n['kind'] == 'integrate' for c in n['check']['ccs']] == [
        'memory.build_prefix_state_cache',
        'engine.build_expert_weight_cache',
        'backend.build_quantized_matmul_kernel',
    ]


async def test_run2_identical_prompt_with_separate_provenance_and_2_lanes(tmp_path: Path) -> None:
    past_ctx = intent_compiler.build_past_run_context(
        parent_run='run-1',
        parent_revision=RUN1_COMMIT,
        parent_tree=RUN1_TREE,
        mode='source_only',
        stock_report_ref=STOCK_REP,
        reference_report=RUN1_REP,
        shared_stock_policy=SHARED_POLICY,
        delivery_mode='source_only',
        delivery_count=2,
        physical_target='tpc-spark-001',
    )
    assert 'parent_run=run-1' in past_ctx and RUN1_COMMIT in past_ctx and 'reuse_when_matching' in past_ctx
    assert intent_compiler.build_past_run_context() == ''
    prompt_with_ctx = intent_compiler.build_prompt('intent_target: uniform-iq2-xs\n', 'types: []\n', past_context=past_ctx)
    assert past_ctx in prompt_with_ctx

    # (a) Identical plain-string prompt + separate Run 2 kwargs surviving ground -> prompt -> contract -> admit_contract.
    prompts_seen: list[str] = []
    d_str = tmp_path / 'run2_plain'
    res_str = await intent_compiler.compile_intent(
        RUN1_PROMPT,
        d_str,
        slug='run2-plain',
        target=TARGET_IQ2XS,
        repo=REPO_URL,
        parent_run='run-1',
        parent_revision=RUN1_COMMIT,
        parent_tree=RUN1_TREE,
        parent_report_ref=RUN1_REP,
        mode='source_only',
        reference_report=STOCK_REP,
        stock_report_ref=STOCK_REP,
        shared_stock_policy=SHARED_POLICY,
        physical_target='tpc-spark-001',
        delivery_mode='source_only',
        delivery_count=2,
        past_context=past_ctx,
        invoke=_stub_yaml_invoke(_run2_decision(), prompts_seen),
        rounds=1,
    )
    assert res_str['state'] == 'succeeded'
    assert res_str['planner_compatible'] is True
    assert past_ctx in prompts_seen[0]
    assert past_ctx in (d_str / 'rounds/1/prompt.txt').read_text(encoding='utf-8')
    raw_str = (d_str / 'contract.yaml').read_bytes()
    c_str = yaml.safe_load(raw_str.decode('utf-8'))
    assert c_str['objective']['request'] == RUN1_PROMPT
    assert c_str['provenance']['parent']['run_id'] == 'run-1'
    assert c_str['provenance']['parent']['commit'] == RUN1_COMMIT
    assert c_str['provenance']['parent']['tree'] == RUN1_TREE
    assert c_str['delivery'] == {'mode': 'source_only', 'min_deliveries': 2, 'max_deliveries': 2, 'distinct': True}
    assert ai_planner.admit_contract(c_str, expected_contract_digest=res_str['contract_sha256'], raw_contract_yaml=raw_str)['admitted'] is True

    # (b) Stacked Run 2 carrying stock_revision for H2 lineage check -> 2 independent lanes, 4 CC builders, Option B locks.
    d_lanes = tmp_path / 'run2_lanes'
    r2_input = {
        'id': 'run2-iq2xs-2lanes',
        'description': RUN1_PROMPT,
        'target': {'model': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS', 'hardware': 'NVIDIA DGX Spark'},
        'source': {'engine': 'llama.cpp', 'repository': REPO_URL, 'revision': RUN1_COMMIT, 'stock_revision': STOCK_REV},
        'provenance': {'stock_revision': STOCK_REV},
    }
    res_lanes = await intent_compiler.compile_intent(
        r2_input, d_lanes, slug='run2-iq2xs-2lanes', target=TARGET_IQ2XS, repo=REPO_URL,
        parent_run='run-1', parent_revision=RUN1_COMMIT, parent_tree=RUN1_TREE, parent_report_ref=RUN1_REP,
        stock_report_ref=STOCK_REP, shared_stock_policy=SHARED_POLICY, physical_target='tpc-spark-001',
        mode='source_only', delivery_mode='source_only', delivery_count=2,
        invoke=_stub_yaml_invoke(_run2_decision()), rounds=1,
    )
    assert res_lanes['state'] == 'succeeded'
    assert 'parent_run=run-1' in (d_lanes / 'rounds/1/prompt.txt').read_text(encoding='utf-8')
    raw_lanes = (d_lanes / 'contract.yaml').read_bytes()
    c_lanes = yaml.safe_load(raw_lanes.decode('utf-8'))
    assert c_lanes['objective']['request'] == RUN1_PROMPT
    assert ai_planner.admit_contract(c_lanes, expected_contract_digest=res_lanes['contract_sha256'], raw_contract_yaml=raw_lanes)['admitted'] is True

    catalog = plan_catalog.load()
    sel = plan_select.context(c_lanes, catalog)
    assert sel['cc_resolution']['resolved_capsules'] == [
        'routing.build_expert_demand_predictor',
        'engine.build_expert_fill',
        'memory.build_workspace_allocator',
        'decode.build_speculative_decoder',
    ]
    assert sel['missing_capabilities'] == []
    ir2 = {
        'format': 'factory.plan-ir/1',
        'preflight': [
            {'part': 'allocator', 'add': False, 'why': 'Workspace allocator enforces the 108 GB limit.'},
            {'part': 'decoder', 'add': False, 'why': 'Speculative verifier enforces exact token equivalence.'},
        ],
        'steps': [
            {'id': 'inspect_parent', 'kind': 'inspect', 'objective': 'Inspect Run 1 parent tree.', 'depends_on': []},
            {'id': 'lane1_pred', 'kind': 'integrate', 'parts': ['expert-fetch'], 'branch': 'cand_lane1', 'arm': 'cand_lane1', 'objective': 'Build predictor on lane 1.', 'depends_on': ['inspect_parent']},
            {'id': 'lane1_fill', 'kind': 'integrate', 'parts': ['storage-reader'], 'branch': 'cand_lane1', 'arm': 'cand_lane1', 'objective': 'Build async fill on lane 1.', 'depends_on': ['lane1_pred']},
            {'id': 'deliver_lane1', 'kind': 'deliver', 'branch': 'cand_lane1', 'arm': 'cand_lane1', 'objective': 'Deliver lane 1.', 'depends_on': ['lane1_fill']},
            {'id': 'lane2_ws', 'kind': 'integrate', 'parts': ['memory-planning'], 'branch': 'cand_lane2', 'arm': 'cand_lane2', 'objective': 'Build allocator on lane 2.', 'depends_on': ['inspect_parent']},
            {'id': 'lane2_spec', 'kind': 'integrate', 'parts': ['draft-proposal'], 'branch': 'cand_lane2', 'arm': 'cand_lane2', 'objective': 'Build speculative decoder on lane 2.', 'depends_on': ['lane2_ws']},
            {'id': 'deliver_lane2', 'kind': 'deliver', 'branch': 'cand_lane2', 'arm': 'cand_lane2', 'objective': 'Deliver lane 2.', 'depends_on': ['lane2_spec']},
        ],
    }
    graph_doc, plan, drv, _ = plan_compile.compile_plan_with_resolution(ir2, sel, c_lanes, catalog=catalog)
    probs, _ = plan_checks.run(graph_doc, plan, c_lanes, catalog, contract=c_lanes)
    assert probs == []
    ccs_by_node = {
        n['node_id']: [c['cc'] for c in (n.get('ccs') or []) if c['cc'] != 'factory.source_workbench']
        for n in graph_doc['nodes']
        if n.get('kind') == 'integrate'
    }
    assert all(
        'factory.source_workbench' in [c['cc'] for c in (n.get('ccs') or [])]
        for n in graph_doc['nodes']
        if n.get('kind') == 'integrate'
    )
    assert ccs_by_node == {
        'lane1_pred': ['routing.build_expert_demand_predictor'],
        'lane1_fill': ['engine.build_expert_fill'],
        'lane2_ws': ['memory.build_workspace_allocator'],
        'lane2_spec': ['decode.build_speculative_decoder'],
    }
    preds2 = {n['node_id']: n.get('predecessors') or [] for n in graph_doc['nodes']}
    assert 'lane1_pred' in preds2['lane1_fill'] and 'lane2_ws' not in preds2['lane1_fill']
    assert 'lane2_ws' in preds2['lane2_spec'] and 'lane1_pred' not in preds2['lane2_spec']
    tla_src = tla_graph.render_graph_tla(graph_doc, c_lanes, plan)
    assert '"checkout:cand_lane1"' in tla_src and '"checkout:cand_lane2"' in tla_src
    assert any('checkout:cand_lane1' in str(d) for d in drv)


async def test_run3_three_verified_staged_packs_and_unknown_pack_clarification(tmp_path: Path) -> None:
    d3 = tmp_path / 'run3'
    res3 = await intent_compiler.compile_intent(
        RUN3_PROMPT,
        d3,
        slug='run3-staged-packs',
        target=TARGET_IQ2XS,
        repo=REPO_URL,
        parent_run='run-2',
        parent_revision=RUN2_COMMIT,
        parent_tree=RUN2_TREE,
        parent_report_ref=RUN2_REP,
        stock_report_ref=STOCK_REP,
        shared_stock_policy=SHARED_POLICY,
        packs=['headroom-gate-up-mxfp4', {'recipe': 'bpw25', 'label': 'Treatment B', 'arm': 'cand_bpw25'}, 'headroom-down-iq3'],
        reference_pack={'pack_id': 'uniform-iq2-xs', 'label': 'Reference A', 'arm': 'ref_iq2xs'},
        physical_target='tpc-spark-001',
        delivery_mode='built',
        delivery_count=3,
        invoke=_stub_yaml_invoke(_run3_decision()),
        rounds=1,
    )
    assert res3['state'] == 'succeeded'
    assert res3['planner_compatible'] is True
    raw3 = (d3 / 'contract.yaml').read_bytes()
    c3 = yaml.safe_load(raw3.decode('utf-8'))

    mdl = c3['subject']['model']
    staged = {p['pack_id']: p for p in mdl['packs']}
    assert set(staged) == set(STAGED_PACK_EXPECTATIONS)
    for pid, (exp_manifest, exp_files) in STAGED_PACK_EXPECTATIONS.items():
        assert staged[pid]['manifest_sha256'] == exp_manifest
        assert [(f['name'], f['sha256']) for f in staged[pid]['files']] == exp_files

    assert staged['bpw25']['arm'] == 'cand_bpw25' and staged['bpw25']['label'] == 'Treatment B'
    ref_p = mdl['reference_pack']
    assert ref_p['arm'] == 'ref_iq2xs' and ref_p['label'] == 'Reference A'
    assert ref_p['pack_id'] == 'uniform-iq2-xs'
    assert ref_p['manifest_sha256'] == IQ2XS_MANIFEST_SHA
    assert [(f['name'], f['sha256']) for f in ref_p['files']] == list(IQ2XS_SHARDS)
    assert c3['delivery'] == {'mode': 'built', 'min_deliveries': 3, 'max_deliveries': 3, 'distinct': True}

    assert ai_planner.admit_contract(c3, expected_contract_digest=res3['contract_sha256'], raw_contract_yaml=raw3)['admitted'] is True
    catalog = plan_catalog.load()
    sel3 = plan_select.context(c3, catalog)
    assert sel3['no_code_change'] is True
    assert sel3['cc_resolution']['resolved_capsules'] == []
    ir3 = {
        'format': 'factory.plan-ir/1',
        'steps': [
            {'id': 'inspect_packs', 'kind': 'inspect', 'objective': 'Verify built Run 2 binary and pack manifests.', 'depends_on': []},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Package prebuilt Run 2 binary without source edits.', 'depends_on': ['inspect_packs']},
            {'id': 'deliver_gate_up', 'kind': 'deliver', 'arm': 'cand_gate_up_mxfp4', 'pack': 'headroom-gate-up-mxfp4', 'objective': 'Deliver headroom-gate-up-mxfp4 comparison.', 'depends_on': ['build_candidate']},
            {'id': 'deliver_bpw25', 'kind': 'deliver', 'arm': 'cand_bpw25', 'pack': 'bpw25', 'objective': 'Deliver bpw25 comparison.', 'depends_on': ['build_candidate']},
            {'id': 'deliver_down_iq3', 'kind': 'deliver', 'arm': 'cand_down_iq3', 'pack': 'headroom-down-iq3', 'objective': 'Deliver headroom-down-iq3 comparison.', 'depends_on': ['build_candidate']},
        ],
    }
    graph3, plan3, _, _ = plan_compile.compile_plan_with_resolution(ir3, sel3, c3, catalog=catalog)
    probs3, _ = plan_checks.run(graph3, plan3, c3, catalog, contract=c3)
    assert probs3 == []

    # Unrecognized Run 3 pack fails closed before LLM or Planner.
    calls: list[str] = []
    d_bad = tmp_path / 'run3_unknown_pack'
    res_bad = await intent_compiler.compile_intent(
        RUN3_PROMPT, d_bad, slug='run3-unknown-pack', target=TARGET_IQ2XS,
        packs=['headroom-nonexistent-pack'], invoke=_stub_yaml_invoke(_run3_decision(), calls), rounds=1,
    )
    assert calls == []
    assert res_bad['state'] == 'clarification_required'
    assert res_bad['disposition'] == 'clarification_required'
    assert res_bad['planner_compatible'] is False
    assert res_bad['contract_path'] is None
    assert res_bad['contract_sha256'] is None
    assert res_bad['clarification']['kind'] == 'unknown_pack'
    assert (d_bad / 'clarification.json').is_file()
    assert [e for e in _read_events(d_bad) if e['event'] == 'intent.clarification_required']
    _assert_no_host_paths(d_bad, ('clarification.json', 'status.json', 'footage.jsonl'))


@pytest.mark.parametrize(
    'slug,prompt,bad_target,misbound_model_name',
    [
        ('muse-misbind', 'Optimize Muse 1.2B NVFP4 decode on DGX Spark.', TARGET_MXFP4, 'Muse-Spark-Open-816B-A42B-NVFP4'),
        ('mimo-pro-misbind', 'Optimize MiMo-V2-Pro inference throughput on DGX Spark.', None, 'Muse-Spark-Open-816B-A42B-NVFP4'),
    ],
)
async def test_negative_misbinding_clarification_before_planner_and_planner_refusal(
    tmp_path: Path, slug: str, prompt: str, bad_target: str | None, misbound_model_name: str
) -> None:
    calls: list[str] = []
    d_comp = tmp_path / f'{slug}_compile'
    res = await intent_compiler.compile_intent(
        prompt, d_comp, slug=slug, target=bad_target, invoke=_stub_yaml_invoke(_run1_decision(), calls), rounds=1,
    )
    assert calls == []
    assert res['state'] == 'clarification_required'
    assert res['disposition'] == 'clarification_required'
    assert res['clarification']['kind'] == 'model_mismatch'
    assert res['ambiguous_fields']
    assert res['possible_bindings']
    assert res['questions']
    assert res['planner_compatible'] is False
    assert res['contract_path'] is None
    assert res['contract_sha256'] is None
    assert (d_comp / 'clarification.json').is_file()
    assert not (d_comp / 'contract.yaml').exists()
    events = [e for e in _read_events(d_comp) if e['event'] == 'intent.clarification_required']
    assert len(events) == 1
    _assert_no_host_paths(d_comp, ('clarification.json', 'status.json', 'footage.jsonl'))

    # Independent Stage 2 defense-in-depth: a misbound contract presented to Planner is refused cleanly.
    ex_path = Path('system-ontology/compiler/examples/muse-nvfp4-preload/contract.yaml')
    bad_contract = yaml.safe_load(ex_path.read_text(encoding='utf-8'))
    if 'Muse' in prompt:
        bad_contract['objective']['request'] = 'Optimize MiMo-V2.6-Flash MXFP4 inference throughput on DGX Spark.'
        bad_contract['subject']['model']['name'] = misbound_model_name
    else:
        bad_contract['objective']['request'] = 'Optimize MiMo-V2-Pro inference throughput on DGX Spark.'
        bad_contract['subject']['model']['name'] = 'MiMo-V2.6-Flash MXFP4'
    raw_bad = yaml.safe_dump(bad_contract, sort_keys=False).encode('utf-8')
    digest_bad = hashlib.sha256(raw_bad).hexdigest()

    refusal = ai_planner.admit_contract(bad_contract, expected_contract_digest=digest_bad, raw_contract_yaml=raw_bad)
    assert refusal['admitted'] is False
    assert refusal['next_owner'] == 'intent_compiler'
    assert refusal['next_issue'] == '#134'
    assert any(r.get('code') == 'model_binding_conflict' and r.get('issue_ref') == '#134' for r in refusal['reasons'])

    d_plan = tmp_path / f'{slug}_plan'
    p_res = await ai_planner.synthesize(
        bad_contract, d_plan, invoke=_stub_json_invoke(_run1_ir()), rounds=1,
        expected_contract_digest=digest_bad, raw_contract_yaml=raw_bad,
    )
    assert p_res['state'] == 'rejected'
    assert p_res['handoff_state'] == 'blocked'
    assert p_res['next_owner'] == 'intent_compiler'
    assert p_res['next_issue'] == '#134'
    assert any(r.get('code') == 'model_binding_conflict' and r.get('issue_ref') == '#134' for r in p_res['refusal']['reasons'])
    assert not (d_plan / 'graph.json').exists()


async def test_bare_mimo_v26_flash_ambiguity_then_resolved_iq2xs_handoff(tmp_path: Path) -> None:
    calls: list[str] = []
    d_ambig = tmp_path / 'ambig'
    r_ambig = await intent_compiler.compile_intent(
        'Improve MiMo-V2.6-Flash inference speed on DGX Spark.',
        d_ambig, slug='mimo-bare-ambig', invoke=_stub_yaml_invoke(_run1_decision(), calls), rounds=1,
    )
    assert calls == []
    assert r_ambig['state'] == 'clarification_required'
    assert r_ambig['disposition'] == 'clarification_required'
    assert r_ambig['clarification']['kind'] == 'ambiguous_target'
    targets = {b.get('target_id') for b in r_ambig['possible_bindings']}
    assert TARGET_MXFP4 in targets and TARGET_IQ2XS in targets
    assert r_ambig['contract_path'] is None

    # Second revision resolves target to Uniform IQ2_XS -> succeeds & Planner admits.
    d_res = tmp_path / 'resolved'
    r_res = await intent_compiler.compile_intent(
        RUN1_PROMPT, d_res, slug='mimo-iq2xs-resolved', target=TARGET_IQ2XS, repo=REPO_URL, revision=STOCK_REV,
        physical_target='tpc-spark-001', stock_report_ref=STOCK_REP, shared_stock_policy=SHARED_POLICY,
        delivery_mode='source_only', delivery_count=1, invoke=_stub_yaml_invoke(_run1_decision('mimo-iq2xs-resolved')), rounds=1,
    )
    assert r_res['state'] == 'succeeded' and r_res['disposition'] == 'resolved'
    raw = (d_res / 'contract.yaml').read_bytes()
    cdoc = yaml.safe_load(raw.decode('utf-8'))
    assert ai_planner.admit_contract(cdoc, expected_contract_digest=r_res['contract_sha256'], raw_contract_yaml=raw)['admitted'] is True


async def test_planner_refuses_digest_mismatch(tmp_path: Path) -> None:
    d_c = tmp_path / 'compile'
    res = await intent_compiler.compile_intent(
        RUN1_PROMPT, d_c, slug='run1-digest-check', target=TARGET_IQ2XS, repo=REPO_URL, revision=STOCK_REV,
        physical_target='tpc-spark-001', stock_report_ref=STOCK_REP, shared_stock_policy=SHARED_POLICY,
        delivery_mode='source_only', delivery_count=1, invoke=_stub_yaml_invoke(_run1_decision('run1-digest-check')), rounds=1,
    )
    raw = (d_c / 'contract.yaml').read_bytes()
    cdoc = yaml.safe_load(raw.decode('utf-8'))
    bad_digest = '0' * 64
    assert bad_digest != res['contract_sha256']

    refusal = ai_planner.admit_contract(cdoc, expected_contract_digest=bad_digest, raw_contract_yaml=raw)
    assert refusal['admitted'] is False
    assert refusal['next_owner'] == 'intent_compiler'
    assert refusal['next_issue'] == '#134'
    assert any(r.get('code') == 'digest_mismatch' for r in refusal['reasons'])

    d_p = tmp_path / 'plan_bad_digest'
    p_res = await ai_planner.synthesize(
        cdoc, d_p, invoke=_stub_json_invoke(_run1_ir()), rounds=1,
        expected_contract_digest=bad_digest, raw_contract_yaml=raw,
    )
    assert p_res['state'] == 'rejected'
    assert p_res['handoff_state'] == 'blocked'
    assert any(r.get('code') == 'digest_mismatch' and r.get('issue_ref') == '#134' for r in p_res['refusal']['reasons'])
    assert not (d_p / 'graph.json').exists()


def test_separate_four_lane_offline_fanout_fixture_projects_cleanly() -> None:
    doc4 = {
        'schema': 'intent.contract/2',
        'contract': {'id': 'fanout-4lanes-offline', 'version': 1, 'disposition': 'resolved', 'state': 'verified'},
        'objective': {
            'kind': 'change',
            'request': 'Evaluate four independent source optimization lanes across uniform-iq2-xs on Spark.',
            'in_target_terms': {'changes': [
                {'part': 'prefix-reuse'}, {'part': 'expert-cache'}, {'part': 'layer-compute'}, {'part': 'memory-planning'},
            ]},
        },
        'subject': {
            'engine': {'name': 'llama.cpp', 'repository': REPO_URL, 'revision': STOCK_REV, 'stock_revision': STOCK_REV},
            'model': {
                'name': 'MiMo-V2.6-Flash-MOPD Uniform IQ2_XS',
                'pack_id': 'uniform-iq2-xs',
                'quant': 'IQ2_XS',
                'pack_manifest_sha256': IQ2XS_MANIFEST_SHA,
                'files': [{'name': n, 'sha256': s} for n, s in IQ2XS_SHARDS],
            },
            'machine': {'name': 'NVIDIA DGX Spark', 'hardware': 'NVIDIA DGX Spark', 'physical_target': 'tpc-spark-001'},
        },
        'scope': {'means': 'named', 'acted_through_status': f'derived at {STOCK_REV[:8]}', 'parts': [
            {'node_type': 'prefix-reuse', 'role': 'changed', 'why': 'Lane 1 prefix KV state cache.'},
            {'node_type': 'expert-cache', 'role': 'changed', 'why': 'Lane 2 MoE expert weight cache.'},
            {'node_type': 'layer-compute', 'role': 'changed', 'why': 'Lane 3 IQ2_XS quantized matmul CUDA decode kernel.'},
            {'node_type': 'memory-planning', 'role': 'changed', 'why': 'Lane 4 decode workspace allocator.'},
        ]},
        'delivery': {'mode': 'source_only', 'min_deliveries': 4, 'max_deliveries': 4, 'distinct': True},
        'measurement': {
            'arms': [
                {'id': 'stock', 'role': 'stock', 'settings': 'Upstream 9048bad8d on Uniform IQ2_XS.'},
                {'id': 'lane_1', 'role': 'candidate', 'settings': 'Prefix KV cache branch.'},
                {'id': 'lane_2', 'role': 'candidate', 'settings': 'Expert weight cache branch.'},
                {'id': 'lane_3', 'role': 'candidate', 'settings': 'Quantized matmul kernel branch.'},
                {'id': 'lane_4', 'role': 'candidate', 'settings': 'Workspace allocator branch.'},
            ],
            'observed': {
                'c-decode': {'quantity': 'decode_rate', 'kind': 'report', 'unit': 'tok/s'},
                'c-mem': {'quantity': 'memory_budget', 'kind': 'pass_fail', 'limit': '108 GB'},
                'c-context': {'quantity': 'context_length', 'kind': 'pass_fail', 'limit': '4096 tokens'},
            },
        },
        'obligations': _change_obligations(['stock', 'lane_1', 'lane_2', 'lane_3', 'lane_4'], cand_arm='lane_1'),
    }
    raw4 = yaml.safe_dump(doc4, sort_keys=False).encode('utf-8')
    digest4 = hashlib.sha256(raw4).hexdigest()
    assert ai_planner.admit_contract(doc4, expected_contract_digest=digest4, raw_contract_yaml=raw4)['admitted'] is True

    catalog = plan_catalog.load()
    sel4 = plan_select.context(doc4, catalog)
    assert sel4['cc_resolution']['resolved_capsules'] == [
        'memory.build_prefix_state_cache',
        'engine.build_expert_weight_cache',
        'backend.build_quantized_matmul_kernel',
        'memory.build_workspace_allocator',
    ]
    ir4 = {
        'format': 'factory.plan-ir/1',
        'preflight': [{'part': 'allocator', 'add': False, 'why': 'Bounded to 108 GB limit.'}],
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect 9048bad8d.', 'depends_on': []},
            {'id': 'l1_build', 'kind': 'integrate', 'parts': ['prefix-reuse'], 'branch': 'lane_1', 'arm': 'lane_1', 'objective': 'Lane 1 prefix cache.', 'depends_on': ['inspect_engine']},
            {'id': 'l1_deliver', 'kind': 'deliver', 'branch': 'lane_1', 'arm': 'lane_1', 'objective': 'Deliver lane 1.', 'depends_on': ['l1_build']},
            {'id': 'l2_build', 'kind': 'integrate', 'parts': ['expert-cache'], 'branch': 'lane_2', 'arm': 'lane_2', 'objective': 'Lane 2 expert cache.', 'depends_on': ['inspect_engine']},
            {'id': 'l2_deliver', 'kind': 'deliver', 'branch': 'lane_2', 'arm': 'lane_2', 'objective': 'Deliver lane 2.', 'depends_on': ['l2_build']},
            {'id': 'l3_build', 'kind': 'integrate', 'parts': ['layer-compute'], 'branch': 'lane_3', 'arm': 'lane_3', 'objective': 'Lane 3 matmul kernel.', 'depends_on': ['inspect_engine']},
            {'id': 'l3_deliver', 'kind': 'deliver', 'branch': 'lane_3', 'arm': 'lane_3', 'objective': 'Deliver lane 3.', 'depends_on': ['l3_build']},
            {'id': 'l4_build', 'kind': 'integrate', 'parts': ['memory-planning'], 'branch': 'lane_4', 'arm': 'lane_4', 'objective': 'Lane 4 workspace allocator.', 'depends_on': ['inspect_engine']},
            {'id': 'l4_deliver', 'kind': 'deliver', 'branch': 'lane_4', 'arm': 'lane_4', 'objective': 'Deliver lane 4.', 'depends_on': ['l4_build']},
        ],
    }
    graph4, plan4, drv4, _ = plan_compile.compile_plan_with_resolution(ir4, sel4, doc4, catalog=catalog)
    probs4, warns4 = plan_checks.run(graph4, plan4, doc4, catalog, contract=doc4)
    assert probs4 == [] and warns4 == []
    integrate4 = [n for n in graph4['nodes'] if n.get('kind') == 'integrate']
    assert all('factory.source_workbench' in [c['cc'] for c in (n.get('ccs') or [])] for n in integrate4)
    assert [c['cc'] for n in integrate4 for c in (n.get('ccs') or []) if c['cc'] != 'factory.source_workbench'] == [
        'memory.build_prefix_state_cache',
        'engine.build_expert_weight_cache',
        'backend.build_quantized_matmul_kernel',
        'memory.build_workspace_allocator',
    ]
    tla4 = tla_graph.render_graph_tla(graph4, doc4, plan4)
    for lane in ('lane_1', 'lane_2', 'lane_3', 'lane_4'):
        assert f'"checkout:{lane}"' in tla4
        assert any(f'checkout:{lane}' in str(d) for d in drv4)


async def test_fail_closed_clarification_with_invoke_none_and_no_llm_env_vars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_PLANNER_MODEL', raising=False)
    assert intent_compiler.default_model_invoke() is ai_planner.codex_invoke

    # Fail-closed clarifications (exit 2) must return cleanly without invoking or resolving any LLM backend.
    called_default = False

    def _forbid_default_invoke():
        nonlocal called_default
        called_default = True
        raise AssertionError('default_model_invoke() must not run before ground settles')

    monkeypatch.setattr(intent_compiler, 'default_model_invoke', _forbid_default_invoke)

    for sub, prompt, target, exp_kind in (
        ('ambig', 'Improve MiMo-V2.6-Flash inference speed on DGX Spark.', None, 'ambiguous_target'),
        ('misbind', 'Optimize MiMo-V2-Pro inference throughput on DGX Spark.', None, 'model_mismatch'),
    ):
        d = tmp_path / sub
        res = await intent_compiler.compile_intent(prompt, d, slug=f'no-env-{sub}', target=target, rounds=1)
        assert res['state'] == 'clarification_required'
        assert res['disposition'] == 'clarification_required'
        assert res['clarification']['kind'] == exp_kind
        assert res['planner_compatible'] is False
        assert res['contract_path'] is None
        assert res['contract_sha256'] is None
        assert (d / 'clarification.json').is_file()
        assert not (d / 'contract.yaml').exists()

    assert called_default is False
