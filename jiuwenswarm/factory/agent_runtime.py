"""Run Factory scheduler and actor turns with Jiuwen and the scoped CC tool server."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import ipaddress
import json
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit
import uuid


BASE_URL = 'FACTORY_AGENT_OPENAI_BASE_URL'
MODEL = {'actor': 'FACTORY_ACTOR_MODEL', 'scheduler': 'FACTORY_SCHEDULER_MODEL', 'planner': 'FACTORY_PLANNER_MODEL'}
REVIEW_PRIVATE_ENV = ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD')
ACTOR_ITERATIONS = 20
HANDOFF_ITERATIONS = 5
ITERATIONS_EXHAUSTED = 'Max iterations reached without completion'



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


def _is_cc_receipt(value):
    return (isinstance(value, dict) and value.get('cc') == '2'
            and isinstance(value.get('call'), str) and isinstance(value.get('capability'), str)
            and 'state' in value and 'outputs' in value)


def _model_cc_receipt(receipt):
    """Omit repeated package and workspace inventories from the model context only."""
    if not _is_cc_receipt(receipt):
        return receipt
    provenance = receipt.get('provenance')
    if not isinstance(provenance, dict):
        return receipt
    compact = dict(provenance)
    if isinstance(packages := compact.pop('packages', None), list):
        compact['package_count'] = len(packages)
    snapshots = compact.get('workspace_before')
    if isinstance(snapshots, dict):
        projected = {}
        for handle, snapshot in snapshots.items():
            files = snapshot.get('files') if isinstance(snapshot, dict) else None
            if not isinstance(files, list) or not isinstance(snapshot.get('digest'), str):
                projected[handle] = snapshot
                continue
            projected[handle] = {key: value for key, value in snapshot.items() if key != 'files'}
            projected[handle]['file_count'] = len(files)
        compact['workspace_before'] = projected
    return {**receipt, 'provenance': compact}

def _model_tool_payload(name, payload, content):
    if name != 'cc_call':
        return content if payload is None else payload
    if payload is not None:
        return _model_cc_receipt(payload)
    # Factory cc_call may return the same receipt as a single pretty-printed MCP text block.
    # Only unwrap a known receipt. Other text and mixed content are opaque to this adapter.
    if len(content) == 1 and content[0].get('type') == 'text':
        try:
            value = json.loads(content[0]['text'])
        except (KeyError, TypeError, ValueError):
            pass
        else:
            if _is_cc_receipt(value):
                return _model_cc_receipt(value)
    return content


def _render_model_tool_payload(payload):
    if _is_cc_receipt(payload):
        return json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    return str(payload)


def _tool(client, definition, events, timeout, agent_id, authorize=None):
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    name = definition.name
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', name):
        raise ValueError(f'Factory tool name cannot be sent to the model API: {name}')

    async def call(**arguments):
        call_id = uuid.uuid4().hex
        events.put_nowait(dict(event_type='chat.tool_call', tool_call=dict(
            name=f'cc.{name}', tool_call_id=call_id, arguments=arguments)))
        try:
            if authorize is not None and not authorize(arguments):
                payload = {'error': 'The handoff permits only checks of the retained candidate for this node.'}
                events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                                       tool_name=f'cc.{name}', result=payload))
                return payload
            result = await asyncio.wait_for(client.call_tool(name, arguments), timeout)
            content = [item.model_dump(mode='json') for item in result.content]
            if result.isError:
                payload = {'error': 'Factory tool failed', 'content': [item.text for item in result.content
                                                                       if item.type == 'text']}
            else:
                payload = _model_tool_payload(name, result.structuredContent, content)
            receipt = {'status': 'error' if result.isError else 'success',
                       'result': {'content': content, 'isError': result.isError}}
        except (OSError, TimeoutError) as exc:
            payload = {'error': f'{type(exc).__name__}: {exc}'}
            receipt = payload
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name=f'cc.{name}', result=receipt))
        return payload

    card = ToolCard(id=f'{agent_id}-{name}', name=name, description=definition.description or name,
                    input_params=definition.inputSchema)
    if name == 'cc_call':
        return LocalFunction(card, call, render=_render_model_tool_payload)
    return LocalFunction(card, call)


def _handoff_packet(query, env):
    """Use only the finalized single-checkout diff contract from the host's turn query."""
    try:
        payload = json.loads(query)
        node = payload['node']
        node_id, checkout = payload['node_id'], Path(payload['checkout']).resolve()
        outputs = node['outputs']
        if (node_id != env.get('FACTORY_NODE_ID') or checkout != Path(env['FACTORY_WORKSPACE']).resolve()
                or not node.get('final_contract') or not outputs
                or any(out['kind'] != 'diff' for out in outputs) or not (checkout / '.git').exists()):
            return None
        names = [out['name'] for out in outputs]
        checks = {f'cc:{entry["cc"]}': entry['outputs'] for entry in node['capsule_checks']}
    except (TypeError, ValueError, KeyError, OSError):
        return None
    if not checks:
        return None
    if (node.get('verifier') or {}).get('review'):
        checks['node'] = names
    return dict(node_id=node_id, checkout=str(checkout), objective=node['objective'],
                outputs=outputs, checks=checks)


