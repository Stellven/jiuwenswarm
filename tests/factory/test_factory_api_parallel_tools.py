"""Unit tests for factory_api parallel_tool_calls and bounded concurrency."""

from __future__ import annotations

import json
import pytest

from jiuwenswarm.server.runtime.codex_subscription.factory_api import (
    MAX_PARALLEL_TOOL_CALLS,
    _bridge_concurrency,
    _message,
)


SCHEMAS = {
    'read_file': {
        'type': 'object',
        'required': ['path'],
        'additionalProperties': False,
        'properties': {'path': {'type': 'string'}},
    },
    'grep': {
        'type': 'object',
        'required': ['pattern'],
        'additionalProperties': False,
        'properties': {'pattern': {'type': 'string'}},
    },
}


def test_message_accepts_single_tool_call():
    payload = json.dumps({'name': 'read_file', 'arguments': {'path': 'a.cu'}})
    msg, finish = _message(payload, SCHEMAS, None, False, allow_parallel=True)
    assert finish == 'tool_calls'
    assert len(msg['tool_calls']) == 1
    assert msg['tool_calls'][0]['function']['name'] == 'read_file'
    assert json.loads(msg['tool_calls'][0]['function']['arguments']) == {'path': 'a.cu'}


def test_message_accepts_parallel_tool_calls_batch():
    payload = json.dumps({
        'tool_calls': [
            {'name': 'read_file', 'arguments': {'path': 'a.cu'}},
            {'name': 'read_file', 'arguments': {'path': 'b.cu'}},
            {'name': 'grep', 'arguments': {'pattern': 'mmvq'}},
        ]
    })
    msg, finish = _message(payload, SCHEMAS, None, False, allow_parallel=True)
    assert finish == 'tool_calls'
    assert len(msg['tool_calls']) == 3
    names = [c['function']['name'] for c in msg['tool_calls']]
    assert names == ['read_file', 'read_file', 'grep']


def test_message_rejects_parallel_batch_when_disabled():
    payload = json.dumps({
        'tool_calls': [
            {'name': 'read_file', 'arguments': {'path': 'a.cu'}},
            {'name': 'read_file', 'arguments': {'path': 'b.cu'}},
        ]
    })
    with pytest.raises(ValueError, match='Parallel tool calls are disabled'):
        _message(payload, SCHEMAS, None, False, allow_parallel=False)


def test_message_rejects_oversized_batch():
    payload = json.dumps({
        'tool_calls': [{'name': 'read_file', 'arguments': {'path': f'{i}.cu'}} for i in range(MAX_PARALLEL_TOOL_CALLS + 1)]
    })
    with pytest.raises(ValueError, match='1..8'):
        _message(payload, SCHEMAS, None, False, allow_parallel=True)


def test_message_accepts_final_content():
    payload = json.dumps({'content': 'All done'})
    msg, finish = _message(payload, SCHEMAS, None, False, allow_parallel=True)
    assert finish == 'stop'
    assert msg == {'role': 'assistant', 'content': 'All done'}


def test_bridge_concurrency_env_override(monkeypatch):
    monkeypatch.delenv('FACTORY_BRIDGE_CONCURRENCY', raising=False)
    assert _bridge_concurrency() == 4
    monkeypatch.setenv('FACTORY_BRIDGE_CONCURRENCY', '6')
    assert _bridge_concurrency() == 6
    assert _bridge_concurrency(2) == 2
