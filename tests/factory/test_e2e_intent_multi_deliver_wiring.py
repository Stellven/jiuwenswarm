"""Offline tests for the 3 Studio E2E stacked multi-delivery wiring gaps:
1. Multi-delivery IR fan-out (`expand_multi_deliver_ir`) + `plan_ir` / `plan_compile` supporting N terminal `deliver` nodes with `hands_to='lab_manager'` on ALL of them.
2. `intent-contract-2.schema.json` + `lab-task-1.schema.json` accepting `basis` and `measurement.pinned_baseline`, and `LabManager.draft_task` propagating `pinned_baseline`.
3. `intent_compiler.build_past_run_context` + `build_prompt(..., past_context=...)` injecting stacked basis, pinned baseline, delivery count, and TACTICS ledger lessons.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import jsonschema
import yaml

from jiuwenswarm.factory import (
    contract,
    intent_compiler,
    plan_catalog,
    plan_checks,
    plan_compile,
    plan_select,
    tactics_ledger,
)
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

REPO = Path(__file__).resolve().parents[2]
INTENT_SCHEMA = json.loads((REPO / 'jiuwenswarm/factory/schemas/intent-contract-2.schema.json').read_text(encoding='utf-8'))
STAR_CONTRACT_V2 = REPO / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'
MUSE_INTENT_YAML = REPO / 'jiuwenswarm/factory/requirements/muse-q2-ttft-v2.contract.yaml'


def test_intent_contract_schema_accepts_basis_and_pinned_baseline():
    validator = jsonschema.Draft202012Validator(INTENT_SCHEMA)
    doc = yaml.safe_load(MUSE_INTENT_YAML.read_text(encoding='utf-8'))
    doc['basis'] = {
        'parent_run_id': 'run_mimo_baseline_0',
        'base_revision': '9048bad8d6e3a0f9f1726e238e451181c7e02613',
        'delivery_count': 4,
        'tactics_ledger': 'TACTICS.md',
        'prior_lessons': [
            'Keep MXFP4 uniform baseline as reference; avoid naive async CUDA graph races.',
        ],
    }
    doc.setdefault('measurement', {})['pinned_baseline'] = {
        'baseline_id': 'waterloo-spark-mxfp4-9048bad8',
        'reuse_if_recorded': True,
        'short_ttft_s': 0.662,
        'short_decode_tok_s': 14.06,
        'sustained_ttft_s': 3.83,
        'sustained_decode_tok_s': 12.09,
    }
    doc['delivery'] = {
        'min_deliveries': 4,
        'max_deliveries': 4,
        'mode': 'source_only',
        'distinct': True,
    }
    errors = list(validator.iter_errors(doc))
    assert errors == [], [e.message for e in errors]
    assert plan_compile.requested_delivery_count(doc) == 4
    assert plan_compile.requested_delivery_count({'basis': {'delivery_count': 3}}) == 3
    assert plan_compile.requested_delivery_count({}) == 1

    bad = copy.deepcopy(doc)
    bad['basis']['delivery_count'] = 0
    bad_errors = list(validator.iter_errors(bad))
    assert bad_errors, 'delivery_count=0 must violate minimum=1'


def test_expand_multi_deliver_ir_and_compile_preserves_hands_to_on_all_delivers():
    from test_ai_planner import multi_ir, standalone_task_input

    task_input = standalone_task_input()
    selection = plan_select.context(task_input)
    base_ir = multi_ir(selection, ['engine.build_expert_weight_cache'], preflight=False)

    expanded = plan_compile.expand_multi_deliver_ir(
        base_ir,
        delivery_count=4,
        branch_labels=['v1', 'v2', 'v3', 'v4'],
    )
    deliver_steps = [s for s in expanded['steps'] if s['kind'] == 'deliver']
    inspect_steps = [s for s in expanded['steps'] if s['kind'] == 'inspect']
    assert len(deliver_steps) == 4
    assert len(inspect_steps) == 1  # shared upstream inspect

    document, plan, _derivation = plan_compile.compile_plan(expanded, selection, task_input)
    # Every deliver node (not only nodes[-1]) must hand off to lab_manager
    deliver_nodes = [n for n in document['nodes'] if n['kind'] == 'deliver']
    assert len(deliver_nodes) == 4
    assert all(n['hands_to'] == 'lab_manager' for n in deliver_nodes)
    assert all(n['hands_to'] != '' for n in document['nodes'])

    # Static plan checks should pass cleanly
    hard, _soft = plan_checks.run(document, plan, task_input, plan_catalog.load())
    assert hard == [], hard


def test_intent_compiler_build_past_run_context_injects_basis_baseline_and_tactics(tmp_path):
    store = Store(tmp_path / 'factory.db')
    store.create_task(dict(task_id='t-past', objective='past run', contract_id='star-deepseek-v2'))
    tactics_ledger.record_tactic(
        store,
        't-past',
        {
            'tactic_id': 'tactic_mxfp4_ewc',
            'hypothesis': 'Pin hot expert weights in unified memory for MXFP4 decode',
            'outcome': 'accepted',
            'lesson': 'Reduced sustained TTFT without hurting 12-prompt exact-answer parity.',
        },
    )

    pinned = {
        'baseline_id': 'waterloo-spark-mxfp4-9048bad8',
        'reuse_if_recorded': True,
        'short_ttft_s': 0.662,
        'short_decode_tok_s': 14.06,
        'sustained_ttft_s': 3.83,
        'sustained_decode_tok_s': 12.09,
    }
    ctx = intent_compiler.build_past_run_context(
        store,
        parent_run_id='run_stack_1',
        base_revision='9048bad8',
        pinned_baseline=pinned,
        delivery_count=4,
    )
    assert 'parent_run_id=run_stack_1' in ctx
    assert 'base_revision=9048bad8' in ctx
    assert 'basis.delivery_count = 4' in ctx
    assert '3.83' in ctx and '12.09' in ctx
    assert 'tactic_mxfp4_ewc' in ctx

    prompt = intent_compiler.build_prompt(
        'ground: mxfp4-spark\n',
        'types: []\n',
        past_context=ctx,
    )
    assert 'parent_run_id=run_stack_1' in prompt
    assert 'waterloo-spark-mxfp4-9048bad8' in prompt
    assert 'tactic_mxfp4_ewc' in prompt


def test_lab_manager_draft_task_propagates_pinned_baseline_and_validates(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    store = Store(tmp_path / 'factory.db')
    store.create_task(dict(task_id='lt-pinned', objective='measure mxfp4 build', contract_id='star-deepseek-v2'))

    from test_lab_manager import EXE, build

    stock_id = build(store, 'lt-pinned', 'a' * 64)
    cand_id = build(store, 'lt-pinned', EXE)
    subjects = {
        'stock': dict(kind='native_build', identity=dict(executable_sha256='a' * 64), build_attempt_id=stock_id),
        'cache': dict(kind='native_build', identity=dict(executable_sha256=EXE), build_attempt_id=cand_id),
    }

    pinned = {
        'baseline_id': 'waterloo-spark-mxfp4-9048bad8',
        'reuse_if_recorded': True,
        'short_ttft_s': 0.662,
        'short_decode_tok_s': 14.06,
        'sustained_ttft_s': 3.83,
        'sustained_decode_tok_s': 12.09,
    }

    base_contract = json.loads(STAR_CONTRACT_V2.read_text(encoding='utf-8'))

    def _make_contract(doc: dict, fname: str) -> contract.Contract:
        p = tmp_path / fname
        p.write_text(json.dumps(doc), encoding='utf-8')
        c = contract.Contract(doc)
        c.path = p
        return c

    with_pinned = copy.deepcopy(base_contract)
    with_pinned.setdefault('measurement', {})['pinned_baseline'] = pinned
    monkeypatch.setattr(contract, 'load', lambda _cid: _make_contract(with_pinned, 'pinned.json'))

    manager = LabManager(store)
    draft = manager.draft_task('lt-pinned', dict(A='stock', C3='cache'), subjects)
    assert draft['problems'] == [], draft['problems']
    assert draft['lab_task']['constraints']['pinned_baseline'] == pinned

    # When reuse_if_recorded is False, pinned_baseline must not be propagated
    with_disabled = copy.deepcopy(with_pinned)
    with_disabled['measurement']['pinned_baseline']['reuse_if_recorded'] = False
    monkeypatch.setattr(contract, 'load', lambda _cid: _make_contract(with_disabled, 'disabled.json'))

    draft2 = manager.draft_task('lt-pinned', dict(A='stock', C3='cache'), subjects)
    assert draft2['problems'] == [], draft2['problems']
    assert 'pinned_baseline' not in draft2['lab_task']['constraints']