def _handoff_allows(packet, arguments):
    """Permit verification against the same checkout, with no source edits or substitute inputs."""
    inputs = arguments.get('inputs')
    if arguments.get('cc') != 'factory.node_check' or not isinstance(inputs, dict):
        return False
    if inputs.get('node_id') != packet['node_id']:
        return False
    operation = arguments.get('capability')
    if operation == 'status':
        return set(inputs) == {'node_id'}
    if operation != 'start' or set(inputs) - {'node_id', 'output', 'candidates', 'step_claim'}:
        return False
    output = inputs.get('output')
    names = packet['checks'].get(output) if isinstance(output, str) else None
    return bool(names) and inputs.get('candidates') == {
        name: {'checkout': packet['checkout']} for name in names}


async def _has_working_diff(checkout):
    """Avoid spending a handoff on a pristine checkout, and do not refresh its index."""
    try:
        process = await asyncio.create_subprocess_exec(
            'git', '--no-optional-locks', 'status', '--porcelain', '--untracked-files=normal',
            cwd=checkout, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    except OSError:
        return False
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), 5)
    except (TimeoutError, asyncio.CancelledError) as exc:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
        await process.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        return False
    return process.returncode == 0 and bool(stdout.strip())


async def _invoke_agent(settings, role, instructions, iterations, client, definitions, query, session_id, events, timeout,
                        authorize=None):
    from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

    api_key, base_url, model = settings
    config = ReActAgentConfig().configure_model_client('OpenAI', api_key, base_url, model, verify_ssl=True)
    config.configure_prompt_template([{'role': 'system', 'content': instructions}])
    config.configure_parallel_tool_calls(False)
    config.configure_max_iterations(iterations)
    agent = ReActAgent(AgentCard(id=f'factory-{role}-{uuid.uuid4().hex}', name=role))
    agent.configure(config)
    registered = []
    try:
        for definition in definitions:
            tool = _tool(client, definition, events, timeout, agent.card.id, authorize)
            if not agent.ability_manager.add_ability(tool.card, tool).added:
                raise RuntimeError(f'Jiuwen could not register the Factory tool {definition.name}')
            registered.append(definition.name)
        return await agent.invoke({'query': query, 'conversation_id': session_id})
    finally:
        agent.ability_manager.remove_ability(registered)
        await agent.clear_session(session_id)


HANDOFF_INSTRUCTIONS = (
    'You are the Jiuwen Software Factory actor completing a bounded handoff after source work. '
    'Review the existing working diff through the same host checks. Do not claim validation or runtime results '
    'unless a receipt supports them. Use cc_call with cc=factory.node_check and capability=status, '
    'inputs={node_id}, once. For each pending capsule use capability=start with '
    'inputs={node_id, output, candidates, step_claim}. The checks map gives the output selector and names. '
    'For each required name set candidates[name]={checkout: checkout} using the exact path supplied. '
    'Use a factual step claim about what the retained working diff is intended to implement and what remains unverified. '
    'When capsule submissions already pass, use selector node with all output candidates if available. '
    'End the turn after submitting the needed asynchronous checks. If blocked, state the concrete blocker.'
)


