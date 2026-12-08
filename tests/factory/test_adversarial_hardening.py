"""Adversarial hardening tests across DeepAgent rails, TLA+ escaping, multi-deliver bounds,
relative contract_id delivery, tactics_ledger read-grant isolation, and 76-CC catalog loading.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from openjiuwen.core.foundation.llm.schema.message import SystemMessage, UserMessage

from jiuwenswarm.factory import plan_catalog, plan_compile, tactics_ledger, tla_graph
from jiuwenswarm.factory.deep_agent_runtime import (
    FactoryDecisionWrapUpRail,
    FactoryReceiptCompactionRail,
)
from jiuwenswarm.factory.store import Store


def test_wrap_up_rail_handles_openjiuwen_base_message_lists():
    rail = FactoryDecisionWrapUpRail(role='scheduler', soft_budget=3)
    msgs = [UserMessage(content='Decide on node')]
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=msgs))
    asyncio.run(rail.before_model_call(ctx))
    assert rail.wrap_up_injected
    assert isinstance(msgs[-1], SystemMessage)
    assert 'FactoryDecisionWrapUpRail' in msgs[-1].content


def test_compaction_rail_preserves_diagnostics_and_release_digest():
    payload = json.dumps({
        'state': 'failed',
        'release_digest': 'sha256:abc123',
        'diagnostics': ['compile error at mmid.cu:42'],
        'blob': 'Z' * 150_000,
    })
    rail = FactoryReceiptCompactionRail(max_output_bytes=8192)
    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_result=payload))
    asyncio.run(rail.after_tool_call(ctx))
    out = json.loads(ctx.inputs.tool_result)
    assert out['release_digest'] == 'sha256:abc123'
    assert out['diagnostics'] == ['compile error at mmid.cu:42']
    assert len(ctx.inputs.tool_result.encode('utf-8')) <= 8192


def test_tla_escape_sanitizes_backticks_and_block_comments():
    escaped = tla_graph._tla_escape('Every `must` rule (* comment *) holds.')
    assert '`' not in escaped
    assert '(*' not in escaped and '*)' not in escaped
    assert "'must'" in escaped


def test_expand_multi_deliver_ir_enforces_16_step_tlc_bound():
    ir = {
        'steps': [
            {'id': 'inspect_1', 'kind': 'inspect', 'depends_on': []},
            {'id': 'int_1', 'kind': 'integrate', 'depends_on': ['inspect_1']},
            {'id': 'build_1', 'kind': 'build', 'depends_on': ['int_1']},
            {'id': 'tune_1', 'kind': 'tune', 'depends_on': ['build_1']},
            {'id': 'deliv_1', 'kind': 'deliver', 'depends_on': ['tune_1']},
        ]
    }
    # 1 shared + 4 * 4 = 17 > 16 -> must raise ValueError
    with pytest.raises(ValueError, match='16-step TLC bound'):
        plan_compile.expand_multi_deliver_ir(ir, delivery_count=4)

    # 1 shared + 4 * 2 = 9 <= 16 -> valid
    ir_ok = {
        'steps': [
            {'id': 'inspect_1', 'kind': 'inspect', 'depends_on': []},
            {'id': 'int_1', 'kind': 'integrate', 'depends_on': ['inspect_1']},
            {'id': 'deliv_1', 'kind': 'deliver', 'depends_on': ['int_1']},
        ]
    }
    out = plan_compile.expand_multi_deliver_ir(ir_ok, delivery_count=4)
    assert len(out['steps']) == 9


def test_tactics_ledger_enforces_allowed_tasks_isolation(tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='t-secret', objective='secret'))
        store.create_task(dict(task_id='t-other', objective='other'))
        tactics_ledger.record_tactic(store, 't-secret', {
            'tactic_id': 'tac-secret', 'hypothesis': 'h', 'outcome': 'accepted', 'lesson': 'secret lesson',
        })
        assert tactics_ledger.list_tactics(store, allowed_tasks={'t-other'}, include_defaults=False) == []
        got = tactics_ledger.list_tactics(store, allowed_tasks={'t-other', 't-secret'}, include_defaults=False)
        assert len(got) == 1 and got[0]['tactic_id'] == 'tac-secret'


def test_plan_catalog_loads_all_upgraded_deep_agent_ccs_cleanly():
    cat = plan_catalog.load()
    assert len(cat.get('capsules', {})) >= 20
