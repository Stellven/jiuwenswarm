"""Run Factory scheduler and actor turns with Jiuwen and the scoped CC tool server."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import tomllib
from urllib.parse import urlsplit
import uuid

from .redact import sanitize
from .scheduler_agent import SCHEDULER_ITERATION_EXHAUSTED


BASE_URL = 'FACTORY_AGENT_OPENAI_BASE_URL'
MODEL = {'actor': 'FACTORY_ACTOR_MODEL', 'scheduler': 'FACTORY_SCHEDULER_MODEL', 'planner': 'FACTORY_PLANNER_MODEL'}
REVIEW_PRIVATE_ENV = ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD')
try:
    ACTOR_ITERATIONS = int(os.environ.get('FACTORY_ACTOR_ITERATIONS', '64'))
except ValueError:
    ACTOR_ITERATIONS = 64
HANDOFF_ITERATIONS = 5
ITERATIONS_EXHAUSTED = 'Max iterations reached without completion'


class SchedulerIterationExhausted(RuntimeError):
    """DeepAgent exhausted the Scheduler's native iteration bound."""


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


def read_api_key(name, *, environ=None):
    env = os.environ if environ is None else environ
    if filename := env.get(f'{name}_FILE'):
        try:
            secret = Path(filename).read_text(encoding='utf-8').strip()
        except (OSError, UnicodeError):
            raise ValueError(f'{name}_FILE must name a readable key file') from None
        if not secret:
            raise ValueError(f'{name}_FILE is empty')
        return secret
    return env.get(name) or 'not-required'


def model_api_settings(role, model=None):
    """Resolve the Factory's model API credentials and model for this role."""
    if problems := runtime_problems(role, model=model):
        raise ValueError('; '.join(problems))
    return (read_api_key('FACTORY_AGENT_API_KEY'), os.environ[BASE_URL].strip(),
            (model or os.environ[MODEL[role]]).strip())


MAX_TOOL_RESULT_CHARS = 32000
MAX_TOOL_OUTPUT_BYTES = 8192


def _serialized_len(obj):
    """Worst-case JSON wire length (ensure_ascii=True covers both ASCII and UTF-8 serializers)."""
    return len(json.dumps(obj, ensure_ascii=True, default=str))


def _fit_prefix(text, build, limit):
    """Fit the longest prefix along with its page metadata."""
    best = build('')
    if _serialized_len(best) > limit:
        return None
    lo, hi = 1, len(text)
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = build(text[:mid])
        if _serialized_len(candidate) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _sanitize_receipt(payload, *, extra_secrets=()):
    result = payload.get('result') if isinstance(payload, dict) else None
    content = result.get('content') if isinstance(result, dict) else None
    if isinstance(content, list):
        # FastMCP may duplicate structured data in text items. Scrub credential fields there too.
        content = [
            {**item, 'text': _sanitize_receipt_text(item['text'], extra_secrets)}
            if isinstance(item, dict) and item.get('type') == 'text' and isinstance(item.get('text'), str)
            else item
            for item in content
        ]
        payload = {**payload, 'result': {**result, 'content': content}}
    return sanitize(payload, extra_secrets=extra_secrets)


def _sanitize_receipt_text(text, extra_secrets):
    try:
        value = json.loads(text)
    except ValueError:
        return text
    clean = sanitize(value, extra_secrets=extra_secrets)
    return json.dumps(clean, ensure_ascii=False) if clean != value else text


def _persist_tool_receipt(receipt_dir, receipt_id, payload, *, extra_secrets=()):
    """Persist the untruncated tool payload after scrubbing credentials."""
    if not receipt_dir or not receipt_id:
        return None
    tmp = None
    try:
        clean = _sanitize_receipt(payload, extra_secrets=extra_secrets)
        root = Path(receipt_dir)
        root.mkdir(parents=True, exist_ok=True)
        safe_id = re.sub(r'[^A-Za-z0-9_.-]', '_', str(receipt_id))[:128] or uuid.uuid4().hex
        target = root / f'{safe_id}.json'
        tmp = root / f'.{safe_id}.{uuid.uuid4().hex}.tmp'
        tmp.write_text(json.dumps(clean, ensure_ascii=False, default=str), encoding='utf-8')
        os.replace(tmp, target)
        return str(target)
    except (OSError, UnicodeError):
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return None


