"""Offline tests for `jiuwenswarm.factory.deep_agent_runtime` (`openjiuwen.harness.deep_agent.DeepAgent`)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from openjiuwen.harness.deep_agent import DeepAgent

from jiuwenswarm.factory.deep_agent_runtime import (
    FactoryDecisionWrapUpRail,
    FactoryReceiptCompactionRail,
    build_factory_deep_agent,
    compact_text_payload,
)


def test_build_factory_deep_agent_mounts_deep_agent_and_rails_for_all_roles():
    for role in ('scheduler', 'actor', 'checker', 'cc_factory_author'):
        agent, rails = build_factory_deep_agent(
            role=role,
            api_key='test-key',
            base_url='http://127.0.0.1:18766/v1',
            model_name='gpt-6.2-sol',
            system_prompt=f'Test {role}',
        )
        assert isinstance(agent, DeepAgent)
        rail_types = {type(r) for r in rails}
        assert FactoryReceiptCompactionRail in rail_types
        assert FactoryDecisionWrapUpRail in rail_types


def test_receipt_compaction_rail_bounds_400kb_check_packet_preserving_verdict_and_errors():
    huge_packet = json.dumps({
        'ok': False,
        'state': 'failed',
        'node_id': 'inspect_engine',
        'verdict': 'fail',
        'error': 'Missing checkout evidence',
        'findings': [{'id': 'F1', 'message': 'criterion 1 unmet'}],
        'raw_stdout': 'X' * 400_000,
    })
    assert len(huge_packet) > 400_000

    rail = FactoryReceiptCompactionRail(max_output_bytes=8192)
    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_result=huge_packet))
    asyncio.run(rail.after_tool_call(ctx))

    assert rail.compacted_count == 1
    compacted = ctx.inputs.tool_result
    assert len(compacted.encode('utf-8')) <= 8192
    parsed = json.loads(compacted)
    assert parsed['_compacted'] is True
    assert parsed['node_id'] == 'inspect_engine'
    assert parsed['verdict'] == 'fail'
    assert parsed['error'] == 'Missing checkout evidence'


def test_decision_wrap_up_rail_injects_nudge_before_hard_budget():
    rail = FactoryDecisionWrapUpRail(role='scheduler', soft_budget=4)
    msgs = [{'role': 'user', 'content': 'Decide on inspect_engine'}]
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=msgs))

    asyncio.run(rail.before_model_call(ctx))  # call 1 (remaining 3)
    assert not rail.wrap_up_injected
    asyncio.run(rail.before_model_call(ctx))  # call 2 (remaining 2 -> triggers wrap-up!)
    assert rail.wrap_up_injected
    assert any('FactoryDecisionWrapUpRail' in m['content'] for m in msgs)
