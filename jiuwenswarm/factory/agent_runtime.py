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

from .redact import sanitize


BASE_URL = 'FACTORY_AGENT_OPENAI_BASE_URL'
MODEL = {'actor': 'FACTORY_ACTOR_MODEL', 'scheduler': 'FACTORY_SCHEDULER_MODEL', 'planner': 'FACTORY_PLANNER_MODEL'}
REVIEW_PRIVATE_ENV = ('FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE', 'FACTORY_REVIEW_CMD')
try:
    ACTOR_ITERATIONS = int(os.environ.get('FACTORY_ACTOR_ITERATIONS', '40'))
except ValueError:
    ACTOR_ITERATIONS = 40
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


MAX_TOOL_RESULT_CHARS = 32000


def _serialized_len(obj):
    """Worst-case JSON wire length (ensure_ascii=True covers both ASCII and UTF-8 serializers)."""
    return len(json.dumps(obj, ensure_ascii=True, default=str))


def _fit_prefix(text, build, limit):
    """Binary-search the longest prefix of text such that _serialized_len(build(prefix, omitted)) <= limit."""
    total = len(text)
    if _serialized_len(build('', total)) > limit:
        return None
    lo, hi = 0, total
    best = build('', total)
    while lo <= hi:
        mid = (lo + hi) // 2
        candidate = build(text[:mid], total - mid)
        if _serialized_len(candidate) <= limit:
            best = candidate
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _extract_receipt_meta(payload):
    """Collect receipt identifiers from top-level dicts, FastMCP {'result': ...} wrappers, or JSON text items."""
    meta = {}
    keys = ('call', 'key', 'state', 'status', 'reason', 'error')

    def absorb(mapping):
        if not isinstance(mapping, dict):
            return
        for k in keys:
            if k not in meta and k in mapping and mapping[k] is not None:
                meta[k] = mapping[k]

    if isinstance(payload, dict):
        absorb(payload)
        absorb(payload.get('result'))
    elif isinstance(payload, list):
        for item in payload:
            if isinstance(item, dict):
                absorb(item)
                text = item.get('text')
                if isinstance(text, str) and text.lstrip().startswith('{'):
                    try:
                        parsed = json.loads(text)
                    except ValueError:
                        parsed = None
                    if isinstance(parsed, dict):
                        absorb(parsed)
                        absorb(parsed.get('result'))
    return meta


def _receipt_hint(meta, receipt_path=None, receipt_id=None):
    parts = []
    if meta.get('call'):
        parts.append(f"call={meta['call']}")
    if meta.get('key'):
        parts.append(f"key={meta['key']}")
    if receipt_id:
        parts.append(f'receipt_id={receipt_id}')
    if receipt_path:
        parts.append(f'full receipt at {receipt_path}')
    elif not receipt_id:
        parts.append('tool receipt unavailable')
    return '; '.join(parts)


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


def _bound_field_value(value, max_chars):
    """Bound an arbitrary copied dict field (e.g. long error or reason) to fit within max_chars serialized."""
    if max_chars <= 0:
        return None
    if _serialized_len(value) <= max_chars:
        return value
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, default=str)
    fitted = _fit_prefix(text, lambda prefix, omitted: f'{prefix}... [truncated {omitted} chars]', max_chars)
    if fitted is not None:
        return fitted
    fitted = _fit_prefix(text, lambda prefix, _omitted: prefix, max_chars)
    return fitted if fitted is not None else ''


