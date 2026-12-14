import asyncio
import json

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

    async def invoke(items, **options):
        assert options['deny_native_tools']
        assert sum(map(len, items)) < LIMIT
        assert items == (
            f'<<<jiuwen-message>>> {{"role":"system","content":"text"}}\n{system}\n<<<jiuwen-message>>> end',
            f'<<<jiuwen-message>>> {{"role":"user","content":"text"}}\n{review}\n<<<jiuwen-message>>> end',
        )
        assert system not in options['system']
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
    ('provider_rpc_error', False, 424, 'model_delivery_unknown'),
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


@pytest.mark.parametrize('name', ['read_fixture', 'none'])
def test_function_proposals_preserve_tool_history_and_validate_schema(name):
    parameters = {'type': 'object', 'properties': {'count': {'type': 'integer'}}, 'required': ['count']}
    tools = [{'type': 'function', 'function': {'name': name, 'parameters': parameters}}]
    choice = {'type': 'function', 'function': {'name': name}}
    history = [
        {'role': 'developer', 'content': 'Read only the fixture'},
        {'role': 'assistant', 'content': None, 'tool_calls': [{
            'id': 'call_first', 'type': 'function', 'function': {'name': name, 'arguments': '{"count":1}'},
        }]},
        {'role': 'tool', 'tool_call_id': 'call_first', 'content': 'fixture receipt'},
    ]
    observations = []

    def provider(arguments):
        async def invoke(items, **options):
            assert options['deny_native_tools'] is True
            assert 'Only Jiuwen performs functions' in options['system']
            assert len(items) == 4
            assert 'Read only the fixture' in items[0] and 'Read only the fixture' not in options['system']
            assert '"arguments":"{\\"count\\":1}"' in items[1]
            assert '"tool_call_id":"call_first"' in items[2] and 'fixture receipt' in items[2]
            assert json.loads(items[3].splitlines()[1]) == {'tools': tools, 'tool_choice': choice}
            return {'text': json.dumps({'name': name, 'arguments': arguments}),
                    'identity': {'effective': 'fixture'}, 'usage': {'input_tokens': 12, 'output_tokens': 3}}

        return invoke

    messages = [dict(history[0], metadata='must stay with caller'), *history[1:]]
    options = {'tools': tools, 'tool_choice': choice}
    response = complete(provider({'count': 2}), messages, observations=observations, **options)
    assert response.status_code == 200
    assert response.json()['choices'][0]['finish_reason'] == 'tool_calls'
    assert response.json()['usage']['total_tokens'] == 15
    assert 'fixture receipt' not in json.dumps(observations)
    assert complete(provider({'count': 'bad'}), messages, **options).status_code == 422


@pytest.mark.parametrize('trusted_role', ['system', 'developer'])
def test_sdk_shape_preserves_authority_and_large_literal_evidence(trusted_role):
    from jiuwenswarm.factory.node_check import REVIEW_EVIDENCE_BOUNDARY

    policy = 'checker\n' + REVIEW_EVIDENCE_BOUNDARY
    evidence = review_evidence(991_830, 78_684)
    messages = [
        {'role': trusted_role, 'content': policy},
        {'role': 'user', 'content': [{'type': 'text', 'text': evidence[:500_000]},
                                     {'type': 'text', 'text': evidence[500_000:]}]},
        {'role': 'developer', 'content': 'private caller instructions'},
    ]
    tools = [{'type': 'function', 'function': {'name': 'read_once', 'description': 'unique declaration'}}]

    async def invoke(items, **options):
        assert policy in options['system']
        assert 'private caller instructions' not in options['system']
        assert options['deny_native_tools']
        wire_input = '\n'.join(items)
        assert policy not in wire_input
        assert evidence[:500_000] in wire_input and evidence[500_000:] in wire_input
        assert 'private caller instructions' in wire_input
        assert wire_input.count('unique declaration') == 1
        return {'text': '{"content":"reviewed"}', 'identity': {'effective': 'fixture'}}

    assert complete(invoke, messages, tools=tools, tool_choice=None, stream=None, n=None).status_code == 200


def history_call(call_id, name='read'):
    return {'id': call_id, 'type': 'function', 'function': {'name': name, 'arguments': '{}'}}


@pytest.mark.parametrize('broken', ['orphan', 'duplicate', 'wrong_name', 'unanswered', 'out_of_order', 'duplicate_call'])
def test_tool_history_requires_one_linked_result_per_call(broken):
    first = {'role': 'assistant', 'tool_calls': [history_call('c1')]}
    result = {'role': 'tool', 'tool_call_id': 'c1', 'content': 'fixture'}
    history = {
        'orphan': [result],
        'duplicate': [first, result, result],
        'wrong_name': [first, dict(result, name='wrong')],
        'unanswered': [first],
        'out_of_order': [first, {'role': 'user', 'content': 'next'}, result],
        'duplicate_call': [first, result, first, result],
    }

    async def invoke(*_args, **_options):
        pytest.fail('Invalid tool history reached Codex')

    assert complete(invoke, history[broken]).status_code == 400


