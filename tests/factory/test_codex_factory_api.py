import asyncio
import json
import re

import httpx
import pytest

from jiuwenswarm.server.runtime.codex_subscription.factory_api import create_app
from jiuwenswarm.server.runtime.codex_subscription.transport import CodexError

LIMIT = 1 << 20
TOKEN = 'fixture-token'
HEADERS = {'Authorization': f'Bearer {TOKEN}'}


def review_evidence(chars, escaped_chars):
    """Match the length and escape expansion of a review without its contents."""
    punctuation = ('"\n' * escaped_chars)[:escaped_chars]
    return punctuation + '雪' + 'e' * (chars - escaped_chars - 1)


def complete(invoke, messages, *, observations=None, headers=HEADERS, **options):
    async def request():
        app = create_app(invoke, model='fixture', token=TOKEN,
                         observe=observations.append if observations is not None else lambda _: None)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url='http://test', headers=headers) as client:
            data = json.dumps({'model': 'fixture', 'messages': messages, **options})
            return await client.post('/v1/chat/completions', content=data,
                                     headers={'Content-Type': 'application/json'})

    return asyncio.run(request())


def test_workbench_review_fits_without_losing_evidence():
    review = review_evidence(991_830, 78_684)
    system = 'review evidence only\n'.ljust(185)
    messages = [{'role': 'system', 'content': system}, {'role': 'user', 'content': review}]
    old_turn = json.dumps({'messages': messages, 'tools': [], 'tool_choice': 'none'}, ensure_ascii=False)
    assert len(old_turn) == 1_070_818

    async def invoke(prompt, **options):
        assert options['deny_native_tools']
        if len(prompt) > LIMIT:
            error = CodexError('RUNTIME_ERROR')
            error.diagnostic_class = 'invalid_protocol_parameters'
            raise error
        delimiter = re.match(r'<<<[a-f0-9]{32}>>>', prompt)[0]
        assert prompt == f'{delimiter} system\n{system}\n{delimiter} user\n{review}\n{delimiter} end'
        assert delimiter in options['system']
        return {'text': '{"verdict":"pass"}', 'identity': {'effective': 'fixture'}}

    response = complete(invoke, messages)
    assert response.status_code == 200
    assert response.json()['choices'][0]['message']['content'] == '{"verdict":"pass"}'


@pytest.mark.parametrize(('messages', 'options', 'status'), [
    ([{'role': 'user', 'content': 17}], {}, 400),
    ([{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {}}]}], {}, 400),
    ([{'role': 'user', 'content': '\ud800'}], {}, 400),
    ([{'role': 'user', 'content': 'text'}], {'tools': {}}, 400),
    ([{'role': 'user', 'content': 'text'}], {'n': True}, 400),
    ([{'role': 'user', 'content': 'x' * LIMIT}], {}, 413),
])
def test_invalid_or_oversized_input_never_invokes_model(messages, options, status):
    async def invoke(*args, **kwargs):
        pytest.fail('Invalid input reached Codex')

    assert complete(invoke, messages, **options).status_code == status
    assert complete(invoke, messages, headers={}, **options).status_code == 401


@pytest.mark.parametrize(('diagnostic', 'invalid_parameters', 'status', 'code'), [
    ('input_too_large', True, 413, 'model_input_too_large'),
    ('invalid_protocol_parameters', True, 422, 'model_parameters_rejected'),
    ('provider_rpc_error', False, 502, 'model_transport_failed'),
])
def test_provider_parameter_rejections_have_distinct_status(diagnostic, invalid_parameters, status, code):
    async def invoke(*args, **kwargs):
        error = CodexError('RUNTIME_ERROR')
        error.diagnostic_class = diagnostic
        error.invalid_parameters = invalid_parameters
        raise error

    response = complete(invoke, [{'role': 'user', 'content': 'Review fixture'}])
    assert response.status_code == status
    assert response.json()['error']['code'] == code


def test_function_proposals_preserve_tool_history_and_validate_schema():
    parameters = {'type': 'object', 'properties': {'count': {'type': 'integer'}}, 'required': ['count']}
    tools = [{'type': 'function', 'function': {'name': 'read_fixture', 'parameters': parameters}}]
    history = [
        {'role': 'developer', 'content': 'Read only the fixture'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_first', 'type': 'function', 'function': {'name': 'read_fixture', 'arguments': '{"count":1}'},
        }]},
        {'role': 'tool', 'tool_call_id': 'call_first', 'content': 'fixture receipt'},
    ]
    observations = []

    def provider(arguments):
        async def invoke(prompt, **options):
            assert options['deny_native_tools'] is True
            assert 'Only Jiuwen performs functions' in options['system']
            assert json.loads(prompt) == {'messages': history, 'tools': tools, 'tool_choice': 'read_fixture'}
            return {'text': json.dumps({'name': 'read_fixture', 'arguments': arguments}),
                    'identity': {'effective': 'fixture'}, 'usage': {'input_tokens': 12, 'output_tokens': 3}}

        return invoke

    messages = [dict(history[0], metadata='must stay with caller'), *history[1:]]
    options = {'tools': tools, 'tool_choice': {'type': 'function', 'function': {'name': 'read_fixture'}}}
    response = complete(provider({'count': 2}), messages, observations=observations, **options)
    assert response.status_code == 200
    assert response.json()['choices'][0]['finish_reason'] == 'tool_calls'
    assert response.json()['usage']['total_tokens'] == 15
    assert 'fixture receipt' not in json.dumps(observations)
    assert complete(provider({'count': 'bad'}), messages, **options).status_code == 502