def _bound_tool_payload(payload, limit=MAX_TOOL_RESULT_CHARS, *, receipt_path=None, receipt_id=None):
    """Enforce one strict serialized character budget across an entire MCP tool response.

    Guarantees len(json.dumps(result, ensure_ascii=True, default=str)) <= limit (and therefore
    also <= limit under ensure_ascii=False) across strings, multipart lists, dicts, escaping,
    truncation notices, and long copied error fields while preserving receipt identifiers/path.
    """
    limit = max(int(limit), 16)
    if _serialized_len(payload) <= limit:
        return payload

    meta = _extract_receipt_meta(payload)
    hint = _receipt_hint(meta, receipt_path=receipt_path, receipt_id=receipt_id)

    if isinstance(payload, str):
        fitted = _fit_prefix(
            payload,
            lambda prefix, omitted: f'{prefix}\n... [truncated {omitted} chars; {hint}]',
            limit,
        )
        if fitted is not None:
            return fitted
        fitted = _fit_prefix(payload, lambda prefix, omitted: f'{prefix}...[+{omitted}]', limit)
        if fitted is not None:
            return fitted
        return _fit_prefix(payload, lambda prefix, _omitted: prefix, limit) or ''

    raw_all = json.dumps(payload, ensure_ascii=True, default=str)

    if isinstance(payload, list):
        def make_notice(dropped_count):
            return {
                'type': 'text',
                'text': (
                    f'[truncated {dropped_count} remaining response item(s); '
                    f'total {len(raw_all)} serialized chars exceeded {limit} budget; {hint}]'
                ),
            }

        out = []
        dropped = 0
        for idx, item in enumerate(payload):
            remaining_after = len(payload) - idx - 1
            probe = out + [item] + ([make_notice(remaining_after)] if remaining_after > 0 else [])
            if _serialized_len(probe) <= limit:
                out.append(item)
                continue
            if isinstance(item, dict) and isinstance(item.get('text'), str):
                tail = [make_notice(remaining_after)] if remaining_after > 0 else []
                # Preserve non-text metadata only if it leaves room; otherwise keep minimal {'type', 'text'}.
                base_item = {k: v for k, v in item.items() if k != 'text'}
                if _serialized_len(out + [{**base_item, 'text': ''}] + tail) > limit:
                    base_item = {'type': item.get('type', 'text')}
                fitted_list = _fit_prefix(
                    item['text'],
                    lambda prefix, omitted: out + [
                        {**base_item, 'text': f'{prefix}\n... [truncated {omitted} chars; {hint}]'}
                    ] + tail,
                    limit,
                )
                if fitted_list is not None:
                    return fitted_list
            dropped = len(payload) - idx
            break

        if dropped > 0:
            notice = make_notice(dropped)
            if _serialized_len(out + [notice]) <= limit:
                out.append(notice)
                return out
            # Shrink notice text to fit remaining budget; if needed, drop trailing items so notice fits.
            while out and _serialized_len(out + [{'type': 'text', 'text': '[truncated]'}]) > limit:
                out.pop()
                dropped += 1
            short_notice_text = f'[truncated {dropped} item(s); {hint}]'
            fitted_notice = _fit_prefix(
                short_notice_text,
                lambda prefix, _omitted: out + [{'type': 'text', 'text': prefix}],
                limit,
            )
            if fitted_notice is not None:
                return fitted_notice
            if out and _serialized_len(out) <= limit:
                return out
            return []
        return out

    if isinstance(payload, dict):
        summary = {'truncated': True, 'original_chars': len(raw_all)}
        if receipt_id and _serialized_len({**summary, 'receipt_id': receipt_id}) <= limit:
            summary['receipt_id'] = receipt_id
        if receipt_path and _serialized_len({**summary, 'receipt_path': receipt_path}) <= limit:
            summary['receipt_path'] = receipt_path

        # Copy compact identifiers first so huge error/reason fields cannot crowd out receipt identity.
        id_keys = ('call', 'key', 'state', 'status')
        text_keys = ('reason', 'error')
        for k in id_keys:
            if k in meta:
                rem = limit - _serialized_len(summary) - len(json.dumps(k)) - 8
                bounded_val = _bound_field_value(meta[k], rem)
                if bounded_val is not None and _serialized_len({**summary, k: bounded_val}) <= limit:
                    summary[k] = bounded_val

        present_text_keys = [k for k in text_keys if k in meta]
        for idx, k in enumerate(present_text_keys):
            rem = limit - _serialized_len(summary) - len(json.dumps(k)) - 8
            # Split remaining budget fairly across multiple long text fields (e.g. reason + error).
            slots_left = len(present_text_keys) - idx
            share = rem if slots_left <= 1 else max(rem // slots_left, 32)
            bounded_val = _bound_field_value(meta[k], share)
            if bounded_val is not None and _serialized_len({**summary, k: bounded_val}) <= limit:
                summary[k] = bounded_val

        if _serialized_len({**summary, 'preview': ''}) < limit:
            fitted_summary = _fit_prefix(
                raw_all,
                lambda prefix, _omitted: {**summary, 'preview': prefix},
                limit,
            )
            if fitted_summary is not None and fitted_summary.get('preview'):
                return fitted_summary
        if _serialized_len(summary) <= limit:
            return summary
        minimal = {'truncated': True}
        return minimal if _serialized_len(minimal) <= limit else {}

    fitted = _fit_prefix(
        raw_all,
        lambda prefix, omitted: f'{prefix}\n... [truncated {omitted} chars; {hint}]',
        limit,
    )
    if fitted is not None:
        return fitted
    return _fit_prefix(raw_all, lambda prefix, _omitted: prefix, limit) or ''


def _tool(client, definition, events, timeout, agent_id, authorize=None, *, receipt_dir=None, extra_secrets=()):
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
                return _bound_tool_payload(payload)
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
                       'result': {'content': content, 'structuredContent': result.structuredContent,
                                  'isError': result.isError}}
        except (OSError, TimeoutError) as exc:
            payload = {'error': f'{type(exc).__name__}: {exc}'}
            receipt = payload
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name=f'cc.{name}', result=receipt))
        receipt_path = None
        if _serialized_len(payload) > MAX_TOOL_RESULT_CHARS:
            receipt_path = _persist_tool_receipt(receipt_dir, call_id, receipt, extra_secrets=extra_secrets)
        return _bound_tool_payload(payload, receipt_path=receipt_path, receipt_id=call_id if receipt_path else None)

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

    root = Path(receipt_dir).resolve()
    schema = {
        'type': 'object',
        'properties': {
            'receipt_id': {'type': 'string', 'description': 'The receipt_id returned in a truncated tool response.'},
            'offset': {'type': 'integer', 'default': 0,
                       'description': 'Use next_offset from the previous page, or 0 to start.'},
            'limit': {'type': 'integer', 'default': 16000,
                      'description': 'Maximum characters to return (capped at tool budget).'},
        },
        'required': ['receipt_id'],
    }

    async def call(receipt_id: str, offset: int = 0, limit: int = 16000):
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
                capped = min(max(limit, 1), MAX_TOOL_RESULT_CHARS)
                try:
                    payload = read_tool_receipt(candidate, offset=offset, limit=capped, extra_secrets=extra_secrets)
                except (OSError, ValueError):
                    payload = {'error': f'Receipt could not be read: {receipt_id}'}

            if 'content' in payload:
                # JSON escaping can make a character slice exceed the serialized result budget.
                content = payload.pop('content')
                offset = payload['offset']
                total = payload['total_chars']

                def page(prefix, _omitted):
                    next_offset = offset + len(prefix)
                    return dict(payload, content=prefix, truncated=next_offset < total,
                                next_offset=next_offset if next_offset < total else None)

                payload = _fit_prefix(content, page, MAX_TOOL_RESULT_CHARS)
                if payload is None:
                    payload = {'error': 'Receipt page metadata exceeds the tool response budget.'}
        events.put_nowait(dict(event_type='chat.tool_result', tool_call_id=call_id,
                               tool_name='cc.cc_read_receipt', result=payload))
        return _bound_tool_payload(payload, receipt_id=receipt_id)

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
    from openjiuwen.core.single_agent import AgentCard, ReActAgent, ReActAgentConfig

    api_key, base_url, model = settings
    extra_secrets = (api_key,) if api_key != 'not-required' else ()
    if receipt_dir:
        import hashlib

        scope = hashlib.sha256(json.dumps([role, session_id], ensure_ascii=True).encode()).hexdigest()
        receipt_dir = Path(receipt_dir) / scope
    config = ReActAgentConfig().configure_model_client('OpenAI', api_key, base_url, model, verify_ssl=True)
    config.configure_prompt_template([{'role': 'system', 'content': instructions}])
    config.configure_parallel_tool_calls(False)
    config.configure_max_iterations(iterations)
    agent = ReActAgent(AgentCard(id=f'factory-{role}-{uuid.uuid4().hex}', name=role))
    agent.configure(config)
    registered = []
    try:
        for definition in definitions:
            tool = _tool(client, definition, events, timeout, agent.card.id, authorize,
                         receipt_dir=receipt_dir, extra_secrets=extra_secrets)
            if not agent.ability_manager.add_ability(tool.card, tool).added:
                raise RuntimeError(f'Jiuwen could not register the Factory tool {definition.name}')
            registered.append(definition.name)
        if receipt_dir and authorize is None and 'cc_read_receipt' not in registered:
            reader = _receipt_reader_tool(receipt_dir, events, agent.card.id, extra_secrets=extra_secrets)
            if agent.ability_manager.add_ability(reader.card, reader).added:
                registered.append('cc_read_receipt')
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
    iterations = ACTOR_ITERATIONS if role == 'actor' else 16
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
            receipt_dir = (
                env.get('FACTORY_RECEIPT_DIR')
                or (str(Path(env['FACTORY_HOME']) / 'tool-receipts') if env.get('FACTORY_HOME') else None)
                or (str(Path(env['CC_STORE']) / 'tool-receipts') if env.get('CC_STORE') else None)
            )
            if receipt_dir and env.get('FACTORY_TASK_ID'):
                import hashlib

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
    if result.get('result_type') != 'answer':
        raise RuntimeError(f'Jiuwen {role} did not complete the turn: {str(result.get("output"))[:300]}')
    events.put_nowait(dict(event_type='chat.final', content=result.get('output', '')))


async def runtime_stream(request, mcp_path, *, role):
    """Adapt native Jiuwen execution events to the Factory's existing turn recorder."""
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
        extra_secrets = (settings[0],) if settings[0] != 'not-required' else ()
        while (event := await events.get()) is not None:
            yield sanitize(dict(event, **identity), extra_secrets=extra_secrets, encoding_errors='backslashreplace')
    finally:
        if not turn.done():
            turn.cancel()
        await asyncio.gather(turn, return_exceptions=True)
