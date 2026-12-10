import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import agent_runtime as runtime
from jiuwenswarm.factory.deep_agent_runtime import SCHEDULER_HARD_BUDGET


def test_scheduler_brief_keeps_verbatim_draft_with_bounded_tool_output():
    draft = {'outputs': [{'name': 'patch', 'criteria': ['Keep exact "0" and unset behavior.']}],
             'verifier': {'review': True}}
    note = {'note_id': 'note-1', 'text': 'Use the verified receipt.'}
    receipt = {'outputs': {'brief': {
        'draft_final': draft,
        'latest_operator_note': note,
        'preliminary': {'slots': [{'id': 'bind', 'at': 'ccs'}]},
        'task': {'contract': 'long context ' * 10_000},
    }}}
    summary = runtime._scheduler_model_brief([{'text': json.dumps(receipt)}], 'receipt-fixture')
    assert summary['brief']['draft_final'] == draft
    assert summary['brief']['latest_operator_note'] == note
    assert summary['brief']['slots'] == [{'id': 'bind', 'at': 'ccs'}]
    assert summary['receipt_id'] == 'receipt-fixture'
    assert runtime._serialized_len(summary) <= 8192


def turn_query(checkout, **overrides):
    return json.dumps(dict(
        node_id='patch', checkout=str(checkout), node=dict(
            objective='Update this node', final_contract='final-pin',
            outputs=[{'name': 'change', 'kind': 'diff'}],
            capsule_checks=[{'cc': 'fixture.check', 'outputs': ['change']}],
            verifier={'review': True}),
        **overrides,
    ))


def test_handoff_only_accepts_bound_diff_checks(tmp_path):
    (tmp_path / '.git').mkdir()
    env = {'FACTORY_NODE_ID': 'patch', 'FACTORY_WORKSPACE': str(tmp_path)}
    packet = runtime._handoff_packet(turn_query(tmp_path), env)
    assert packet['checks'] == {'cc:fixture.check': ['change'], 'node': ['change']}
    assert runtime._handoff_packet(turn_query(tmp_path), dict(env, FACTORY_NODE_ID='other')) is None
    assert runtime._handoff_packet(turn_query(tmp_path), dict(env, FACTORY_WORKSPACE=str(tmp_path.parent))) is None
    mixed = json.loads(turn_query(tmp_path))
    mixed['node']['outputs'].append({'name': 'report', 'kind': 'evidence'})
    assert runtime._handoff_packet(json.dumps(mixed), env) is None

    current = str(tmp_path.resolve())
    args = dict(cc='factory.node_check', capability='start',
                inputs=dict(node_id='patch', output='cc:fixture.check',
                            candidates={'change': {'checkout': current}}, step_claim='Review the working diff'))
    assert runtime._handoff_allows(packet, args)
    assert runtime._handoff_allows(packet, dict(args, capability='status', inputs={'node_id': 'patch'}))
    assert not runtime._handoff_allows(packet, dict(args, cc='factory.source_workbench', capability='write'))
    assert not runtime._handoff_allows(packet, dict(args, inputs=dict(args['inputs'], node_id='other')))
    assert not runtime._handoff_allows(packet, dict(args, inputs=dict(args['inputs'], output='cc:other')))
    assert not runtime._handoff_allows(packet, dict(args, inputs=dict(args['inputs'], diff_path='replacement.diff')))
    assert not runtime._handoff_allows(packet, dict(args, inputs=dict(args['inputs'], verifier_inputs={'skip': True})))
    assert not runtime._handoff_allows(packet, dict(args, inputs=dict(args['inputs'],
        candidates={'change': {'checkout': str(tmp_path.parent)}})))


def test_dirty_probe_includes_untracked_files_and_does_not_mutate(tmp_path):
    checkout = tmp_path / 'checkout'
    subprocess.run(['git', 'init', '-q', str(checkout)], check=True)
    assert not asyncio.run(runtime._has_working_diff(str(checkout)))
    candidate = checkout / 'untracked-source.c'
    original = b'int example(void) { return 42; }\n'
    candidate.write_bytes(original)
    assert asyncio.run(runtime._has_working_diff(str(checkout)))
    assert candidate.read_bytes() == original


@pytest.mark.parametrize(('role', 'status', 'dirty', 'handoff'), [
    ('actor', runtime.ITERATIONS_EXHAUSTED, True, True),
    ('actor', runtime.ITERATIONS_EXHAUSTED, False, False),
    ('actor', 'Transport unavailable', True, False),
    ('scheduler', runtime.ITERATIONS_EXHAUSTED, True, False),
])
def test_only_exhausted_actor_with_retained_diff_gets_one_handoff(
        tmp_path, monkeypatch, role, status, dirty, handoff):
    mcp = pytest.importorskip('mcp')
    stdio = pytest.importorskip('mcp.client.stdio')
    (tmp_path / '.git').mkdir()
    mcp_path = tmp_path / 'mcp.toml'
    mcp_path.write_text(
        '[mcp_servers.cc]\ncommand="unused"\nargs=[]\n[mcp_servers.cc.env]\n'
        + 'FACTORY_WORKSPACE=' + json.dumps(str(tmp_path)) + '\nFACTORY_NODE_ID="patch"\n',
        encoding='utf-8')

    @asynccontextmanager
    async def transport(_):
        yield None, None

    all_tools = ['cc_call', 'cc_list', 'cc_source_find', 'cc_source_edit']

    @asynccontextmanager
    async def session(*_, **__):
        async def initialize():
            return None

        async def list_tools():
            return SimpleNamespace(tools=[SimpleNamespace(name=name) for name in all_tools])

        yield SimpleNamespace(initialize=initialize, list_tools=list_tools)

    calls = []

    async def invoke(settings, agent_role, instructions, iterations, _client, tools,
                     query, session_id, events, timeout, authorize=None, *, receipt_dir=None):
        calls.append((iterations, [tool.name for tool in tools], session_id))
        if authorize is None:
            assert ('locate call sites by literal' in instructions) == (role == 'actor')
            return {'result_type': 'error', 'output': status}
        assert json.loads(query)['checkout'] == str(tmp_path.resolve())
        assert 'same host checks' in instructions
        assert not authorize({'cc': 'factory.source_workbench', 'capability': 'edit'})
        return {'result_type': 'answer', 'output': 'Checks submitted'}

    async def diff(checkout):
        assert Path(checkout) == tmp_path.resolve()
        return dirty

    monkeypatch.setattr(mcp, 'ClientSession', session)
    monkeypatch.setattr(stdio, 'stdio_client', transport)
    monkeypatch.setattr(runtime, '_invoke_agent', invoke)
    monkeypatch.setattr(runtime, '_has_working_diff', diff)
    request = SimpleNamespace(params={'query': turn_query(tmp_path)}, request_id='work')
    events = asyncio.Queue()
    if handoff:
        asyncio.run(runtime._run(request, mcp_path, role, events, ('key', 'https://example.invalid', 'actor')))
        assert calls == [(runtime.ACTOR_ITERATIONS, all_tools, 'work'), (5, ['cc_call'], 'work-handoff')]
        assert events.get_nowait()['event_type'] == 'factory.actor_handoff'
        assert events.get_nowait() == {'event_type': 'chat.final', 'content': 'Checks submitted'}
    else:
        with pytest.raises(RuntimeError, match=status):
            asyncio.run(runtime._run(request, mcp_path, role, events, ('key', 'https://example.invalid', role)))
        iterations = runtime.ACTOR_ITERATIONS if role == 'actor' else SCHEDULER_HARD_BUDGET
        assert calls == [(iterations, all_tools, 'work')]
        assert events.empty()
