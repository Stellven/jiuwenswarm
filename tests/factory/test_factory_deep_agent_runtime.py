"""Offline tests for `jiuwenswarm.factory.deep_agent_runtime` (`openjiuwen.harness.deep_agent.DeepAgent`)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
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


@pytest.mark.parametrize('shape', ['dict', 'list', 'string'])
def test_receipt_compaction_rail_bounds_400kb_check_packet_preserving_verdict_and_errors(shape):
    packet = {
        'ok': False,
        'state': 'failed',
        'node_id': 'inspect_engine',
        'verdict': 'fail',
        'error': 'Missing checkout evidence',
        'findings': [{'id': 'F1', 'message': 'criterion 1 unmet'}],
        'raw_stdout': 'X' * 400_000,
    }
    text = json.dumps(packet)
    result = {'dict': packet, 'list': [{'type': 'text', 'text': text}], 'string': text}[shape]
    message = SimpleNamespace(content=str(result))

    rail = FactoryReceiptCompactionRail()
    ctx = SimpleNamespace(inputs=SimpleNamespace(tool_result=result, tool_msg=message))
    asyncio.run(rail.after_tool_call(ctx))

    assert rail.compacted_count == 1
    compacted = ctx.inputs.tool_result
    assert message.content == compacted
    assert len(compacted.encode('utf-8')) <= 8192
    parsed = json.loads(compacted)
    assert parsed['_compacted'] is True
    assert parsed['node_id'] == 'inspect_engine'
    assert parsed['verdict'] == 'fail'
    assert parsed['error'] == 'Missing checkout evidence'


def test_compact_text_payload_counts_escaped_multibyte_preview():
    text = '多"\\\n' * 10_000
    digest = compact_text_payload(text, receipt_ref='fixture')
    assert len(digest.encode('utf-8')) <= 8192
    parsed = json.loads(digest)
    assert parsed['_receipt_ref'] == {'tool_call_id': 'fixture'}
    assert parsed['preview'].startswith(text[:10])


def test_decision_wrap_up_rail_injects_nudge_before_hard_budget():
    rail = FactoryDecisionWrapUpRail(role='scheduler', soft_budget=4)
    msgs = [{'role': 'user', 'content': 'Decide on inspect_engine'}]
    ctx = SimpleNamespace(inputs=SimpleNamespace(messages=msgs))

    asyncio.run(rail.before_model_call(ctx))  # call 1 (remaining 3)
    assert not rail.wrap_up_injected
    asyncio.run(rail.before_model_call(ctx))  # call 2 (remaining 2 -> triggers wrap-up!)
    assert rail.wrap_up_injected
    assert any('FactoryDecisionWrapUpRail' in m['content'] for m in msgs)
