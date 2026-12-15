"""Scripted Codex JSON-RPC peer and one harmless MCP tool for the bridge tests."""

import hashlib
import json
import os
from pathlib import Path
import sys
import uuid

MODEL = 'gpt-6.2-sol'
PROMPT_MARKER = 'PRIVATE_FIXTURE_PROMPT 雪'
ARG_MARKER = 'PRIVATE_FIXTURE_ARGUMENT'
RECEIPT_MARKER = 'PRIVATE_FIXTURE_RECEIPT'
PROPOSAL = json.dumps({'name': 'lookup_fixture', 'arguments': {'count': 2, 'label': ARG_MARKER}})
FINAL = '{"content":"Fixture Actor finished."}'
VERDICT = {
    'verdict': 'pass',
    'rules': [{'rule': 'fixture', 'status': 'pass', 'evidence': 'PRIVATE_FIXTURE_VERDICT'}],
    'findings': [],
}
REPLIES = {
    'empty': '',
    'blank': ' \n\t ',
    'malformed': '{"content":"PRIVATE_FIXTURE_MALFORMED 雪"',
    'wrong_envelope': '{"content":"PRIVATE_FIXTURE_ENVELOPE","extra":true}',
    'unknown_action': '{"name":"PRIVATE_FIXTURE_UNKNOWN","arguments":{}}',
    'args_type': '{"name":"lookup_fixture","arguments":[]}',
    'schema': '{"name":"lookup_fixture","arguments":{"count":"PRIVATE_FIXTURE_SCHEMA 雪","label":"x"}}',
}


def append(path, **fields):
    with path.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps(fields) + '\n')


def mcp_server(calls):
    import asyncio

    from mcp.server.fastmcp import FastMCP
    from pydantic import StrictInt

    server = FastMCP('actor51-fixture')

    @server.tool()
    async def lookup_fixture(count: StrictInt, label: str) -> dict:
        """Look up a local fixture receipt."""
        if count != 2 or label != ARG_MARKER:
            raise ValueError('Unexpected fixture tool arguments')
        append(calls, effect='fixture_lookup')
        if os.environ.get('FIXTURE_HOLD_TOOL') == '1':
            await asyncio.Event().wait()
        return {'summary': RECEIPT_MARKER * 800, 'status': 'ok'}

    server.run(transport='stdio')


def emit(**packet):
    print(json.dumps(packet), flush=True)


def stdio_server(root):
    state = root / 'native.jsonl'
    options = json.loads((root / 'scenario.json').read_text())
    for line in sys.stdin:
        msg = json.loads(line)
        method, params = msg['method'], msg.get('params', {})

        def result(**payload):
            emit(id=msg['id'], result=payload)

        if method == 'initialize':
            result(userAgent='codex_cli_rs/0.175.0 (Offline Fixture)')
        elif method == 'initialized':
            continue
        elif method == 'account/read':
            assert params == {'refreshToken': False}
            append(state, method=method)
            accounts = options.get('accounts', [])
            index = sum(json.loads(row)['method'] == method for row in state.read_text().splitlines()) - 1
            status = accounts[index] if index < len(accounts) else options.get('account')
            if status == 'pre_disconnect':
                return
            account = {'type': 'chatgpt', 'email': 'synthetic@example.invalid', 'planType': 'fixture'}
            if status == 'other_owner':
                account['email'] = 'other@example.invalid'
            result(account=None if status == 'signed_out' else account)
        elif method == 'thread/start':
            thread = 'fixture-thread-' + uuid.uuid4().hex
            developer = params['developerInstructions']
            config = params['config']
            selected = params['model']
            assert selected in options.get('models', [MODEL]) and params['ephemeral'] is True
            assert params['sandbox'] == 'read-only' and params['approvalPolicy'] == 'never'
            assert params['modelProvider'] == 'ai4r_governed'
            assert config['model_providers.ai4r_governed.request_max_retries'] == 0
            assert config['model_providers.ai4r_governed.stream_max_retries'] == 0
            assert all(config[key] is False for key in (
                'features.view_image', 'features.multi_agent', 'features.goals',
                'tools.experimental_request_user_input.enabled',
            ))
            append(state, method=method, thread=thread, model=selected)
            if options.get('invalid_parameters'):
                emit(id=msg['id'], error={'code': -32602, 'message': 'PRIVATE_FIXTURE_INVALID_PARAMS'})
            else:
                result(thread={'id': thread}, model='other-fixture' if options.get('model_mismatch') else selected)
        elif method == 'turn/start':
            assert params['threadId'] == thread and params['model'] == selected
            assert params['approvalPolicy'] == 'never'
            assert all(item['type'] == 'text' for item in params['input'])
            items = [item['text'] for item in params['input']]
            assert PROMPT_MARKER not in developer
            if role := options.get('review'):
                assert f'Service review policy\n{role}\n' in developer
                assert all('Service review policy' not in item for item in items)
            else:
                assert 'Service review policy' not in developer
            turn = 'fixture-turn-' + uuid.uuid4().hex
            native = json.dumps([developer, items], ensure_ascii=False, separators=(',', ':')).encode()
            append(state, method=method, thread=thread, turn=turn, model=selected,
                   native_sha256=hashlib.sha256(native).hexdigest())
            result(turn={'id': turn})
            if unrelated := options.get('unrelated_capacity'):
                for other_thread, other_turn in ((thread, 'unrelated-turn'), ('unrelated-thread', turn)):
                    emit(method='turn/completed', params={
                        'threadId': other_thread, 'turn': {'id': other_turn, 'items': [], **unrelated},
                    })
            index = sum(json.loads(row)['method'] == 'turn/start' for row in state.read_text().splitlines()) - 1
            replies = options['replies']
            reply = replies[index] if index < len(replies) else FINAL
            if isinstance(reply, dict):
                terminal = dict(reply)
                for method, payload in terminal.pop('before_terminal', []):
                    emit(method=method, params={'threadId': thread, 'turnId': turn, **payload})
                terminal.setdefault('items', [])
            else:
                terminal = {'status': 'completed', 'error': None, 'items': [
                    {'type': 'agentMessage', 'id': 'fixture-message', 'text': reply},
                ]}
                emit(method='thread/tokenUsage/updated', params={
                    'threadId': thread, 'turnId': turn,
                    'tokenUsage': {'last': {'inputTokens': 87060, 'outputTokens': 199, 'other': ARG_MARKER}},
                })
            emit(method='turn/completed', params={
                'threadId': thread,
                'turn': {'id': turn, **terminal},
            })
            append(state, method='turn/completed', thread=thread, turn=turn, status=terminal['status'])
        elif method == 'turn/interrupt':
            result()
        else:
            raise ValueError('Unexpected fixture RPC method')


if __name__ == '__main__':
    if sys.argv[1] == 'mcp':
        mcp_server(Path(sys.argv[2]))
    else:
        assert sys.argv[1:] == ['app-server', '--listen', 'stdio://']
        stdio_server(Path(os.environ['CODEX_HOME']).parent)
