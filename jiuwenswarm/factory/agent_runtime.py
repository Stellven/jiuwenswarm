"""Run Factory scheduler and actor turns with Jiuwen and the scoped CC tool server."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import ipaddress
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit
import uuid


BASE_URL = 'FACTORY_AGENT_OPENAI_BASE_URL'
MODEL = {'actor': 'FACTORY_ACTOR_MODEL', 'scheduler': 'FACTORY_SCHEDULER_MODEL', 'planner': 'FACTORY_PLANNER_MODEL'}
REVIEW_PRIVATE_ENV = ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD')


def valid_model_endpoint(endpoint):
    try:
        url = urlsplit(endpoint)
        host = url.hostname
        if (not host or url.port == 0 or url.username is not None or url.password is not None or url.query
                or url.fragment or any(char.isspace() for char in endpoint)):
            return False
        if url.scheme == 'https':
            return True
        if url.scheme != 'http':
            return False
        return host == 'localhost' or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def runtime_problems(role, *, model=None):
    problems = []
    if not valid_model_endpoint(os.environ.get(BASE_URL, '').strip()):
        problems.append(f'{BASE_URL} must name an HTTPS model API or an HTTP loopback endpoint')
    if not (model or os.environ.get(MODEL[role], '')).strip():
        problems.append(f'{MODEL[role]} must name the {role} model')
    return problems


def read_api_key(name):
    if filename := os.environ.get(f'{name}_FILE'):
        try:
            secret = Path(filename).read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            raise ValueError(f'{name}_FILE must name a readable key file') from None
        if not secret:
            raise ValueError(f'{name}_FILE is empty')
        return secret
    return os.environ.get(name) or 'not-required'


def model_api_settings(role, model=None):
    """Resolve the Factory's model API credentials and model for this role."""
    if problems := runtime_problems(role, model=model):
        raise ValueError('; '.join(problems))
    return (read_api_key('FACTORY_AGENT_API_KEY'), os.environ[BASE_URL].strip(),
            (model or os.environ[MODEL[role]]).strip())


def _tool(client, definition, events, timeout, agent_id):
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    name = definition.name
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
        raise ValueError(f'Factory tool name cannot be sent to the model API: {name}')

    async def call(**arguments):
        call_id = uuid.uuid4().hex
        events.put_nowait(dict(event_type='chat.tool_call', tool_call=dict(
            name=f'cc.{name}', tool_call_id=call_id, arguments=arguments)))
        try:
            result = await asyncio.wait_for(client.call_tool(name, arguments), timeout)
            content = [item.model_dump(mode='json') for item in result.content]
            if result.isError:
                payload = {'error': 'Factory tool failed', 'content': [item.text for item in result.content
                                                                       if item.type == 'text']}
            else:
                payload = result.structuredContent
                if payload is None:
                    payload = content
            receipt = {'status': 'error' if result.isError else 'success',
                       'result': {'content': content, 'isError': result.isError}}
        except (OSError, TimeoutError) as exc:
            payload = {'error': f'{type(exc).__name__}: {exc}'}
            receipt = payload
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name=f'cc.{name}', result=receipt))
        return payload

    return LocalFunction(ToolCard(id=f'{agent_id}-{name}', name=name, description=definition.description or name,
                                 input_params=definition.inputSchema), call)


async def _run(request, mcp_path, role, events, settings):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

    with Path(mcp_path).open('rb') as stream:
        server = tomllib.load(stream)['mcp_servers']['cc']
    env = {key: os.environ[key] for key in server.get('env_vars', ()) if key in os.environ}
    env.update(server.get('env', {}))
    if role == 'actor' and 'factory_turn' in request.params:
        env['FACTORY_TURN'] = str(request.params['factory_turn'])
    params = StdioServerParameters(command=server['command'], args=server['args'], env=env,
                                   cwd=env['FACTORY_WORKSPACE'])
    api_key, base_url, model = settings
    config = ReActAgentConfig().configure_model_client('OpenAI', api_key, base_url, model, verify_ssl=True)
    config.configure_prompt_template([{'role': 'system', 'content':
        f'You are the Jiuwen Software Factory {role}. Use the scoped Factory tools to act on the task. '
        'Use cc_list to discover capabilities and cc_call to invoke them. Use the source workbench to '
        'inspect or edit source when it is authorized. Keep artifacts, checks and decisions in the Factory store.'
        + (f' Your assigned Factory workspace is {Path(env["FACTORY_WORKSPACE"]).resolve()}.'
           if role == 'actor' else '')}])
    config.configure_parallel_tool_calls(False)
    # A repair turn needs room for discovery, evidence reads, and an admitted action.
    # The controller still bounds each turn by the task's remaining wall-clock budget.
    config.configure_max_iterations(20 if role == 'actor' else 16)
    agent = ReActAgent(AgentCard(id=f'factory-{role}-{uuid.uuid4().hex}', name=role))
    agent.configure(config)
    timeout = server.get('tool_timeout_sec', 120)
    session_timeout = timedelta(seconds=max(server.get('startup_timeout_sec', 60), timeout))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=session_timeout) as client:
            await client.initialize()
            page = await client.list_tools()
            registered = []
            try:
                for definition in page.tools:
                    tool = _tool(client, definition, events, timeout, agent.card.id)
                    if not agent.ability_manager.add_ability(tool.card, tool).added:
                        raise RuntimeError(f'Jiuwen could not register the Factory tool {definition.name}')
                    registered.append(definition.name)
                result = await agent.invoke({'query': request.params['query'], 'conversation_id': request.request_id})
            finally:
                agent.ability_manager.remove_ability(registered)
                await agent.clear_session(request.request_id)
    if result.get('result_type') != 'answer':
        raise RuntimeError(f'Jiuwen {role} did not complete the turn: {str(result.get("output"))[:300]}')
    events.put_nowait(dict(event_type='chat.final', content=result.get('output', '')))


async def runtime_stream(request, mcp_path, *, role):
    """Adapt native Jiuwen execution events to the Factory's existing turn recorder."""
    from .redact import sanitize

    try:
        settings = model_api_settings(role, request.params.get('model_name'))
    except ValueError as exc:
        yield dict(event_type='chat.error', code='TURN_FAILED', detail=str(exc))
        return
    events = asyncio.Queue()
    identity = {'session_id': request.session_id}
    if 'factory_turn' in request.params:
        identity['turn'] = request.params['factory_turn']

    async def run():
        try:
            await _run(request, mcp_path, role, events, settings)
        except Exception as exc:
            events.put_nowait(dict(event_type='chat.error', code='TURN_FAILED',
                                   detail=f'{type(exc).__name__}: {exc}'))
        finally:
            events.put_nowait(None)

    turn = asyncio.create_task(run())
    try:
        while (event := await events.get()) is not None:
            yield sanitize(dict(event, **identity), extra_secrets=(settings[0],) if settings[0] != 'not-required' else ())
    finally:
        if not turn.done():
            turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
