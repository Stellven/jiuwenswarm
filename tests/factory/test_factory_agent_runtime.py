"""Jiuwen model calls exercise the real scoped Factory MCP and lab mailbox."""
import ast
import asyncio
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
from threading import Thread
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import agent_runtime
from jiuwenswarm.factory.deep_agent_runtime import DEFAULT_MAX_TOOL_OUTPUT_BYTES, compact_text_payload
from jiuwenswarm.factory.lab_manager import LabManager

from test_lab_manager import build, good_report, lab_task


def test_model_api_rejects_plaintext_off_loopback_and_credentials_in_url():
    assert agent_runtime.valid_model_endpoint('https://model.example/v1')
    assert agent_runtime.valid_model_endpoint('http://127.0.0.1:8080/v1')
    assert agent_runtime.valid_model_endpoint('http://[::1]:8080/v1')
    assert not agent_runtime.valid_model_endpoint('http://model.example/v1')
    assert not agent_runtime.valid_model_endpoint('https://user:secret@model.example/v1')
    assert not agent_runtime.valid_model_endpoint('https://model.example/v1?api_key=secret')


def test_model_api_loads_mounted_key_without_serializing_it(tmp_path, monkeypatch):
    from jiuwenswarm.factory.redact import sanitize

    key = tmp_path / 'model-key'
    key.write_text('fixture-from-private-file\n')
    monkeypatch.setenv(agent_runtime.BASE_URL, 'https://model.example/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY_FILE', str(key))
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'fixture-overridden-key')
    secret, _, _ = agent_runtime.model_api_settings('actor')
    assert secret == 'fixture-from-private-file'
    assert sanitize({'detail': f'request rejected: {secret}'}, extra_secrets=(secret,)) == {
        'detail': 'request rejected: <redacted>'}


@pytest.fixture
def model_api(monkeypatch):
    scripted, calls = [], []

    class Endpoint(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append(request)
            message = scripted[len(calls) - 1](request)
            finish = 'tool_calls' if 'tool_calls' in message else 'stop'
            answer = dict(id=f'fixture-{len(calls)}', object='chat.completion', created=1,
                          model=request['model'], choices=[dict(index=0, finish_reason=finish, message=message)])
            body = json.dumps(answer).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(('127.0.0.2', 5175), Endpoint) as server:
        monkeypatch.setenv(agent_runtime.BASE_URL, f'http://127.0.0.2:{server.server_port}/v1')
        monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
        monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-model')
        monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', f'http://127.0.0.2:{server.server_port}/v1')
        monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'review-model')
        monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield scripted, calls
        finally:
            server.shutdown()
            thread.join()


def tool_message(call_id, cc, capability, inputs):
    arguments = json.dumps(dict(cc=cc, capability=capability, inputs=inputs))
    return dict(role='assistant', content=None, tool_calls=[dict(
        id=call_id, type='function', function=dict(name='cc_call', arguments=arguments))])