def _scheduler_model_brief(payload, receipt_id):
    """Keep the editable final and capsule summaries together in the first tool result."""
    limit = MAX_TOOL_OUTPUT_BYTES
    if isinstance(payload, list) and len(payload) == 1 and isinstance(payload[0], dict):
        try:
            payload = json.loads(payload[0].get('text', ''))
        except (TypeError, ValueError):
            return None
    if not isinstance(payload, dict):
        return None
    outputs = payload.get('outputs')
    brief = outputs.get('brief') if isinstance(outputs, dict) else None
    if not isinstance(brief, dict) or not isinstance(brief.get('draft_final'), dict):
        return None
    result = {'brief': {'draft_final': brief['draft_final']}}
    if receipt_id is not None:
        result['receipt_id'] = receipt_id
    if _serialized_len(result) > limit:
        return None
    summary = result['brief']
    preliminary = brief.get('preliminary') or {}
    failure = brief.get('failure') or {}
    capsules = brief.get('capsules') or {}
    sections = {
        'latest_operator_note': brief.get('latest_operator_note'),
        'slots': preliminary.get('slots'),
        'bounds': preliminary.get('bounds'),
        'failure': {key: failure[key] for key in ('failed_check', 'reason', 'issues', 'capsule_findings')
                    if key in failure},
        'refusals': (brief.get('refusals') or [])[-2:],
        'inputs': brief.get('inputs'),
    }
    for key, value in sections.items():
        if value and _serialized_len({**result, 'brief': {**summary, key: value}}) <= limit:
            summary[key] = value
    if capsules:
        for purpose_length in (72, 48, 24, 0):
            projected = {name: entry.get('purpose', '')[:purpose_length] for name, entry in capsules.items()}
            if _serialized_len({**result, 'brief': {**summary, 'capsules': projected}}) <= limit:
                summary['capsules'] = projected
                break
        else:
            projected = {}
        for name, entry in capsules.items():
            if name not in projected:
                continue
            tools = entry.get('checker_tools_by_output')
            if not tools:
                continue
            purpose = projected[name]
            projected[name] = {'purpose': purpose, 'checker_tools_by_output': tools}
            if _serialized_len(result) > limit:
                projected[name] = purpose
    rule = brief.get('rule')
    if rule and _serialized_len({**result, 'brief': {**summary, 'rule': rule}}) <= limit:
        summary['rule'] = rule
    return result


def read_tool_receipt(receipt_path, *, offset=0, limit=MAX_TOOL_RESULT_CHARS, extra_secrets=()):
    """Read a slice of a redacted receipt, including receipts written before redaction."""
    text = Path(receipt_path).read_text(encoding='utf-8')
    payload = json.loads(text)
    clean = _sanitize_receipt(payload, extra_secrets=extra_secrets)
    if clean != payload:
        text = json.dumps(clean, ensure_ascii=False)
    start = max(offset, 0)
    end = start + max(limit, 0)
    return dict(
        path=str(receipt_path),
        offset=start,
        total_chars=len(text),
        truncated=end < len(text),
        content=text[start:end],
    )