async def _run(request, mcp_path, role, events, settings):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    with Path(mcp_path).open('rb') as stream:
        server = tomllib.load(stream)['mcp_servers']['cc']
    env = {key: os.environ[key] for key in server.get('env_vars', ()) if key in os.environ}
    env.update(server.get('env', {}))
    if role == 'actor' and 'factory_turn' in request.params:
        env['FACTORY_TURN'] = str(request.params['factory_turn'])
    params = StdioServerParameters(command=server['command'], args=server['args'], env=env,
                                   cwd=env['FACTORY_WORKSPACE'])
    instructions = (f'You are the Jiuwen Software Factory {role}. Use the scoped Factory tools to act on the task. '
        'Use cc_call to invoke capabilities. A node brief already lists its bound actor_kits, including '
        'capabilities and materials. Use cc_list for missing catalog information. On a repair, start '
        'from the specific checker finding and cited source location in the retained checkout. Read '
        'the kit material relevant to that finding. Use the source workbench to '
        'inspect or edit source when it is authorized. Keep artifacts, checks and decisions in the Factory store.')
    if role == 'actor':
        instructions += f' Your assigned Factory workspace is {Path(env["FACTORY_WORKSPACE"]).resolve()}.'
    query = request.params['query']
    packet = _handoff_packet(query, env) if role == 'actor' else None
    iterations = 16
    if role == 'actor':
        configured = os.environ.get('FACTORY_ACTOR_ITERATIONS', str(ACTOR_ITERATIONS))
        if not configured.isdecimal() or not 1 <= int(configured) <= 80:
            raise ValueError('FACTORY_ACTOR_ITERATIONS must be between 1 and 80')
        iterations = int(configured)
    timeout = server.get('tool_timeout_sec', 120)
    session_timeout = timedelta(seconds=max(server.get('startup_timeout_sec', 60), timeout))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=session_timeout) as client:
            await client.initialize()
            page = await client.list_tools()
            if role == 'actor' and {'cc_source_find', 'cc_source_edit'} <= {tool.name for tool in page.tools}:
                instructions += (' Use cc_source_find to locate call sites by literal and cc_source_edit to edit '
                                 'without guessing byte offsets or digests. Batch independent anchors for the '
                                 'same file with also_find. For a line number from a capsule source map, pass '
                                 'path and start_line alone. Once you have a safe edit, apply it and use the '
                                 'remaining turn to check the candidate or advance the next concrete source change.')
            if role == 'actor' and any(tool.name == 'cc_source_apply_input' for tool in page.tools):
                instructions += (' If a repair supplies a retained Source Workbench input, inspect its origin '
                                 'and destination and use cc_source_apply_input with its artifact ID, SHA256 '
                                 'and path. On a stale preimage, inspect and reconcile the existing edits.')
            handoff_tools = [tool for tool in page.tools if tool.name == 'cc_call'] if packet else []
            result = await _invoke_agent(settings, role, instructions,
                                         iterations,
                                         client, page.tools, query, request.request_id, events, timeout)
            if (handoff_tools and result.get('result_type') == 'error'
                    and result.get('output') == ITERATIONS_EXHAUSTED
                    and await _has_working_diff(packet['checkout'])):
                events.put_nowait(dict(event_type='factory.actor_handoff', node_id=packet['node_id'],
                                       reason='iteration budget reached; retained diff awaiting checks'))
                result = await _invoke_agent(settings, role, HANDOFF_INSTRUCTIONS, HANDOFF_ITERATIONS,
                                             client, handoff_tools, json.dumps(packet), request.request_id + '-handoff',
                                             events, timeout, authorize=lambda args: _handoff_allows(packet, args))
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
