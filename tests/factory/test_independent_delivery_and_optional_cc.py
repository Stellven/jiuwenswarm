"""End-to-end tests for Issue #81 (Day 2 / Phases 4-5) and the shared #75/#76/#81/#82 seam.

Covers:
1. Two independent branches sharing inspect_engine and reusing the SAME CC, declaring Option B
   isolated worktree branches (`branch='variant_a'`, `branch='variant_b'`), delivering `diff` +
   pinned `base` directly without `build_candidate`, proven by real 2-pass TLC and handed off
   to Scheduler (`scheduler_handoff` + `reprove`).
2. Source branch producing both `diff` and weight-pack `evidence` (`converted_pack` /
   `compiled_pack`) delivered directly without `build_candidate`.
3. Explicitly optional missing CC skipped cleanly (known CC binding carried through, visible in
   `cc_resolution.json`, `warnings`, `derivation.json`, and `footage.jsonl`), plus IR handling
   when a step lists both a resolved part and a skipped optional part.
4. Missing required CC still blocks in `awaiting_cc` with `cc_request.json`.
5. Single-deliver + multi-CC `merge` + `build_candidate` regression guard.
6. Shared E2E settlement fixture (`#75` / `#76` / `#81` / `#82`): two source variants from one
   task edit concurrently in separate git worktrees under Option B locks, each delivers straight
   to Lab Manager as soon as ready (with custody receipt bound to its exact delivery node), and
   Lab reports returned in REVERSE order still land on the exact right delivery via
   `lab_collect.collect_pending`.
"""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import (
    ai_planner,
    lab_collect,
    node_contract,
    node_finalize,
    parallel,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_ir,
    plan_select,
    requirements as req,
    scheduler,
    scheduler_handoff,
    tla_check,
    tla_graph,
)
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

REPO_ROOT = Path(__file__).resolve().parents[2]
STAR_CONTRACT_YAML = REPO_ROOT / 'jiuwenswarm' / 'factory' / 'requirements' / 'star-deepseek-v2.contract.yaml'
MUSE_CONTRACT_YAML = REPO_ROOT / 'jiuwenswarm' / 'factory' / 'requirements' / 'muse-q2-ttft-v2.contract.yaml'


def _tlc_ready() -> bool:
    try:
        tla_check.tools()
        return True
    except tla_check.TlaUnavailable:
        return False


needs_tlc = pytest.mark.skipif(not _tlc_ready(), reason='TLC unavailable (Java 11+ and tla2tools.jar required)')


def _star_single_part_contract(*, extra_parts: list[dict] | None = None, revision: str | None = None) -> dict:
    doc = copy.deepcopy(req.load(STAR_CONTRACT_YAML))
    if revision is not None:
        doc['subject']['engine']['revision'] = revision
    doc['scope'] = {
        'means': 'named',
        'parts': [
            {
                'node_type': 'residency-policy',
                'role': 'changed',
                'why': 'Add demand-driven expert weight residency cache to reduce TTFT.',
                'change': {'form_added': 'expert weight cache in host RAM'},
            },
            *(extra_parts or []),
        ],
    }
    doc['objective']['in_target_terms'] = {
        'changes': [
            {'part': 'residency-policy', 'form_added': 'expert weight cache in host RAM'},
        ],
    }
    return doc