def _tool(client, definition, events, timeout, agent_id, authorize=None, *, receipt_dir=None, extra_secrets=()):
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    from .deep_agent_runtime import DEFAULT_MAX_TOOL_OUTPUT_BYTES, compact_text_payload, tool_payload_text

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
                structured_content = result.structuredContent
                payload = structured_content if structured_content is not None else content
            receipt = {'status': 'error' if result.isError else 'success',
                       'result': {'content': content, 'structuredContent': result.structuredContent,
                                  'isError': result.isError}}
        except (OSError, TimeoutError) as exc:
            payload = {'error': f'{type(exc).__name__}: {exc}'}
            receipt = payload
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name=f'cc.{name}', result=receipt))
        if (name == 'cc_call' and arguments.get('cc') == 'factory.scheduler'
                and arguments.get('capability') == 'brief'):
            brief = _scheduler_model_brief(payload, call_id)
            if brief is not None:
                if not _persist_tool_receipt(receipt_dir, call_id, receipt, extra_secrets=extra_secrets):
                    brief.pop('receipt_id', None)
                return json.dumps(brief, ensure_ascii=True)
        if len(tool_payload_text(payload).encode('utf-8', errors='replace')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES:
            return payload
        receipt_path = _persist_tool_receipt(receipt_dir, call_id, receipt, extra_secrets=extra_secrets)
        return compact_text_payload(payload, receipt_ref=call_id, receipt_path=receipt_path)

    return LocalFunction(ToolCard(id=f'{agent_id}-{name}', name=name, description=definition.description or name,
                                 input_params=definition.inputSchema), call)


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


def _receipt_reader_tool(receipt_dir, events, agent_id, *, extra_secrets=()):
    """Read-only tool allowing a live agent to paginate a redacted receipt after truncation."""
    from openjiuwen.core.foundation.tool import LocalFunction, ToolCard

    from .deep_agent_runtime import DEFAULT_MAX_TOOL_OUTPUT_BYTES

    root = Path(receipt_dir).resolve()
    page_budget = DEFAULT_MAX_TOOL_OUTPUT_BYTES
    schema = {
        'type': 'object',
        'properties': {
            'receipt_id': {'type': 'string', 'description': 'The receipt_id returned in a truncated tool response.'},
            'offset': {'type': 'integer', 'default': 0,
                       'description': 'Use next_offset from the previous page, or 0 to start.'},
            'limit': {'type': 'integer', 'default': page_budget,
                      'description': 'Maximum characters to return (capped at tool budget).'},
        },
        'required': ['receipt_id'],
    }

    async def call(receipt_id: str, offset: int = 0, limit: int = page_budget):
        call_id = uuid.uuid4().hex
        arguments = {'receipt_id': receipt_id, 'offset': offset, 'limit': limit}
        events.put_nowait(dict(event_type='chat.tool_call', tool_call=dict(
            name='cc.cc_read_receipt', tool_call_id=call_id, arguments=arguments)))
        if not isinstance(receipt_id, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}', receipt_id):
            payload = {'error': 'Invalid receipt_id; must match [A-Za-z0-9_.-]{1,128}'}
        elif type(offset) is not int or type(limit) is not int:
            payload = {'error': 'Receipt offset and limit must be integers.'}
        else:
            candidate = (root / f'{receipt_id}.json').resolve()
            if candidate.parent != root or not candidate.is_file():
                payload = {'error': f'Receipt not found: {receipt_id}'}
            else:
                capped = min(max(limit, 1), page_budget)
                try:
                    payload = read_tool_receipt(candidate, offset=offset, limit=capped, extra_secrets=extra_secrets)
                except (OSError, ValueError):
                    payload = {'error': f'Receipt could not be read: {receipt_id}'}

            if 'content' in payload:
                # JSON escaping can make a character slice exceed the serialized result budget.
                content = payload.pop('content')
                offset = payload['offset']
                total = payload['total_chars']

                def page(prefix):
                    next_offset = offset + len(prefix)
                    return dict(payload, content=prefix, truncated=next_offset < total,
                                next_offset=next_offset if next_offset < total else None)

                payload = _fit_prefix(content, page, page_budget)
                if payload is None:
                    payload = {'error': 'Receipt page metadata exceeds the tool response budget.'}
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name='cc.cc_read_receipt', result=payload))
        return json.dumps(payload, ensure_ascii=True)

    return LocalFunction(
        ToolCard(
            id=f'{agent_id}-cc_read_receipt',
            name='cc_read_receipt',
            description='Read a paginated slice of a redacted tool receipt by receipt_id.',
            input_params=schema,
        ),
        call,
    )


