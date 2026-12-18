"""Regression tests: _attempt_traces tolerates null/non-dict tool_call arguments or inputs."""
from __future__ import annotations

import json
from pathlib import Path

from jiuwenswarm.factory import node_check


class _FakeStore:
    def __init__(self, home: Path):
        self.home = home


def test_attempt_traces_handles_null_tool_inputs_arguments_and_telemetry(tmp_path):
    sessions_dir = tmp_path / 'sessions'
    sessions_dir.mkdir(parents=True)
    transcript = [
        {
            't': 100.0,
            'event': 'turn.start',
            'turn': 1,
            'query': json.dumps({'task_id': 'task-1', 'node_id': 'inspect_engine'}),
        },
        {
            't': 101.0,
            'event': 'chat.tool_call',
            'turn': 1,
            'tool_call': {
                'tool_call_id': 'call-null-inputs',
                'name': 'cc.cc_call',
                'arguments': {'cc': 'factory.engine_inspector', 'capability': 'inspect', 'inputs': None},
            },
        },
        {
            't': 102.0,
            'event': 'chat.tool_call',
            'turn': 1,
            'tool_call': {
                'tool_call_id': 'call-null-args',
                'name': 'cc.cc_call',
                'arguments': None,
            },
        },
        {'t': 103.0, 'event': 'turn.end', 'turn': 1},
    ]
    (sessions_dir / 'task-1.jsonl').write_text(
        '\n'.join(json.dumps(e) for e in transcript) + '\n',
        encoding='utf-8',
    )

    telemetry_dir = tmp_path / 'telemetry'
    telemetry_dir.mkdir(parents=True)
    telemetry_events = [
        {
            'task_id': 'task-1',
            'event': 'cc.call',
            'ts': 101.5,
            'turn': 1,
            'call_id': 'tel-null-inputs',
            'capsule': 'factory.engine_inspector',
            'capability': 'inspect',
            'inputs': None,
        },
    ]
    (telemetry_dir / 'events.jsonl').write_text(
        '\n'.join(json.dumps(e) for e in telemetry_events) + '\n',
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
    assert any(c.get('call_id') == 'call-null-inputs' for c in traces['calls'])
    assert any(c.get('call_id') == 'tel-null-inputs' for c in traces['calls'])