def _two_branch_same_cc_ir(*, with_branches: bool = True) -> dict:
    step_a: dict = {
        'id': 'integrate_variant_a',
        'kind': 'integrate',
        'parts': ['residency-policy'],
        'objective': 'Implement residency treatment A (aggressive prefetch threshold).',
        'depends_on': ['inspect_engine'],
    }
    step_b: dict = {
        'id': 'integrate_variant_b',
        'kind': 'integrate',
        'parts': ['residency-policy'],
        'objective': 'Implement residency treatment B (conservative LRU residency cap).',
        'depends_on': ['inspect_engine'],
    }
    deliver_a: dict = {
        'id': 'deliver_variant_a',
        'kind': 'deliver',
        'objective': 'Deliver treatment A source diff and pinned base directly to Lab Manager.',
        'depends_on': ['integrate_variant_a'],
    }
    deliver_b: dict = {
        'id': 'deliver_variant_b',
        'kind': 'deliver',
        'objective': 'Deliver treatment B source diff and pinned base directly to Lab Manager.',
        'depends_on': ['integrate_variant_b'],
    }
    if with_branches:
        step_a['branch'] = 'variant_a'
        step_b['branch'] = 'variant_b'
        deliver_a['branch'] = 'variant_a'
        deliver_b['branch'] = 'variant_b'
    return {
        'format': 'factory.plan-ir/1',
        'preflight': [],
        'steps': [
            {
                'id': 'inspect_engine',
                'kind': 'inspect',
                'objective': 'Inspect pinned engine checkout and model weight layout.',
                'depends_on': [],
            },
            step_a,
            step_b,
            deliver_a,
            deliver_b,
        ],
    }


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ['git', '-C', str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip()


def _init_tiny_engine_repo(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, 'init', '-q')
    (root / 'CMakeLists.txt').write_text(
        'cmake_minimum_required(VERSION 3.10)\nproject(hello C)\nadd_executable(hello main.c)\n',
        encoding='utf-8',
    )
    (root / 'main.c').write_text(
        '#include <stdio.h>\nint main(void){printf("stock\\n");return 0;}\n',
        encoding='utf-8',
    )
    _git(root, 'add', '-A')
    _git(root, '-c', 'user.name=factory-test', '-c', 'user.email=test@factory.local', 'commit', '-q', '-m', 'base')
    return _git(root, 'rev-parse', 'HEAD')


def _lab_task_for_variant(contract_doc: dict, subjects: dict, *, variant_label: str) -> dict:
    arms = [a['id'] for a in contract_doc['arms']]
    cand_arm = arms[-1]
    metric_id = contract_doc['measurement']['primary']
    req_id = contract_doc['workload']['requests'][0]['id']
    return {
        'schema': 'factory.lab-task/1',
        'lab_task_id': f'e2e-{variant_label}',
        'purpose': f'Measure {metric_id} for {variant_label}.',
        'contract': {'id': contract_doc['contract_id']},
        'subjects': subjects,
        'arms': {
            cand_arm: {'subject': 'candidate'},
        },
        'tests': [
            {'id': 'ttft', 'measure': [metric_id], 'arms': [cand_arm], 'requests': [req_id]},
        ],
        'deliverables': {'raw_samples': True, 'files': [{'name': 'samples'}]},
    }


def _lab_report(contract_doc: dict, *, ttft_ms: float, variant_label: str, head_tree: str) -> dict:
    arms = [a['id'] for a in contract_doc['arms']]
    cand_arm = arms[-1]
    metric_id = contract_doc['measurement']['primary']
    metrics_map = contract_doc['measurement']['metrics']
    unit = metrics_map[metric_id]['unit'] if isinstance(metrics_map, dict) else next(m['unit'] for m in metrics_map if m['id'] == metric_id)
    req_id = contract_doc['workload']['requests'][0]['id']
    return {
        'outcome': 'completed',
        'summary': f'Variant {variant_label} measured cleanly.',
        'builds': {'candidate': {'head_tree': head_tree}},
        'results': [
            {'test_id': 'ttft', 'arm': cand_arm, 'request': req_id, 'metric': metric_id, 'unit': unit, 'samples': [ttft_ms, ttft_ms + 0.2]},
        ],
        'checks': [],
        'limits': ['Two repeats in E2E settlement fixture.'],
    }


# ---------------------------------------------------------------------------
# 1. Done-When #1 + #2 + Option B: Two independent branches, same CC, no build_candidate
# ---------------------------------------------------------------------------


@needs_tlc
def test_two_independent_branches_same_cc_deliver_diff_without_build_candidate(tmp_path, monkeypatch):
    cat = plan_catalog.load()
    task_input = _star_single_part_contract()
    sel = plan_select.context(task_input, cat)
    resolved_cc = sel['cc_resolution']['part_to_capsule']['residency-policy']
    assert resolved_cc

    ir = _two_branch_same_cc_ir(with_branches=True)
    assert plan_ir.problems(ir, sel, catalog=cat) == []

    doc, plan, derivation, cc_res = plan_compile.compile_plan_with_resolution(ir, sel, task_input, catalog=cat)
    problems, _warnings = plan_checks.run(doc, plan, task_input, cat)
    assert problems == []

    by_id = {n['node_id']: n for n in doc['nodes']}
    assert set(by_id) == {'inspect_engine', 'integrate_variant_a', 'integrate_variant_b', 'deliver_variant_a', 'deliver_variant_b'}

    # Branch isolation: deliver_variant_a references ONLY integrate_variant_a (+ shared inspect_engine)
    a_refs = {i['from'] for i in by_id['deliver_variant_a']['inputs']}
    b_refs = {i['from'] for i in by_id['deliver_variant_b']['inputs']}
    assert 'integrate_variant_a.change' in a_refs
    assert 'inspect_engine.engine_map' in a_refs
    assert not any(ref.startswith('integrate_variant_b.') for ref in a_refs)
    assert 'integrate_variant_b.change' in b_refs
    assert 'inspect_engine.engine_map' in b_refs
    assert not any(ref.startswith('integrate_variant_a.') for ref in b_refs)
    assert 'integrate_variant_b' not in by_id['deliver_variant_a'].get('predecessors', [])
    assert 'integrate_variant_a' not in by_id['deliver_variant_b'].get('predecessors', [])

    # Both delivers hand to lab_manager, workspace == none, pinned base + Lab image build noted
    pinned_rev = req.engine_info(task_input)['revision']
    for did in ('deliver_variant_a', 'deliver_variant_b'):
        dnode = by_id[did]
        assert dnode['hands_to'] == 'lab_manager'
        assert dnode['authority_ceiling']['workspace'] == 'none'
        crit_blob = ' '.join(dnode['outputs'][0]['criteria'])
        assert pinned_rev in crit_blob
        assert 'Lab builds the candidate image' in crit_blob

    # Both integrates reuse the SAME known CC binding cleanly on preliminary node contracts
    for iid, expected_branch in (('integrate_variant_a', 'variant_a'), ('integrate_variant_b', 'variant_b')):
        inode = by_id[iid]
        assert inode['stage'] == 'preliminary'
        assert inode['branch'] == expected_branch
        assert inode['ccs'] and inode['ccs'][0]['cc'] == resolved_cc
        assert inode['ccs'][0]['checker']['tools']
        assert resolved_cc in inode['work']['eligible_ccs']

    # Option B exclusive locks: branch-scoped checkout locks when branch is declared
    exec_model = tla_check.execution_model(doc)
    assert exec_model['delivers'] == ['deliver_variant_a', 'deliver_variant_b']
    assert exec_model['deliver'] == 'deliver_variant_a'
    assert exec_model['exclusive']['integrate_variant_a'] == ['checkout:variant_a']
    assert exec_model['exclusive']['integrate_variant_b'] == ['checkout:variant_b']
    assert exec_model['exclusive']['deliver_variant_a'] == []
    assert exec_model['exclusive']['deliver_variant_b'] == []

    # Option B default: omitting branch falls back to conservative shared 'checkout' lock
    ir_default = _two_branch_same_cc_ir(with_branches=False)
    doc_default, _, _ = plan_compile.compile_plan(ir_default, sel, task_input, catalog=cat)
    default_model = tla_check.execution_model(doc_default)
    assert default_model['exclusive']['integrate_variant_a'] == ['checkout']
    assert default_model['exclusive']['integrate_variant_b'] == ['checkout']

    # Real 2-pass TLC on standalone Graph.tla (with Option B branch locks) + zero-JVM roundtrip
    tla_text = tla_graph.render_graph_tla(doc, task_input, plan)
    assert 'Delivers == {"deliver_variant_a", "deliver_variant_b"}' in tla_text
    tlc_res = tla_check.check_graph_tla(tla_text, tmp_path / 'tlc_standalone')
    assert tlc_res['passed'], tlc_res['problems']

    # Zero-JVM roundtrip preserves branch and delivers
    monkeypatch.setattr(tla_check, 'tools', lambda: (_ for _ in ()).throw(AssertionError('must not invoke JVM')))
    parsed = tla_graph.parse_taskgraph_tla(tla_text)
    assert parsed['execution_model']['delivers'] == ['deliver_variant_a', 'deliver_variant_b']
    assert parsed['node_contracts'] == doc
    monkeypatch.undo()

    # Full ai_planner.synthesize -> scheduler_handoff + reprove()
    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-multi-delivery'}

    run_dir = tmp_path / 'plan_run'
    status = asyncio.run(ai_planner.synthesize(task_input, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    derivation_disk = json.loads((run_dir / 'derivation.json').read_text(encoding='utf-8'))
    assert any(d['node'] == 'deliver_variant_a' and d['rule'] == 'deliver_mode' and 'source_diff_direct' in d['detail'] for d in derivation_disk)
    assert any(d['node'] == 'deliver_variant_b' and d['rule'] == 'deliver_mode' and 'source_diff_direct' in d['detail'] for d in derivation_disk)
    assert any(d['node'] == 'integrate_variant_a' and d['rule'] == 'worktree_branch' for d in derivation_disk)

    bundle = ai_planner.deliverable_bundle(run_dir)
    handoff = scheduler_handoff.ingest_graph_for_scheduler(bundle, tmp_path / 'sched_home', mode='rehearse')
    assert [n['node_id'] for n in handoff['next_work']['to_finalize']] == [
        'inspect_engine', 'integrate_variant_a', 'integrate_variant_b', 'deliver_variant_a', 'deliver_variant_b',
    ]
    handoff_live = scheduler_handoff.ingest_graph_for_scheduler(run_dir / 'graph.json', tmp_path / 'sched_live', mode='live')
    assert [n['node_id'] for n in handoff_live['next_work']['to_finalize']] == ['inspect_engine']


# ---------------------------------------------------------------------------
# 2. Done-When #2: Source branch with weight-pack delivers without build_candidate
# ---------------------------------------------------------------------------


@needs_tlc
def test_source_branch_with_weight_pack_delivers_without_build_candidate(tmp_path):
    cat = plan_catalog.load()
    muse = copy.deepcopy(req.load(MUSE_CONTRACT_YAML))
    sel = plan_select.context(muse, cat)

    # Branch with converter diff + converted_pack AND tool compiler compiled_pack -> direct deliver (no build_candidate)
    ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [
            {'capsule': 'weights.build_muse_nvfp4_reader', 'why': 'NVFP4 reader diff + converted_pack'},
            {'capsule': 'weights.build_weight_pack_compiler', 'why': 'Q2_K compiled weight pack'},
        ],
        'preflight': [],
        'steps': [
            {
                'id': 'inspect_engine',
                'kind': 'inspect',
                'objective': 'Inspect pinned checkout and model weights.',
                'depends_on': [],
                'capsules': ['factory.engine_inspector'],
            },
            {
                'id': 'integrate_reader',
                'kind': 'integrate',
                'branch': 'nvfp4_pack',
                'objective': 'Integrate NVFP4 reader and emit converted_pack.',
                'depends_on': ['inspect_engine'],
                'capsules': ['weights.build_muse_nvfp4_reader'],
            },
            {
                'id': 'build_q2_pack',
                'kind': 'build',
                'objective': 'Compile Q2_K weight pack from converted weights.',
                'depends_on': ['inspect_engine', 'integrate_reader'],
                'capsules': ['weights.build_weight_pack_compiler', 'engine.precision_lab'],
            },
            {
                'id': 'deliver_source_and_pack',
                'kind': 'deliver',
                'objective': 'Deliver source diff, pinned base, and weight packs directly to Lab.',
                'depends_on': ['integrate_reader', 'build_q2_pack'],
                'capsules': ['factory.lab_manager'],
            },
        ],
    }

    assert plan_ir.problems(ir, sel, catalog=cat) == []
    doc, plan, derivation = plan_compile.compile_plan(ir, sel, muse, catalog=cat)
    problems, _ = plan_checks.run(doc, plan, muse, cat)
    assert problems == []

    by_id = {n['node_id']: n for n in doc['nodes']}
    d_inputs = {i['from'] for i in by_id['deliver_source_and_pack']['inputs']}
    assert 'integrate_reader.change' in d_inputs
    assert 'build_q2_pack.compiled_pack' in d_inputs
    assert 'inspect_engine.engine_map' in d_inputs
    if any(o['name'] == 'converted_pack' for o in by_id['integrate_reader']['outputs']):
        assert 'integrate_reader.converted_pack' in d_inputs

    assert any(d['node'] == 'deliver_source_and_pack' and d['rule'] == 'deliver_mode' and 'source_diff_direct' in d['detail'] for d in derivation)

    tlc_res = tla_check.check(doc, tmp_path / 'tlc_pack')
    assert tlc_res['passed'], tlc_res['problems']


# ---------------------------------------------------------------------------
# 3 & 4. Done-When #3: Optional missing CC skipped vs Required missing CC blocked
# ---------------------------------------------------------------------------


@needs_tlc
def test_optional_missing_cc_skipped_known_binding_preserved(tmp_path):
    opt_part = {
        'node_type': 'quantum-holographic-sampler',
        'role': 'changed',
        'optional': True,
        'why': 'Optional experimental holographic sampling kernel.',
        'change': {'form_added': 'holographic logits sampler'},
    }
    doc_opt = _star_single_part_contract(extra_parts=[opt_part])
    sel = plan_select.context(doc_opt)
    expected_cc = sel['cc_resolution']['part_to_capsule']['residency-policy']
    assert expected_cc
    assert sel['missing_capabilities'] == []
    assert [g['part'] for g in sel['optional_missing_capabilities']] == ['quantum-holographic-sampler']

    # Even if a step mentions BOTH the resolved required part and the skipped optional part,
    # plan_ir skips the optional missing part cleanly and binds the resolved required CC.
    ir_mixed = _two_branch_same_cc_ir(with_branches=True)
    ir_mixed['steps'][1]['parts'] = ['residency-policy', 'quantum-holographic-sampler']
    assert plan_ir.problems(ir_mixed, sel) == []

    # A standalone step that ONLY references a skipped optional part gives a clear removal hint (not missing_capabilities)
    ir_dead_opt = copy.deepcopy(_two_branch_same_cc_ir(with_branches=True))
    ir_dead_opt['steps'].insert(
        2,
        {
            'id': 'integrate_opt_only',
            'kind': 'integrate',
            'parts': ['quantum-holographic-sampler'],
            'objective': 'Try optional holographic sampler.',
            'depends_on': ['inspect_engine'],
        },
    )
    dead_probs = plan_ir.problems(ir_dead_opt, sel)
    assert any('optional part' in p and 'quantum-holographic-sampler' in p for p in dead_probs), dead_probs

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir_mixed), 'identity': 'fake-opt-skip'}

    run_dir = tmp_path / 'opt_run'
    status = asyncio.run(ai_planner.synthesize(doc_opt, run_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    graph = json.loads((run_dir / 'graph.json').read_text(encoding='utf-8'))
    warnings = graph['verification']['static_checks']['warnings']
    assert any('quantum-holographic-sampler' in w and 'optional' in w.lower() for w in warnings), warnings

    cc_res = json.loads((run_dir / 'cc_resolution.json').read_text(encoding='utf-8'))
    assert cc_res['skipped_optional_parts'] == ['quantum-holographic-sampler']
    assert cc_res['part_to_capsule']['residency-policy'] == expected_cc

    derivation = json.loads((run_dir / 'derivation.json').read_text(encoding='utf-8'))
    assert any(d['rule'] == 'optional_gap_skipped' and 'quantum-holographic-sampler' in d['detail'] for d in derivation)

    footage_events = [
        json.loads(line)
        for line in (run_dir / 'footage.jsonl').read_text(encoding='utf-8').splitlines()
        if line.strip()
    ]
    sel_ev = next(e for e in footage_events if e.get('event') == 'planner.selection')
    assert [g['part'] for g in sel_ev['payload']['optional_missing_capabilities']] == ['quantum-holographic-sampler']

    contract_doc = json.loads((run_dir / 'contract.json').read_text(encoding='utf-8'))
    nc_by_id = {n['node_id']: n for n in node_contract.from_contract(contract_doc)['nodes']}
    assert nc_by_id['integrate_variant_a']['ccs'][0]['cc'] == expected_cc
    assert nc_by_id['integrate_variant_b']['ccs'][0]['cc'] == expected_cc

    handoff = scheduler_handoff.ingest_graph_for_scheduler(run_dir / 'graph.json', tmp_path / 'opt_sched', mode='rehearse')
    assert handoff['task_id']


@needs_tlc
def test_required_missing_cc_still_blocks_planning(tmp_path):
    req_part = {
        'node_type': 'quantum-holographic-sampler',
        'role': 'changed',
        'why': 'Required experimental holographic sampling kernel.',
        'change': {'form_added': 'holographic logits sampler'},
    }
    doc_req = _star_single_part_contract(extra_parts=[req_part])
    sel = plan_select.context(doc_req)
    assert [g['part'] for g in sel['missing_capabilities']] == ['quantum-holographic-sampler']
    assert sel['optional_missing_capabilities'] == []

    async def should_not_be_called(_prompt, _system):
        raise AssertionError('Model invoke should not run when required capabilities are missing')

    run_dir = tmp_path / 'req_run'
    status = asyncio.run(ai_planner.synthesize(doc_req, run_dir, invoke=should_not_be_called))
    assert status['state'] == 'awaiting_cc', status
    assert (run_dir / 'cc_request.json').is_file()


# ---------------------------------------------------------------------------
# 5. Regression Guard: Single-deliver + merge + build_candidate still passes
# ---------------------------------------------------------------------------


@needs_tlc
def test_single_delivery_with_build_candidate_and_merge_regression(tmp_path):
    cat = plan_catalog.load()
    star = req.load(STAR_CONTRACT_YAML)
    sel = plan_select.context(star, cat)
    ir = {
        'format': 'factory.plan-ir/1',
        'selected_capsules': [
            {'capsule': 'engine.build_expert_weight_cache', 'why': 'cache'},
            {'capsule': 'routing.build_expert_demand_predictor', 'why': 'predictor'},
        ],
        'preflight': [
            {'unit': 'cache', 'add': True, 'why': 'sm_87 vs sm_121'},
            {'unit': 'predictor', 'add': False, 'why': 'host-side routing logic only'},
        ],
        'merge': {'option': 'M1', 'why': 'combine converging diffs'},
        'steps': [
            {'id': 'inspect_engine', 'kind': 'inspect', 'objective': 'Inspect checkout.',
             'depends_on': [], 'capsules': ['factory.engine_inspector']},
            {'id': 'preflight_cache', 'kind': 'inspect', 'objective': 'Preflight cache.',
             'depends_on': ['inspect_engine'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'integrate_cache', 'kind': 'integrate', 'objective': 'Integrate cache.',
             'depends_on': ['preflight_cache'], 'capsules': ['engine.build_expert_weight_cache']},
            {'id': 'integrate_predictor', 'kind': 'integrate', 'objective': 'Integrate predictor.',
             'depends_on': ['inspect_engine'], 'capsules': ['routing.build_expert_demand_predictor']},
            {'id': 'combine', 'kind': 'merge', 'objective': 'Combine diffs.',
             'depends_on': ['integrate_cache', 'integrate_predictor'], 'capsules': ['factory.integration_skill']},
            {'id': 'build_candidate', 'kind': 'build', 'objective': 'Build candidate bundle.',
             'depends_on': ['combine'], 'capsules': ['factory.builder']},
            {'id': 'deliver_to_lab', 'kind': 'deliver', 'objective': 'Deliver bundle to lab.',
             'depends_on': ['build_candidate'], 'capsules': ['factory.lab_manager']},
        ],
    }

    assert plan_ir.problems(ir, sel, catalog=cat) == []
    doc, plan, derivation = plan_compile.compile_plan(ir, sel, star, catalog=cat)
    assert plan_checks.run(doc, plan, star, cat)[0] == []
    assert any(d['node'] == 'deliver_to_lab' and d['rule'] == 'deliver_mode' and 'packaged_build' in d['detail'] for d in derivation)
    tlc_res = tla_check.check(doc, tmp_path / 'single_tlc')
    assert tlc_res['passed'] and tlc_res['execution_model']['delivers'] == ['deliver_to_lab']


# ---------------------------------------------------------------------------
# 6. Shared E2E Settlement Fixture (#75 / #76 / #81 / #82)
# ---------------------------------------------------------------------------


@needs_tlc
def test_shared_e2e_concurrent_worktrees_and_reverse_order_lab_reports(tmp_path, monkeypatch):
    """Two source variants from one task edit concurrently in separate worktrees under Option B locks,
    each delivers directly to Lab as soon as ready, and reverse-order Lab reports match the right delivery."""
    # 1. Prepare a real owned git checkout with a real 40-char pinned base commit
    sched_home = tmp_path / 'factory-home'
    owned_repo = sched_home / 'agent-workspace' / 'llama.cpp'
    base_commit = _init_tiny_engine_repo(owned_repo)
    assert len(base_commit) == 40

    # 2. Plan & prove the 2-variant source-only Option B graph via ai_planner.synthesize
    task_input = _star_single_part_contract()
    ir = _two_branch_same_cc_ir(with_branches=True)

    async def fake_invoke(_prompt, _system):
        return {'text': json.dumps(ir), 'identity': 'fake-e2e-settlement'}

    plan_dir = tmp_path / 'plan_dir'
    status = asyncio.run(ai_planner.synthesize(task_input, plan_dir, invoke=fake_invoke))
    assert status['state'] == 'succeeded', status

    # 3. Hand off into Scheduler home (rehearse), pointing task.source at our local pinned git checkout
    #    and opting into PR #82 custody delivery so each source delivery closes immediately on custody receipt.
    bundle = ai_planner.deliverable_bundle(plan_dir)
    bundle['task']['source']['pre_integration_commit'] = base_commit
    bundle['task']['constraints']['lab_delivery'] = 'custody'
    handoff = scheduler_handoff.ingest_graph_for_scheduler(bundle, sched_home, mode='rehearse')
    task_id = handoff['task_id']

    with Store(sched_home) as store:
        task = store.get_task(task_id)
        # Option B: with worktrees=True, variant_a and variant_b hold disjoint locks -> concurrent editing
        hold_wt = parallel.holds(task, worktrees=True)
        assert hold_wt({'node_id': 'integrate_variant_a', 'kind': 'integrate'}) == {'checkout:variant_a'}
        assert hold_wt({'node_id': 'integrate_variant_b', 'kind': 'integrate'}) == {'checkout:variant_b'}
        assert hold_wt({'node_id': 'integrate_variant_a', 'kind': 'integrate'}).isdisjoint(
            hold_wt({'node_id': 'integrate_variant_b', 'kind': 'integrate'})
        )
        # Option B safety fallback: with worktrees=False (shared physical checkout), checkout:* folds back to 'checkout'
        hold_shared = parallel.holds(task, worktrees=False)
        assert hold_shared({'node_id': 'integrate_variant_a', 'kind': 'integrate'}) == {'checkout'}
        assert hold_shared({'node_id': 'integrate_variant_b', 'kind': 'integrate'}) == {'checkout'}

        # 4. Run real node finalization + checks + concurrent worktree edits + independent delivery!
        from jiuwenswarm.factory import final_binding
        from jiuwenswarm.factory.node_check import NodeChecks
        from jiuwenswarm.factory.taskgraph import plan_get, plan_patch
        from test_node_kit_fixtures import RoleReviewer, judge_candidate

        store.advance_decision(task_id, 0, {'hypothesis': 'Run two source variants concurrently in separate worktrees'})
        checks = NodeChecks(store, reviewer=RoleReviewer())
        monkeypatch.setattr(
            checks,
            '_verify',
            lambda request, _work: {
                'cc': request['verifier']['cc'],
                'capability': request['verifier']['capability'],
                'release': request['verifier']['release'],
                'passed': True,
                'outcome': 'pass',
                'stage_reached': 'native CC execution',
                'checks': [{'name': 'cc_verify', 'status': 'pass', 'stage': 'native CC execution', 'detail': 'ok'}],
                'reason': 'passed',
            },
        )

        def _finalize(node_id: str, expected_branch: str | None = None) -> dict:
            preview = scheduler_handoff.finalize_node(sched_home, task_id, node_id=node_id, preview_only=True)
            assert preview['validated'] is True, (node_id, preview)
            if expected_branch is not None:
                assert preview['proposal']['branch'] == expected_branch
            admitted = scheduler_handoff.finalize_node(
                sched_home, task_id, node_id=node_id, final=preview['proposal'],
                rationale=f'Admit {node_id} in E2E settlement fixture.',
            )
            assert admitted['admitted'] is True, (node_id, admitted)
            if expected_branch is not None:
                assert admitted['final']['branch'] == expected_branch
            return admitted

        def _mark_done(node_id: str, evidence_ids: list[str]) -> None:
            rev = plan_get(store, task_id)['rev']
            plan_patch(store, task_id, {'update': [{'node_id': node_id, 'state': 'done', 'evidence_ids': evidence_ids}]}, rev, 1)

        # 4a. Complete shared inspect_engine so BOTH variant branches become runnable
        _finalize('inspect_engine')
        insp_obs = store.append_observation(
            task_id,
            {'obs_id': 'inspect-engine-map', 'kind': 'engine_map',
             'values': {'node_id': 'inspect_engine', 'revision': base_commit, 'repo': 'llama.cpp'},
             'limitations': 'e2e fixture'},
        )
        insp_ids, insp_verdict = judge_candidate(
            checks, task_id, 'inspect_engine', {'engine_map': {'refs': {'evidence_ids': [insp_obs['obs_id']]}}},
        )
        assert insp_verdict['passed'], insp_verdict
        _mark_done('inspect_engine', insp_ids)

        # 4b. Finalize BOTH variant integrate nodes and edit concurrently in two separate git worktrees
        _finalize('integrate_variant_a', expected_branch='variant_a')
        _finalize('integrate_variant_b', expected_branch='variant_b')
        runnable_ids = {n['node_id'] for n in scheduler.next_work(store, task_id)['runnable']}
        assert {'integrate_variant_a', 'integrate_variant_b'} <= runnable_ids

        wt_a, err_a = parallel.node_worktree(store, task_id, 'integrate_variant_a', owned_repo, base_commit)
        wt_b, err_b = parallel.node_worktree(store, task_id, 'integrate_variant_b', owned_repo, base_commit)
        assert err_a is None and err_b is None
        assert wt_a is not None and wt_b is not None and wt_a != wt_b and wt_a.is_dir() and wt_b.is_dir()

        (wt_a / 'main.c').write_text(
            '#include <stdio.h>\nint main(void){printf("variant_a_aggressive\\n");return 0;}\n',
            encoding='utf-8',
        )
        (wt_b / 'main.c').write_text(
            '#include <stdio.h>\nint main(void){printf("variant_b_conservative\\n");return 0;}\n',
            encoding='utf-8',
        )
        assert 'variant_a_aggressive' in _git(wt_a, 'diff')
        assert 'variant_b_conservative' in _git(wt_b, 'diff')
        # Main owned checkout stays completely clean while both variants edit concurrently
        assert _git(owned_repo, 'status', '--porcelain') == ''

        contract_doc = json.loads((sched_home / 'planner_handoff' / 'contract.json').read_text(encoding='utf-8'))
        mailbox_dir = tmp_path / 'lab-mailbox'
        monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(mailbox_dir))
        monkeypatch.setenv('FACTORY_LAB_ROUTE', 'mailbox')
        manager = LabManager(store, route='mailbox')

        # 5. Finish variant A FIRST and deliver immediately while variant B is still in flight!
        a_ids, a_verdict = judge_candidate(checks, task_id, 'integrate_variant_a', {'change': {'checkout': str(wt_a)}})
        assert a_verdict['passed'], a_verdict
        _mark_done('integrate_variant_a', a_ids)

        # deliver_variant_a can finalize & ship right now while integrate_variant_b is still NOT done
        assert next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == 'integrate_variant_b')['state'] != 'done'
        _finalize('deliver_variant_a', expected_branch='variant_a')
        binding_a = final_binding.freeze_binding(store, task_id, 'deliver_variant_a')

        bundle_a = manager.source_bundle(task_id, wt_a, base_commit, 'llama-server-cpu', include_base=True)
        subjects_a = {'candidate': bundle_a['subject']}
        monkeypatch.setenv('FACTORY_NODE_ID', 'deliver_variant_a')
        pkg_a = manager.compose(
            task_id,
            _lab_task_for_variant(contract_doc, subjects_a, variant_label='variant_a'),
            node_id='deliver_variant_a',
        )
        send_a = manager.send(task_id, pkg_a['package_id'], 'deliver-variant-a', wait_for_report=False)
        req_a = send_a['request_id']
        # Custody receipt for variant A is durable right now while variant B hasn't finished yet!
        obs_req_a = store.read(task_id, req_a + ':request')['values']
        assert obs_req_a['delivery'] == {
            'node_id': 'deliver_variant_a',
            'dispatch': binding_a['digest'],
            'final_digest': binding_a['final_digest'],
            'custody': True,
        }
        assert obs_req_a['package_id'] == pkg_a['package_id']
        # Close deliver_variant_a immediately on custody receipt BEFORE variant B even finishes editing!
        _mark_done('deliver_variant_a', [req_a + ':request'])
        nodes_mid = {n['node_id']: n['state'] for n in plan_get(store, task_id)['nodes']}
        assert nodes_mid['deliver_variant_a'] == 'done'
        assert nodes_mid['integrate_variant_b'] != 'done'
        assert nodes_mid['deliver_variant_b'] != 'done'

        # 6. Now finish variant B and deliver it independently
        monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
        b_ids, b_verdict = judge_candidate(checks, task_id, 'integrate_variant_b', {'change': {'checkout': str(wt_b)}})
        assert b_verdict['passed'], b_verdict
        _mark_done('integrate_variant_b', b_ids)

        _finalize('deliver_variant_b', expected_branch='variant_b')
        binding_b = final_binding.freeze_binding(store, task_id, 'deliver_variant_b')

        bundle_b = manager.source_bundle(task_id, wt_b, base_commit, 'llama-server-cpu', include_base=True)
        assert bundle_b['subject']['identity']['head_tree'] != bundle_a['subject']['identity']['head_tree']
        subjects_b = {'candidate': bundle_b['subject']}
        monkeypatch.setenv('FACTORY_NODE_ID', 'deliver_variant_b')
        pkg_b = manager.compose(
            task_id,
            _lab_task_for_variant(contract_doc, subjects_b, variant_label='variant_b'),
            node_id='deliver_variant_b',
        )
        send_b = manager.send(task_id, pkg_b['package_id'], 'deliver-variant-b', wait_for_report=False)
        req_b = send_b['request_id']
        obs_req_b = store.read(task_id, req_b + ':request')['values']
        assert obs_req_b['delivery'] == {
            'node_id': 'deliver_variant_b',
            'dispatch': binding_b['digest'],
            'final_digest': binding_b['final_digest'],
            'custody': True,
        }
        assert req_a != req_b
        _mark_done('deliver_variant_b', [req_b + ':request'])
        assert all(n['state'] == 'done' for n in plan_get(store, task_id)['nodes'])

        # 7. Lab Agent completes and publishes reports in REVERSE ORDER: B first, then A!
        monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
        agent = LabAgent(manager.mailbox, 'spark-lab', 'operator', 'spark-gb10')
        samples_b = tmp_path / 'samples_b.json'
        samples_b.write_text('[31.0, 30.5]', encoding='utf-8')
        samples_a = tmp_path / 'samples_a.json'
        samples_a.write_text('[22.4, 22.1]', encoding='utf-8')

        agent.accept(req_b)
        agent.report(
            req_b,
            _lab_report(contract_doc, ttft_ms=30.5, variant_label='variant_b', head_tree=bundle_b['subject']['identity']['head_tree']),
            {'samples': samples_b},
        )

        # Collect while only variant B has reported -> lands cleanly on req_b / deliver_variant_b; req_a stays pending
        collected_1: list[dict] = []
        lab_collect.collect_pending(store, manager=manager, log=collected_1.append)
        assert [c['request_id'] for c in collected_1] == [req_b]
        rep_b_obs = store.read(task_id, req_b + ':report')['values']
        assert rep_b_obs['results'][0]['samples'][0] == 30.5
        assert rep_b_obs['valid'] is True
        assert manager.mailbox.latest(req_b, 'report')['body']['builds']['candidate']['head_tree'] == bundle_b['subject']['identity']['head_tree']
        assert 'variant_b' in rep_b_obs['summary']
        assert store.read(task_id, req_b + ':request')['values']['delivery']['node_id'] == 'deliver_variant_b'

        # Now Lab reports variant A second -> lands cleanly on req_a / deliver_variant_a (idempotent: req_b not re-collected)
        agent.accept(req_a)
        agent.report(
            req_a,
            _lab_report(contract_doc, ttft_ms=22.1, variant_label='variant_a', head_tree=bundle_a['subject']['identity']['head_tree']),
            {'samples': samples_a},
        )

        collected_2: list[dict] = []
        lab_collect.collect_pending(store, manager=manager, log=collected_2.append)
        assert [c['request_id'] for c in collected_2] == [req_a]
        rep_a_obs = store.read(task_id, req_a + ':report')['values']
        assert rep_a_obs['results'][0]['samples'][0] == 22.1
        assert rep_a_obs['valid'] is True
        assert manager.mailbox.latest(req_a, 'report')['body']['builds']['candidate']['head_tree'] == bundle_a['subject']['identity']['head_tree']
        assert 'variant_a' in rep_a_obs['summary']
        assert store.read(task_id, req_a + ':request')['values']['delivery']['node_id'] == 'deliver_variant_a'

        # Clean up git worktrees cleanly
        parallel.remove_node_worktrees(store, task_id, all_idle=True)