async def _invoke_agent(settings, role, instructions, iterations, client, definitions, query, session_id, events, timeout,
                        authorize=None, *, receipt_dir=None):
    from .deep_agent_runtime import invoke_factory_deep_agent

    api_key, base_url, model = settings
    extra_secrets = (api_key,) if api_key != 'not-required' else ()
    if receipt_dir:
        scope = hashlib.sha256(json.dumps([role, session_id], ensure_ascii=True).encode()).hexdigest()
        receipt_dir = Path(receipt_dir) / scope

    agent_id = f'factory-{role}-{uuid.uuid4().hex}'
    tools = [_tool(client, definition, events, timeout, agent_id, authorize,
                   receipt_dir=receipt_dir, extra_secrets=extra_secrets)
             for definition in definitions
             if authorize is None or definition.name != 'cc_read_receipt']
    if receipt_dir and authorize is None and all(tool.card.name != 'cc_read_receipt' for tool in tools):
        tools.append(_receipt_reader_tool(receipt_dir, events, agent_id, extra_secrets=extra_secrets))
    return await invoke_factory_deep_agent(
        role=role,
        api_key=api_key,
        base_url=base_url,
        model_name=model,
        system_prompt=instructions,
        query=query,
        session_id=session_id,
        tools=tools,
        max_iterations=iterations,
        agent_id=agent_id,
        retry_transport=True,
    )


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
        'Factory produces source diffs and prepares compatible quantizations. Lab Manager owns target '
        'compilation, image assembly and execution. For source custody, do not build or run inference in '
        'Factory. For an explicitly compiled handoff, use the admitted artifact and existing launch settings. '
        'Do not add hooks to a delivery. Hand off each verified candidate as soon as it is ready. '
        'Use cc_call to invoke capabilities. A node brief already lists its bound actor_kits, including '
        'capabilities and materials. Use cc_list for missing catalog information. On a repair, start '
        'from the specific checker finding and cited source location in the retained checkout. Read '
        'the kit material relevant to that finding. Use the source workbench to '
        'inspect or edit source when it is authorized. Keep artifacts, checks and decisions in the Factory store.')
    if role == 'actor':
        instructions += (f' Your assigned Factory workspace is {Path(env["FACTORY_WORKSPACE"]).resolve()}. '
                         'Use the host-captured diff identity from node check receipts for checker claims. '
                         'Local patch diagnostics can serialize the same source changes differently.')
    query = request.params['query']
    packet = _handoff_packet(query, env) if role == 'actor' else None
    from .deep_agent_runtime import SCHEDULER_HARD_BUDGET
    iterations = ACTOR_ITERATIONS if role == 'actor' else SCHEDULER_HARD_BUDGET
    timeout = server.get('tool_timeout_sec', 120)
    session_timeout = timedelta(seconds=max(server.get('startup_timeout_sec', 60), timeout))
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer, read_timeout_seconds=session_timeout) as client:
            await client.initialize()
            page = await client.list_tools()
            if role in {'actor', 'scheduler'}:
                instructions += (' Batch independent read-only tool calls (cc_source_find, cc_describe, '
                                 'source_workbench.read, scheduler.capsule, evidence.read) in parallel within a single turn. '
                                 'Stop exploratory searches as soon as the pinned profile and target edit sites are confirmed, '
                                 'and commit your diff or decision promptly.')
            if role == 'actor' and any(tool.name == 'cc_source_recheck_ranges' for tool in page.tools):
                instructions += (' For Workbench source evidence, call cc_source_recheck_ranges with the exact byte '
                                 'ranges. Publish an observation through factory.evidence.publish with this node in '
                                 'values.node_id and the returned workbench object verbatim in values.workbench. '
                                 'Submit that observation ID in candidates[output].refs.evidence_ids for the '
                                 'Source Workbench check.')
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
            receipt_dir = (
                env.get('FACTORY_RECEIPT_DIR')
                or (str(Path(env['FACTORY_HOME']) / 'tool-receipts') if env.get('FACTORY_HOME') else None)
                or (str(Path(env['CC_STORE']) / 'tool-receipts') if env.get('CC_STORE') else None)
            )
            if receipt_dir and env.get('FACTORY_TASK_ID'):
                task_scope = hashlib.sha256(env['FACTORY_TASK_ID'].encode()).hexdigest()
                receipt_dir = Path(receipt_dir) / task_scope
            handoff_tools = [tool for tool in page.tools if tool.name == 'cc_call'] if packet else []
            result = await _invoke_agent(settings, role, instructions,
                                         iterations,
                                         client, page.tools, query, request.request_id, events, timeout,
                                         receipt_dir=receipt_dir)
            if (handoff_tools and result.get('result_type') == 'error'
                    and result.get('output') == ITERATIONS_EXHAUSTED
                    and await _has_working_diff(packet['checkout'])):
                events.put_nowait(dict(event_type='factory.actor_handoff', node_id=packet['node_id'],
                                       reason='iteration budget reached; retained diff awaiting checks'))
                result = await _invoke_agent(settings, role, HANDOFF_INSTRUCTIONS, HANDOFF_ITERATIONS,
                                             client, handoff_tools, json.dumps(packet), request.request_id + '-handoff',
                                             events, timeout, authorize=lambda args: _handoff_allows(packet, args),
                                             receipt_dir=receipt_dir)
    # The pinned ReAct runtime returns this exact terminal result when its loop
    # exhausts. A model answer, tool result or exception detail is not this result.
    if role == 'scheduler' and result == {'result_type': 'error', 'output': ITERATIONS_EXHAUSTED}:
        raise SchedulerIterationExhausted(ITERATIONS_EXHAUSTED)
    if result.get('result_type') != 'answer':
        raise RuntimeError(f'Jiuwen {role} did not complete the turn: {str(result.get("output"))[:300]}')
    events.put_nowait(dict(event_type='chat.final', content=result.get('output', '')))


async def runtime_stream(request, mcp_path, *, role):
    """Adapt native Jiuwen execution events to the Factory's existing turn recorder."""
    from .transport import TRANSIENT_TRANSPORT, TransientTransportError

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
            cause = exc
            while isinstance(cause, BaseExceptionGroup) and len(cause.exceptions) == 1:
                cause = cause.exceptions[0]
            if isinstance(cause, TransientTransportError):
                code = TRANSIENT_TRANSPORT
            elif role == 'scheduler' and isinstance(cause, SchedulerIterationExhausted):
                code = SCHEDULER_ITERATION_EXHAUSTED
            else:
                code = 'TURN_FAILED'
            events.put_nowait(dict(event_type='chat.error', code=code,
                                   detail=f'{type(cause).__name__}: {cause}'[:500]))
        finally:
            events.put_nowait(None)

    turn = asyncio.create_task(run())
    try:
        extra_secrets = (settings[0],) if settings[0] != 'not-required' else ()
        while (event := await events.get()) is not None:
            yield sanitize(dict(event, **identity), extra_secrets=extra_secrets, encoding_errors='backslashreplace')
    finally:
        if not turn.done():
            turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
