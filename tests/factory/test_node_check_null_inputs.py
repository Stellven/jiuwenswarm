"""Regression test: _attempt_traces tolerates null/non-dict tool call arguments or inputs."""
from __future__ import annotations

import json
from pathlib import Path

from jiuwenswarm.factory import node_check


class _FakeStore:
    def __init__(self, home: Path):
        self.home = home


def test_attempt_traces_handles_null_tool_inputs_and_arguments(tmp_path):
    session_dir = tmp_path / 'scheduler-agent' / 'task-1' / 'sessions'
    session_dir.mkdir(parents=True)
    events = [
        {'t': 100.0, 'kind': 'turn.start', 'turn': 1, 'query': {'task_id': 'task-1', 'node': {'node_id': 'inspect_engine'}}},
        {
            't': 101.0,
            'kind': 'chat.tool_call',
            'turn': 1,
            'tool_call': {
                'tool_call_id': 'call-null-inputs',
                'name': 'cc.cc_call',
                'arguments': {'cc': 'factory.engine_inspector', 'capability': 'inspect', 'inputs': None},
            },
        },
        {
            't': 102.0,
            'kind': 'chat.tool_call',
            'turn': 1,
            'tool_call': {
                'tool_call_id': 'call-null-args',
                'name': 'cc.cc_call',
                'arguments': None,
            },
        },
        {'t': 103.0, 'kind': 'turn.end', 'turn': 1},
    ]
    (session_dir / 'session.jsonl').write_text(
        '\n'.join(json.dumps(e) for e in events) + '\n',
        encoding='utf-8',
    )
    traces = node_check._attempt_traces(
        _FakeStore(tmp_path),
        'task-1',
        {'node_id': 'inspect_engine'},
        99.0,
        {},
        cc_id='factory.engine_inspector',
    )
    assert isinstance(traces, dict)
    assert any(c['call_id'] == 'call-null-inputs' for c in traces['calls'])