def test_nullable_options_and_named_tool_history():
    first = {'role': 'assistant', 'tool_calls': [history_call('c1'), history_call('c2', 'write')]}
    results = [{'role': 'tool', 'tool_call_id': ident, 'name': name, 'content': 'result'}
               for ident, name in [('c2', 'write'), ('c1', 'read')]]

    async def invoke(items, **_options):
        assert '"tool_call_id":"c2"' in '\n'.join(items)
        return {'text': 'fixture answer', 'identity': {'effective': 'fixture'}}

    assert complete(invoke, [first, *results], tools=None, tool_choice=None).status_code == 200


@pytest.mark.parametrize('command', [
    {'functions': [{'name': 'old'}]}, {'stop': ['stop marker']},
    {'response_format': {'type': 'json_schema'}}, {'parallel_tool_calls': True},
])
def test_unsupported_request_commands_are_explicit(command):
    async def invoke(*_args, **_options):
        pytest.fail('Unsupported request reached Codex')

    response = complete(invoke, [{'role': 'user', 'content': 'fixture'}], **command)
    assert response.status_code == 400
    assert response.json()['error']['code'] == 'unsupported_completion_option'


def test_structured_refusal_survives_required_function():
    async def invoke(*_args, **_options):
        return {'text': '{"refusal":"I cannot judge this."}', 'identity': {'effective': 'fixture'}}

    tools = [{'type': 'function', 'function': {'name': 'read'}}]
    response = complete(invoke, [{'role': 'user', 'content': 'fixture'}], tools=tools, tool_choice='required')
    assert response.status_code == 200
    assert response.json()['choices'][0]['message']['refusal'] == 'I cannot judge this.'


@pytest.mark.parametrize(('reason', 'phase', 'status', 'code'), [
    ('SIGN_IN_REQUIRED', False, 403, 'model_auth_required'),
    ('MODEL_REROUTED', True, 422, 'model_identity_rejected'),
    ('TOOLS_UNAVAILABLE', True, 422, 'model_native_tools_denied'),
    ('DELIVERY_UNKNOWN', True, 424, 'model_delivery_unknown'),
    ('RUNTIME_DISCONNECTED', True, 424, 'model_delivery_unknown'),
    ('RUNTIME_DISCONNECTED', False, 503, 'model_unavailable_before_submission'),
])
def test_retry_disposition_depends_on_delivery(reason, phase, status, code):
    async def invoke(*_args, **_options):
        error = CodexError(reason)
        error.turn_submission_started = phase
        raise error

    response = complete(invoke, [{'role': 'user', 'content': 'fixture'}])
    assert response.status_code == status
    assert response.json()['error']['code'] == code


def test_timing_contains_hashed_input_and_native_correlation_only():
    import hashlib

    observations = []
    secret = 'sensitive fixture content'

    async def invoke(*_args, **_options):
        return {'text': 'private answer', 'identity': {'effective': 'fixture'},
                'thread_id': 'thread-1', 'turn_id': 'turn-1', 'runtime_version': '0.175.0'}

    response = complete(invoke, [{'role': 'user', 'content': secret}], observations=observations)
    receipt, = observations
    sent = json.dumps({'model': 'fixture', 'messages': [{'role': 'user', 'content': secret}]}).encode()
    assert receipt['input_sha256'] == hashlib.sha256(sent).hexdigest()
    assert receipt['response_id'] == response.json()['id'] == response.headers['x-request-id']
    assert (receipt['resolved_model'], receipt['runtime_version'], receipt['turn_id']) == ('fixture', '0.175.0', 'turn-1')
    assert receipt['native_trace_status'] == 'unverified'
    assert secret not in repr(receipt) and 'private answer' not in repr(receipt)


def test_native_cap_counts_all_text_items_and_framing():
    from jiuwenswarm.server.runtime.codex_subscription.factory_api import _prepare_completion

    messages = [{'role': 'user', 'content': 'first'}, {'role': 'user', 'content': '雪'}]
    empty = _prepare_completion({'model': 'fixture', 'messages': messages}, 'fixture')
    messages[1]['content'] += 'x' * (LIMIT - sum(map(len, empty.texts)))

    async def invoke(items, **_options):
        assert len(items) == 2 and sum(map(len, items)) == LIMIT
        assert sum(len(item.encode()) for item in items) > LIMIT
        return {'text': 'fixture', 'identity': {'effective': 'fixture'}}

    assert complete(invoke, messages).status_code == 200
    messages[1]['content'] += 'x'
    rejected = complete(invoke, messages)
    assert rejected.status_code == 413
    assert rejected.json()['error']['actual_chars'] == LIMIT + 1