@pytest.mark.parametrize('structured', [True, False])
@pytest.mark.parametrize('restricted', [True, False])
def test_outgoing_model_request_bounds_cc_receipt(model_api, tmp_path, structured, restricted):
    from mcp.types import CallToolResult, TextContent

    scripted, calls = model_api
    long_value = '多"\\\n' * 4000
    packet = dict.fromkeys(('summary', 'problems', 'findings', 'actor_kits', 'eligible_ccs',
                            'missing', 'failures', 'objective', 'node', 'brief', 'criteria',
                            'outputs', 'inputs'), long_value)
    packet.update(verdict='fail', receipt_path='receipts/check.json')
    if structured:
        receipt = CallToolResult(content=[], structuredContent=packet)
        full_payload = packet
    else:
        block = TextContent(type='text', text=json.dumps(packet, ensure_ascii=False))
        receipt = CallToolResult(content=[block])
        full_payload = [block.model_dump(mode='json')]

    async def call_tool(name, arguments):
        assert name == 'cc_call'
        return receipt

    async def invoke():
        events = asyncio.Queue()
        definition = SimpleNamespace(
            name='cc_call', description='Read the check receipt',
            inputSchema={'type': 'object', 'properties': {
                'cc': {'type': 'string'}, 'capability': {'type': 'string'}, 'inputs': {'type': 'object'},
            }})
        answer = await agent_runtime._invoke_agent(
            agent_runtime.model_api_settings('actor'), 'actor', 'Read the check receipt.', 4,
            SimpleNamespace(call_tool=call_tool), [definition], 'Check it.', 'test-receipt', events, 10,
            authorize=(lambda args: True) if restricted else None, receipt_dir=tmp_path)
        return answer, events

    def read_receipt(request):
        tool_output, = [row['content'] for row in request['messages'] if row['role'] == 'tool']
        return dict(role='assistant', content=None, tool_calls=[dict(
            id='page', type='function', function=dict(name='cc_read_receipt', arguments=json.dumps(
                {'receipt_id': json.loads(tool_output)['receipt_id'], 'limit': 32000})))])

    scripted.append(lambda _: tool_message('check', 'fixture.check', 'status', {}))
    if not restricted:
        scripted.append(read_receipt)
    scripted.append(lambda _: dict(role='assistant', content='Checked the receipt.'))
    answer, events = asyncio.run(invoke())

    assert answer['result_type'] == 'answer'
    expected_tools = ['cc_call'] if restricted else ['cc_call', 'cc_read_receipt']
    assert [tool['function']['name'] for tool in calls[0]['tools']] == expected_tools
    tool_output, = [row['content'] for row in calls[1]['messages'] if row['role'] == 'tool']
    assert len(tool_output.encode('utf-8')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES
    digest = json.loads(tool_output)
    assert digest['_compacted'] and digest['verdict'] == 'fail'
    persisted = Path(digest['receipt_path'])
    assert persisted == tmp_path / hashlib.sha256(json.dumps(
        ['actor', 'test-receipt'], ensure_ascii=True).encode()).hexdigest() / f"{digest['receipt_id']}.json"
    assert events.get_nowait()['event_type'] == 'chat.tool_call'
    recorded = events.get_nowait()
    assert recorded['tool_call_id'] == digest['_receipt_ref']['tool_call_id']
    result = recorded['result']['result']
    assert result['structuredContent' if structured else 'content'] == full_payload
    assert json.loads(persisted.read_text()) == recorded['result']
    if not restricted:
        page_text = [row['content'] for row in calls[2]['messages'] if row['role'] == 'tool'][-1]
        assert len(page_text.encode('utf-8')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES
        page = json.loads(page_text)
        assert page['offset'] == 0
        assert page['next_offset'] == len(page['content'])
        assert persisted.read_text().startswith(page['content'])


def test_jiuwen_scheduler_and_actor_send_through_the_lab_manager(store, tmp_path, monkeypatch, model_api):
    from jiuwenswarm.factory import node_check, node_contract, run_records, scheduler, scheduler_actions, scheduler_handoff, taskgraph
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.node_finalize import draft_final
    from test_lab_manager import v2
    from test_lab_release import EXECUTABLE, LAUNCH, oci_layout, pack

    scripted, calls = model_api
    mailbox = tmp_path / 'mailbox'
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(mailbox))
    task_id = 'native-delivery'
    preliminary = dict(node_id='deliver', kind='deliver', stage='preliminary',
                       objective='Ship the candidate to the LabManager', hands_to='lab_manager',
                       authority_ceiling=dict(effects=['process.exec', 'workspace.read'], workspace='read'),
                       outputs=[dict(name='receipt', kind='lab_request', criteria=['Ship the exact candidate.'])],
                       ccs=[], work=dict(helpful_ccs=['factory.lab_manager']),
                       slots=[{'id': 'bind', 'at': 'ccs', 'kind': 'ccs', 'from': 'catalog'}], verifier={'review': True})
    document = v2()
    document['extensions'][node_contract.EXTENSION] = dict(format=node_contract.FORMAT, nodes=[preliminary])
    path = tmp_path / 'delivery-contract.json'
    path.write_text(json.dumps(document))
    task = store.create_task(dict(task_id=task_id, objective='deliver a lab package', contract_id=str(path),
                                  allowed_effects=['process.exec', 'workspace.read']))
    taskgraph.seed_plan(store, task)
    proposed = draft_final(preliminary)
    proposed['ccs'] = [dict(cc='factory.lab_manager', outputs=['receipt'], checker={'tools': []})]

    def propose(request):
        assert any('Ship the candidate to the LabManager' in row['content']
                   for row in request['messages'] if row['role'] == 'tool')
        return tool_message('propose', 'factory.scheduler', 'propose',
                            dict(node_id='deliver', final=proposed, rationale='Bind the LabManager delivery kit'))

    scripted.extend([
        lambda _: tool_message('brief', 'factory.scheduler', 'brief', dict(node_id='deliver')),
        propose,
        lambda _: dict(role='assistant', content='Submitted the node contract.'),
    ])
    final = scheduler_handoff.finalize_node(store.home, task_id, node_id='deliver')
    assert final['admitted'], final['problems']
    assert final['bound_ccs'] == ['factory.lab_manager']
    session, = run_records.read_briefs(store.home, task_id)
    assert session['briefs'] and session['proposals']
    node, = taskgraph.plan_get(store, task_id)['nodes']
    scheduler.bind_dispatch(store, task_id, node)
    stock, candidate = build(store, task_id, 'a' * 64), build(store, task_id, 'e' * 64)
    subjects = dict(stock=dict(kind='native_build', identity=dict(executable_sha256='a' * 64), build_attempt_id=stock),
                    cache=dict(kind='native_build', identity=dict(executable_sha256='e' * 64), build_attempt_id=candidate))
    work = store.home / 'agent-workspace'
    work.mkdir(exist_ok=True)
    assets = pack(work)
    image = oci_layout(work / 'oci')
    release_args = dict(pack_files=[str(asset) for asset in assets], shard_parts=False,
                        engine=dict(oci_layout=str(image), platform='linux/arm64', profile='spark-gb10',
                                    executable=dict(path='/opt/llamacpp/llama-server',
                                                    sha256=hashlib.sha256(EXECUTABLE).hexdigest())),
                        launch=dict.fromkeys(('A', 'C3'), LAUNCH['A']))

    def last_output(request):
        messages = [row['content'] for row in request['messages'] if row['role'] == 'tool']
        content = messages[-1]
        assert len(content.encode('utf-8')) <= 8192
        receipt = json.loads(content if content.startswith('{') else ast.literal_eval(content)[0]['text'])
        assert receipt['state'] == 'succeeded', receipt.get('diagnostics')
        return receipt['outputs']['result']

    def release(request):
        denied = [row['content'] for row in request['messages'] if row['role'] == 'tool'][-1]
        assert 'UNKNOWN_CC' in denied
        return tool_message('release', 'factory.lab_manager', 'release', release_args)

    def compose(request):
        release = last_output(request)['release_digest']
        return tool_message('compose', 'factory.lab_manager', 'compose', dict(
            lab_task=lab_task(subjects), node_id='deliver', release=release))

    def send(request):
        package = last_output(request)['package_id']
        return tool_message('send', 'factory.lab_manager', 'send', dict(package_id=package, idem_key='native-agent'))

    # Scheduler may exit early on durable admission before consuming its trailing prose call
    sched_calls = len(calls)
    del scripted[sched_calls:]
    scripted.extend([
        lambda _: tool_message('denied', 'factory.builder', 'build', {}),
        release,
        compose,
        send,
        lambda _: dict(role='assistant', content='Delivered to the LabManager mailbox.'),
    ])
    query = json.dumps(dict(node_id='deliver', instructions='Compose and send the lab package.'))
    worker = subprocess.run([sys.executable, '-m', 'jiuwenswarm.factory.node_worker'], text=True,
                            capture_output=True, timeout=120, input=json.dumps(dict(
                                home=str(store.home), task_id=task_id, node_id='deliver', turn=1,
                                session_id='delivery-actor', query=query, grants=['process.exec', 'workspace.read'])))
    assert worker.returncode == 0, worker.stderr
    assert json.loads(worker.stdout.splitlines()[-1]) == {'error': None}
    assert [request['model'] for request in calls] == ['scheduler-model'] * sched_calls + ['actor-model'] * 5
    assert all('Jiuwen Software Factory ' + role in request['messages'][0]['content']
               for request, role in zip(calls, ['scheduler'] * sched_calls + ['actor'] * 5))
    manager = LabManager(store)
    request_id, = manager.mailbox.requests()
    package = manager.mailbox.package(request_id)
    assert package['origin']['task_id'] == task_id
    assert store.read(task_id, request_id + ':request')['kind'] == 'lab_request'
    events = [json.loads(line) for line in (store.home / 'sessions' / (task_id + '.jsonl')).read_text().splitlines()]
    assert [e['tool_call']['arguments']['capability'] for e in events if e.get('event_type') == 'chat.tool_call'] == [
        'build', 'release', 'compose', 'send']

    lab = LabAgent(manager.mailbox, 'fixture-test-lab', 'operator', 'spark-gb10')
    lab.accept(request_id, 'Inspect the package fixture')
    admission = lab.admit(request_id)
    assert admission['decision'] == 'admitted', admission
    assert admission['image']['manifest_digest'] == package['release']['document']['engine']['manifest']['digest']
    files = tmp_path / 'samples.json'
    files.write_text('[50, 49, 23, 24]')
    lab.report(request_id, good_report(), {'samples': files})
    report = manager.report(task_id, request_id)
    assert report['valid']

    scripted.extend([
        lambda _: dict(role='assistant', content=json.dumps(dict(
            verdict='pass', rules=[dict(rule='exact delivery', status='pass', evidence='   ')], findings=[]))),
        lambda _: dict(role='assistant', content=json.dumps(dict(
            verdict='pass', rules=[dict(rule='exact delivery', status='pass', evidence=request_id)], findings=[]))),
        lambda _: dict(role='assistant', content=json.dumps(dict(
            verdict='pass', outputs=[dict(output='receipt', status='pass', evidence=report['evidence_id'])], issues=[]))),
    ])
    checks = node_check.NodeChecks(store)
    subject = {'receipt': {'refs': {'request_id': request_id, 'report_id': report['evidence_id']}}}
    missing_report = {'receipt': {'refs': {'request_id': request_id, 'report_id': 'unrelated-report'}}}
    rejected = checks.start(task_id, 'deliver', 'cc:factory.lab_manager', candidates=missing_report,
                            step_claim='The Test Lab accepted the sealed image and pack.', background=False)
    assert not rejected['passed'] and 'report for this lab request' in rejected['reason']
    assert rejected['agent_reply'] is None
    part = checks.start(task_id, 'deliver', 'cc:factory.lab_manager', candidates=subject,
                        step_claim='The Test Lab accepted the sealed image and pack.', background=False)
    verdict = checks.start(task_id, 'deliver', 'node', candidates=subject, background=False)
    assert part['passed'] and verdict['passed'], (part.get('reason'), verdict.get('reason'))
    assert part['session_id'] != verdict['session_id']
    review_systems = [request['messages'][0] for request in calls[-3:]]
    assert [message['content'].splitlines()[0] for message in review_systems] == ['checker', 'checker', 'node_verifier']
    assert all(message['role'] == 'system' and node_check.REVIEW_EVIDENCE_BOUNDARY in message['content']
               for message in review_systems)
    first_review, corrected_review = [request['messages'][-1]['content'] for request in calls[-3:-1]]
    assert 'Correct the format' in corrected_review
    first_packet, corrected_packet = [json.loads(prompt.splitlines()[-1])
                                      for prompt in (first_review, corrected_review)]
    assert first_packet == corrected_packet and first_packet['session_id'] == part['session_id']
    reviewed_delivery = first_packet['outputs']['receipt']['delivery']
    assert reviewed_delivery['release_digest'] == package['release']['digest']
    reviewed_report, = reviewed_delivery['report']
    assert reviewed_report['values']['admitted_image'] == admission['image']
    assert reviewed_report['values']['admitted_pack_sha256'] == admission['pack']['sha256']
    assert scheduler_actions.complete_verified_node(store, task_id) == 'deliver'


@pytest.mark.parametrize(('kind', 'access', 'parallel', 'granted', 'shared'), [
    ('deliver', 'read', False, True, True),
    ('build', 'read', False, True, False),
    ('deliver', 'write', False, True, False),
    ('deliver', 'read', True, True, False),
    ('deliver', 'read', False, False, False),
])
def test_native_worker_scopes_sibling_delivery_inputs(tmp_path, monkeypatch, kind, access, parallel, granted, shared):
    import asyncio
    from pathlib import Path
    import tomllib
    from jiuwenswarm.factory import agent_runtime, final_binding, lab_manager, node_worker
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.store import ScopeDenied

    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.invalid/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-fixture')
    root = tmp_path / 'agent-workspace'
    owned = root / 'source'
    owned.mkdir(parents=True)
    checkout = tmp_path / 'node-worktrees' / 'delivery' if parallel else owned
    checkout.mkdir(parents=True, exist_ok=True)
    weights = root / 'pinned-input.gguf'
    weights.write_bytes(b'pinned delivery input')
    monkeypatch.setattr(final_binding, 'require_final', lambda *args, **kwargs: dict(
        final=dict(kind=kind, authority_ceiling=dict(workspace=access, effects=['process.exec', 'workspace.read']))))

    def read_release(self, task_id, *, pack_files, scope_root, actor_node):
        assert task_id == 'run' and actor_node == 'deliver'
        assert scope_root == root and Path(pack_files[0]).read_bytes() == b'pinned delivery input'
        return dict(release_digest='fixture')

    monkeypatch.setattr(lab_manager.LabManager, 'release', read_release)

    async def native_stream(request, config, *, role):
        cc = tomllib.loads(config.read_text(encoding='utf-8'))['mcp_servers']['cc']
        workspace = root if shared else checkout
        assert cc['env']['FACTORY_WORKSPACE'] == json.loads(request.params['query'])['workspace'] == str(workspace)
        assert cc['args'][cc['args'].index('--workspace') + 1] == str(workspace)
        assert ('workspace.write' in cc['args']) is not shared
        monkeypatch.setenv('FACTORY_WORKSPACE', cc['env']['FACTORY_WORKSPACE'])
        monkeypatch.setenv('FACTORY_NODE_ID', cc['env']['FACTORY_NODE_ID'])
        with Controller(tmp_path).store as release_store:
            scoped = release_store.scoped('run')
            if shared:
                assert lab_manager.dispatch(scoped, 'run', 'release', dict(pack_files=[str(weights)])) == dict(
                    release_digest='fixture')
            else:
                with pytest.raises(ScopeDenied, match='inside the agent workspace'):
                    lab_manager.dispatch(scoped, 'run', 'release', dict(pack_files=[str(weights)]))
        yield dict(event_type='chat.response', text='Delivery workspace checked.')

    monkeypatch.setattr(agent_runtime, 'runtime_stream', native_stream)
    with Controller(tmp_path).store as store:
        effects = ['process.exec', 'workspace.read', 'workspace.write']
        store.create_task(dict(task_id='run', objective='stage delivery', allowed_effects=effects,
                               source=dict(subpath='source', pre_integration_commit='a' * 40)))
        error = asyncio.run(node_worker._run(dict(home=tmp_path, task_id='run', node_id='deliver', cwd=checkout,
            query=json.dumps(dict(node_id='deliver')), turn=1, session_id='deliver-1',
            grants=effects if granted else ['process.exec', 'workspace.write'])))
        assert error is None


def test_bound_tool_payload_enforces_total_budget_across_multipart_list():
    multipart = [{'type': 'text', 'text': f'chunk-{i}-' + ('x' * 6000)} for i in range(10)]
    bounded = compact_text_payload(multipart)
    assert len(bounded.encode('utf-8')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES
    assert json.loads(bounded)['_compacted'] is True

    # Dict payload preserves receipt identity fields while enforcing total budget.
    big_dict = {'call': 'call-123', 'key': 'key-456', 'state': 'succeeded', 'outputs': {'blob': 'y' * 80000}}
    bounded = compact_text_payload(big_dict)
    assert len(bounded.encode('utf-8')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES
    bounded_dict = json.loads(bounded)
    assert bounded_dict['_compacted'] is True
    assert bounded_dict['call'] == 'call-123'
    assert bounded_dict['key'] == 'key-456'


@pytest.mark.asyncio
async def test_receipt_reader_preserves_full_pages_under_json_escaping(tmp_path):
    sample = {'result': {'structuredContent': {'log': '\u2603' * 18000, 'passed': True}}}
    path = agent_runtime._persist_tool_receipt(tmp_path, 'retained', sample)
    reader = agent_runtime._receipt_reader_tool(tmp_path, asyncio.Queue(), agent_id='fixture')
    assert 'error' in json.loads(await reader.invoke({'receipt_id': '../retained'}))
    isolated_reader = agent_runtime._receipt_reader_tool(tmp_path / 'other-session', asyncio.Queue(), agent_id='other')
    assert 'error' in json.loads(await isolated_reader.invoke({'receipt_id': 'retained'}))

    offset = 0
    pages = []
    while offset is not None:
        page_text = await reader.invoke({'receipt_id': 'retained', 'offset': offset, 'limit': 32000})
        page = json.loads(page_text)
        assert page['offset'] == offset
        assert page['content']
        assert len(page_text.encode('utf-8')) <= DEFAULT_MAX_TOOL_OUTPUT_BYTES
        pages.append(page['content'])
        offset = page['next_offset']
    assert len(pages) > 1
    assert ''.join(pages) == agent_runtime.read_tool_receipt(path)['content']
    assert json.loads(''.join(pages)) == sample


@pytest.fixture
def invoke_receipt_tool(tmp_path):
    from mcp.types import TextContent

    async def invoke(payload, *, extra_secrets=(), events=None):
        async def call_tool(name, arguments):
            return SimpleNamespace(
                structuredContent=payload, isError=False,
                content=[TextContent(type='text', text=json.dumps(payload))],
            )

        tool = agent_runtime._tool(
            SimpleNamespace(call_tool=call_tool),
            SimpleNamespace(name='fixture', description=None, inputSchema={'type': 'object'}),
            events if events is not None else asyncio.Queue(), 1, 'fixture',
            receipt_dir=tmp_path / 'receipts', extra_secrets=extra_secrets,
        )
        return json.loads(await tool.invoke({}))

    return invoke


@pytest.mark.asyncio
async def test_tool_receipt_redacts_structured_and_text_content(tmp_path, monkeypatch, invoke_receipt_tool):
    env_key = 'fixture-from-environment'
    mounted_key = 'fixture-from-mounted-file'
    monkeypatch.setenv('FIXTURE_API_KEY', env_key)
    payload = {
        'api_key': 'short-fixture',
        'detail': f'Credentials echoed in text: {env_key} and {mounted_key}',
        'log': 'x' * agent_runtime.MAX_TOOL_RESULT_CHARS,
    }
    response = await invoke_receipt_tool(payload, extra_secrets=(mounted_key,))
    receipt_id = response['receipt_id']
    receipt_dir = tmp_path / 'receipts'
    path = receipt_dir / f'{receipt_id}.json'
    raw = path.read_text(encoding='utf-8')
    for secret in (payload['api_key'], env_key, mounted_key):
        assert secret not in raw
    result = json.loads(raw)['result']
    clean = {**payload, 'api_key': '<redacted>', 'detail': 'Credentials echoed in text: <redacted> and <redacted>'}
    assert result['structuredContent'] == clean
    assert json.loads(result['content'][0]['text']) == clean

    legacy = {'result': {'structuredContent': payload, 'content': [{'type': 'text', 'text': json.dumps(payload)}]}}
    (receipt_dir / 'legacy.json').write_text(json.dumps(legacy), encoding='utf-8')
    reader = agent_runtime._receipt_reader_tool(receipt_dir, asyncio.Queue(), 'fixture', extra_secrets=(mounted_key,))
    offset = 0
    pages = []
    while offset is not None:
        page = json.loads(await reader.invoke({'receipt_id': 'legacy', 'offset': offset}))
        pages.append(page['content'])
        offset = page['next_offset']
    result = json.loads(''.join(pages))['result']
    assert result['structuredContent'] == clean
    assert json.loads(result['content'][0]['text']) == clean


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['surrogate', 'write', 'replace'])
async def test_tool_receipt_failure_cleans_up_and_omits_receipt_id(
        failure, tmp_path, monkeypatch, invoke_receipt_tool):
    write_text = Path.write_text

    def partial_write(path, data, **kwargs):
        write_text(path, data[:10], **kwargs)
        raise OSError('fixture write failure')

    def failed_replace(source, target):
        raise OSError('fixture rename failure')

    if failure == 'write':
        monkeypatch.setattr(Path, 'write_text', partial_write)
    elif failure == 'replace':
        monkeypatch.setattr(agent_runtime.os, 'replace', failed_replace)
    payload = {'log': 'x' * agent_runtime.MAX_TOOL_RESULT_CHARS}
    if failure == 'surrogate':
        payload['log'] += '\ud800'

    async def run(request, mcp_path, role, events, settings):
        response = await invoke_receipt_tool(payload, events=events)
        assert response['_compacted'] is True
        assert 'receipt_id' not in response
        assert 'receipt_path' not in response
        events.put_nowait({'event_type': 'chat.final', 'content': 'complete'})

    monkeypatch.setattr(agent_runtime, '_run', run)
    monkeypatch.setattr(agent_runtime, 'model_api_settings', lambda *args: ('not-required', '', ''))
    request = SimpleNamespace(params={}, session_id='fixture')
    events = [event async for event in agent_runtime.runtime_stream(request, None, role='actor')]
    assert [event['event_type'] for event in events] == ['chat.tool_call', 'chat.tool_result', 'chat.final']
    json.dumps(events, ensure_ascii=False).encode('utf-8')
    assert not list((tmp_path / 'receipts').glob('*'))


@pytest.mark.asyncio
@pytest.mark.parametrize('arguments', [{'limit': 'bad'}, {'offset': None}, {'offset': 1.5}, {'limit': True}])
async def test_receipt_reader_rejects_invalid_pagination(tmp_path, arguments):
    agent_runtime._persist_tool_receipt(tmp_path, 'retained', {'result': 'fixture'})
    reader = agent_runtime._receipt_reader_tool(tmp_path, asyncio.Queue(), 'fixture')
    # Exercise the handler even when the tool adapter would reject or coerce the arguments.
    response = json.loads(await reader._func(receipt_id='retained', **arguments))
    assert response == {'error': 'Receipt offset and limit must be integers.'}


@pytest.mark.parametrize(('configured', 'expected'), [('invalid', '40'), ('12', '12')])
def test_actor_iterations_import_handles_invalid_configuration(monkeypatch, configured, expected):
    monkeypatch.setenv('FACTORY_ACTOR_ITERATIONS', configured)
    result = subprocess.check_output(
        [sys.executable, '-c', 'from jiuwenswarm.factory.agent_runtime import ACTOR_ITERATIONS; print(ACTOR_ITERATIONS)'],
        text=True,
    )
    assert result.strip() == expected
