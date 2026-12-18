"""Offline Cockpit admission and deterministic Factory agent replay."""

from test_cockpit_tailnet_server import create_cockpit_app
from fastapi.testclient import TestClient
import pytest

RUNS = '/api/factory/cockpit/continuous-runs'
PROMPT = 'Optimize Granite 4.0 H Tiny on bluezone-sm89 with stock Q4_K_M and f16 KV.'


def test_missing_reviewer_is_a_visible_admission_blocker(tmp_path, monkeypatch, wave_java):
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor

    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(tmp_path / 'runs'))
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.delenv('FACTORY_REVIEW_MODEL', raising=False)
    monkeypatch.delenv('FACTORY_REVIEW_CMD', raising=False)

    dispatched = []

    def unexpected_dispatch(*args):
        dispatched.append(True)
        raise AssertionError('An unconfigured reviewer must prevent dispatch')

    monkeypatch.setattr(WaveExecutor, 'run', unexpected_dispatch)
    with TestClient(create_cockpit_app(read_only=False, lab_url='', rsi_url='',
                                      rsi_ops_dir=tmp_path)) as client:
        response = client.post(RUNS, json={'prompt': PROMPT})
        assert response.status_code == 400, response.text
        detail = response.json()['detail']
        assert 'FACTORY_REVIEW_MODEL' in detail['message']
        status = client.get(RUNS).json()
        assert status['blocker'] == detail
        assert status['campaigns'] == []
    assert not dispatched and not (tmp_path / 'runs').exists()


def _fixture_worker(request_path, result_path):
    """Replay the tool trajectory against a disposable checkout and the native host."""
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from hashlib import sha256
    import json
    from pathlib import Path
    import sys

    from jiuwenswarm.ccv2.agent_mcp import build
    from jiuwenswarm.factory import actor_source_tools, agent_runtime, lab_build, node_check, node_worker, scheduler, taskgraph
    from jiuwenswarm.factory.api import dispatch
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.gui_wave_executor import read_object, scheduler_failure, write_json
    from jiuwenswarm.factory.node_finalize import draft_final
    from jiuwenswarm.factory.lab_agent import LabAgent, build_summary
    from jiuwenswarm.factory.lab_manager import LabManager
    from jiuwenswarm.factory.source_claim import CC as workbench
    from jiuwenswarm.factory.store import Store
    from test_lab_build import RECIPES, git
    from test_lab_manager import good_report, lab_task
    from test_node_contracts import tiny_nodes, write_contract
    from test_node_kit_fixtures import RoleReviewer, judge_candidate

    spec = read_object(request_path)
    root = request_path.parent
    wave, task_id = spec['wave_id'], spec['campaign_id']
    if spec['prompt'].endswith('[replay stale metrics]'):
        report = root / 'lab-report.json'
        report.write_bytes((root.parent / 'run5.48' / 'lab-report.json').read_bytes())
        _publish_replay_wave(root, spec, sha256(report.read_bytes()).hexdigest())
        return
    source_path = 'src/llama-context.cpp'
    source = 'int main() { return 0; }\n'
    builder = 'backend.build_cuda_decode_optimizer'
    inspector = 'factory.engine_inspector'
    cut = 'integrate_matvec'
    exhaust = spec['prompt'].endswith('[replay exhaustion]')
    document = tiny_nodes()
    integrate, _, send = document['nodes']
    integrate.update(node_id=cut, predecessors=['inspect_engine'], hands_to='deliver',
                     inputs=[{'name': 'map', 'from': 'inspect_engine.engine_map'}])
    send.update(predecessors=[cut], inputs=[{'name': 'change', 'from': cut + '.change'}])
    send['ccs'][0]['cc'] = 'factory.lab_manager'
    document['nodes'] = [{
        'node_id': 'inspect_engine', 'kind': 'inspect', 'stage': 'preliminary', 'hands_to': cut,
        'objective': 'Inspect the source and cite the exact decode entry point.',
        'outputs': [{'name': 'engine_map', 'kind': 'evidence', 'criteria': ['Identify the decode entry point.']}],
        'ccs': [dict(cc=cc, outputs=['engine_map'], checker={'tools': []}) for cc in (inspector, workbench)],
        'verifier': {'review': True},
    }, integrate, send]
    with pytest.MonkeyPatch.context() as env, Store(root / 'factory-1') as store:
        from jiuwenswarm.factory import scheduler_brief
        native_ccs = node_check.capsule_folder(inspector).parent
        env.setattr(lab_build, 'RECIPES', RECIPES)
        env.setenv('FACTORY_LAB_MAILBOX', str(root / 'mailbox'))
        env.setenv('FACTORY_LAB_ROUTE', 'mailbox')
        checkout = store.home / 'agent-workspace' / 'source'
        checkout.mkdir(parents=True)
        (checkout / 'src').mkdir()
        (checkout / source_path).write_text(source)
        (checkout / 'CMakeLists.txt').write_text(
            'cmake_minimum_required(VERSION 3.10)\nproject(hello CXX)\nadd_executable(hello src/llama-context.cpp)\n')
        git(checkout, 'init', '-q')
        git(checkout, 'add', '--all')
        git(checkout, 'commit', '-qm', 'Stock source for agent replay')
        base = git(checkout, 'rev-parse', 'HEAD')
        integrate['work'] = {'helpful_ccs': [builder]}
        integrate['ccs'][0].update(cc=builder, checker={'tools': [
            dict(tool=builder + '.verify', stage='native CC execution', outputs=['change'],
                 inputs={'base_commit': base}),
        ]})
        grants = ['workspace.read', 'workspace.write', 'process.exec']
        if exhaust:
            document['nodes'].pop(0)
            integrate.pop('predecessors')
            integrate['inputs'] = [{'name': 'source', 'from': 'task:source'}]
        path = write_contract(root, document)
        contract = Path(path).read_bytes()
        task = store.create_task(dict(task_id=task_id, objective=spec['prompt'],
                                      contract_id=path, allowed_effects=grants,
                                      source=dict(subpath='source', pre_integration_commit=base),
                                      constraints=dict(local_commits=True, lab_delivery='custody',
                                                       contract_sha256=sha256(contract).hexdigest()),
                                      budget=dict(max_turns=12, wall_clock_s=60)))
        store.put_artifact(task_id, 'replay-contract', contract, 'application/json', None)
        taskgraph.seed_plan(store, task)
        store.advance_decision(task_id, 0, {'hypothesis': 'Guard the matvec path and measure stock parity'})
        checks = node_check.NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[native_ccs])
        trajectory = []

        def finalize(node_id, *, exhaust=False):
            if node_id != cut:
                preliminary = next(node for node in document['nodes'] if node['node_id'] == node_id)
                admitted = scheduler.finalize(store, task_id, node_id, draft_final(preliminary),
                                               'Replay a pinned proposal for this node.')
                assert admitted['admitted'], admitted
                return next(node for node in taskgraph.plan_get(store, task_id)['nodes'] if node['node_id'] == node_id)

            def respond(_home, _task, _node, *, attempt, turn, **_kwargs):
                from jiuwenswarm.factory import scheduler_agent

                async def replay_stream(_request):
                    trajectory.append((node_id, 'scheduler.brief'))
                    inputs = {'node_id': node_id}
                    yield dict(event_type='chat.tool_call', tool_call={
                        'name': 'cc.cc_call', 'tool_call_id': 'replay-brief',
                        'arguments': dict(cc='factory.scheduler', capability='brief', inputs=inputs),
                    })
                    brief = dispatch(store, task_id, 'scheduler.brief', {'inputs': inputs})['brief']
                    assert scheduler_brief._size(brief) < 16 * 1024
                    wire = agent_runtime._scheduler_model_brief({'outputs': {'brief': brief}}, 'replay-brief')
                    assert agent_runtime._serialized_len(wire) <= 8192
                    rendered = wire['brief']
                    assert rendered['capsules'].keys() == brief['capsules'].keys()
                    yield dict(event_type='chat.tool_result', tool_call_id='replay-brief', result=wire)
                    if exhaust:
                        yield dict(event_type='chat.error', code=scheduler_agent.SCHEDULER_ITERATION_EXHAUSTED)
                        return
                    [claim] = rendered['inputs']['map']['value']['engine_map_hypotheses']
                    assert 'default-off switch' in claim['hypotheses'][0]
                    trajectory.append((node_id, 'scheduler.propose'))
                    inputs = dict(node_id=node_id, final=rendered['draft_final'],
                                  rationale='Bind the recorded candidate.')
                    yield dict(event_type='chat.tool_call', tool_call={
                        'name': 'cc.cc_call', 'tool_call_id': 'replay-propose',
                        'arguments': dict(cc='factory.scheduler', capability='propose', inputs=inputs),
                    })
                    result = dispatch(store, task_id, 'scheduler.propose', {'inputs': inputs})['result']
                    assert result['admitted'], result
                    yield dict(event_type='chat.tool_result', tool_call_id='replay-propose', result=result)

                with pytest.MonkeyPatch.context() as scoped:
                    scoped.setenv('FACTORY_AGENT_ROLE', 'scheduler')
                    scoped.setenv('FACTORY_SCHEDULER_TURN', turn)
                    outcome = asyncio.run(scheduler_agent.turn(store.home, task_id, node_id, attempt,
                                                               stream=replay_stream, model='offline-replay'))
                return 0 if outcome == 'ok' else scheduler_agent.TURN_FAILURES[outcome]

            def logged_response(*args, **kwargs):
                import traceback

                try:
                    return respond(*args, **kwargs)
                except Exception:
                    traceback.print_exc()
                    raise

            Controller(store=store, scheduler=logged_response)._run_scheduler_node(task_id, {}, node_id)
            outcome = scheduler.turn_outcomes(store, task_id, node_id)[-1]
            assert outcome['outcome'] == ('iteration_exhausted' if exhaust else 'admitted'), outcome
            return next(node for node in taskgraph.plan_get(store, task_id)['nodes'] if node['node_id'] == node_id)

        def close(node_id, evidence):
            rev = taskgraph.plan_get(store, task_id)['rev']
            taskgraph.plan_patch(store, task_id, {'update': [
                dict(node_id=node_id, state='done', evidence_ids=evidence),
            ]}, rev, 1)

        if exhaust:
            from jiuwenswarm.factory.run_pause import current

            finalize(cut, exhaust=True)
            pause = current(store, task_id)
            assert pause['failure_classification'] == 'iteration_exhausted'
            write_json(result_path, {'status': 'failed', 'error': scheduler_failure(wave, {
                'outcome': 'paused', 'paused': pause,
            })})
            return

        inspect = finalize('inspect_engine')
        binding = scheduler.bind_dispatch(store, task_id, inspect)
        for key, value in dict(FACTORY_HOME=store.home, FACTORY_TASK_ID=task_id,
                               FACTORY_NODE_ID='inspect_engine', FACTORY_WORKSPACE=checkout,
                               FACTORY_ACTOR_DISPATCH_DIGEST=binding['digest'], FACTORY_PYTHON=sys.executable,
                               FACTORY_AGENT_ROLE='actor').items():
            env.setenv(key, str(value))
        catalog = node_worker.actor_catalog([native_ccs], store.home / 'ccstore', grants, checkout,
                                            store.home, task_id, 'inspect_engine')
        actor = build(catalog)
        actor_source_tools.register(actor, catalog)

        async def inspect_calls():
            async def invoke(tool, **arguments):
                trajectory.append(('inspect_engine', tool))
                raw = await actor.call_tool(tool, arguments)
                return raw[1] if isinstance(raw, tuple) else json.loads(raw[0].text)

            inspected = await invoke('cc_call', cc=inspector, capability='inspect', inputs={'source': 'workspace'})
            assert inspected['state'] == 'succeeded', inspected
            scoped = await invoke('cc_source_recheck_ranges', expected_head=base, ranges=[
                dict(path=source_path, sha256=sha256(source.encode()).hexdigest(), offset=0, end_offset=len(source)),
            ])
            trajectory.append(('inspect_engine', 'evidence.publish'))
            published = dispatch(store, task_id, 'evidence.publish', {'inputs': {
                'type': 'observation', 'record': {'kind': 'engine_map', 'values': {
                    'node_id': 'inspect_engine', 'output': 'engine_map', 'workbench': scoped['workbench'],
                    'hypotheses': ['Guard the matvec dispatch with a default-off switch.'],
                }},
            }})
            return [inspected['outputs']['evidence']['observation_id'], published['obs_id']]

        refs = asyncio.run(inspect_calls())
        signoffs, _ = judge_candidate(checks, task_id, 'inspect_engine', {
            'engine_map': {'refs': {'evidence_ids': refs}},
        })
        assert len(signoffs) == 3
        close('inspect_engine', signoffs)
        for key in ('FACTORY_AGENT_ROLE', 'FACTORY_NODE_ID', 'FACTORY_ACTOR_DISPATCH_DIGEST'):
            env.delenv(key)
        finalize(cut)
        manager = LabManager(store, route='mailbox')
        stock = manager.source_bundle(task_id, checkout, base, 'hello', include_base=True)
        (checkout / source_path).write_text(
            '#include <cstdio>\n#include <cstdlib>\n#include <cstring>\n'
            '#define LLAMA_LOG_INFO(...) std::fprintf(stderr, __VA_ARGS__)\n'
            'int main() {\n'
            '    const char * flag = std::getenv("LLAMA_BLUEZONE_CUDA_DECODE");\n'
            '    if (flag && std::strcmp(flag, "1") == 0) {\n'
            '        LLAMA_LOG_INFO("bluezone_cuda_decode: active\\n");\n'
            '    }\n    return 0;\n}\n'
        )
        close(cut, judge_candidate(checks, task_id, cut, {'change': {'checkout': str(checkout)}})[0])

        shipped = manager.source_bundle(task_id, checkout, base, 'hello', include_base=True)
        subjects = {'stock': stock['subject'], 'cache': shipped['subject']}
        def build_receipt(bundle):
            record = lab_build.assemble(bundle, root / 'build-cache', image=False)
            binary = Path(record['app']) / 'hello'
            assert lab_build.sha256_file(binary) == record['executable_sha256']
            return build_summary({'build': record})

        # The real source-only handoff closes on Lab custody. Build both fixture
        # binaries first and return their Native Lab receipts with the replay.
        trajectory.append(('build', 'lab_build.assemble'))
        bundles = {key: store.home / store.read_artifact(task_id, item['identity']['artifact_id'])['location']
                   for key, item in subjects.items()}
        with ThreadPoolExecutor(max_workers=2) as pool:
            # SQLite lookups above are scoped to the owner thread.
            builds = dict(zip(bundles, pool.map(build_receipt, bundles.values()), strict=True))

        finalize('deliver')
        with pytest.MonkeyPatch.context() as delivery_scope:
            delivery_scope.setenv('FACTORY_NODE_ID', 'deliver')
            delivery = dispatch(store, task_id, 'lab_manager.compose', {
                'inputs': {'lab_task': lab_task(subjects), 'node_id': 'deliver'},
            })
            trajectory.append(('deliver', 'lab_manager.send'))
            request = dispatch(store, task_id, 'lab_manager.send', {
                'inputs': dict(package_id=delivery['package_id'], idem_key='offline-replay'),
            })['request_id']
        close('deliver', [request + ':request'])
        samples = root / 'samples'
        samples.write_text('[]')
        agent = LabAgent(manager.mailbox, 'offline-replay', 'command')
        agent.accept(request)
        report = good_report()
        report['builds'] = builds
        trajectory.append(('deliver', 'lab_report'))
        agent.report(request, report, {'samples': samples})
        recorded = manager.report(task_id, request)
        assert recorded['valid'], recorded
        assert scheduler.next_work(store, task_id)['delivered']
        report = root / 'lab-report.json'
        write_json(report, {
            'schema': 'factory.replay-lab-report/1', 'campaign_id': task_id, 'wave_id': wave,
            'report': manager.mailbox.latest(request, 'report')['body'],
        })
        write_json(root / 'replay-trajectory.json', trajectory)

    _publish_replay_wave(root, spec, sha256(report.read_bytes()).hexdigest())


def _publish_replay_wave(root, spec, report_digest):
    from jiuwenswarm.factory.gui_wave_executor import write_json

    wave, task_id = spec['wave_id'], spec['campaign_id']
    candidate = wave + '-1'
    paired = [dict(gpu=card, parity=True, decode_tok_s=120.0) for card in ('replay-a', 'replay-b')]
    write_json(root / f'{wave}-leaderboard.json', {'campaign_id': wave, 'results': [
        dict(id=candidate, quant='Q4_K_M', parity=True, stage1_ok=True, decode_tok_s=120.0,
             gpu_results={'tier1': paired, 'tier2': paired}),
    ]})
    write_json(root / 'wave-handoff.json', {
        'schema': 'factory.wave-handoff/1', 'campaign_id': wave, 'continuous_campaign_id': task_id,
        'target_profile': 'bluezone-sm89', 'model': 'Granite-4.0-H-Tiny', 'deliveries': [{'combo_id': candidate}],
    })
    outcome = dict(status='completed', wave_id=wave, winner={'id': candidate, 'decode_tok_s': 120.0},
                   report_sha256=report_digest)
    write_json(root / 'wave-result.json', outcome)


@pytest.fixture
def replay_cockpit(tmp_path, monkeypatch, wave_java):
    from pathlib import Path
    import sys
    from threading import Thread
    from time import monotonic, sleep

    import httpx
    import uvicorn

    from deploy.factory.cockpit_tailnet_server import default_dist_dir
    from jiuwenswarm.factory.gui_wave_executor import WaveExecutor

    root = tmp_path / 'runs'
    dist = default_dist_dir()
    assert (dist / 'index.html').is_file(), 'Build the Cockpit SPA before running replay'
    monkeypatch.setenv('FACTORY_CONTINUOUS_RUN_ROOT', str(root))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', str(root))
    monkeypatch.setenv('FACTORY_INTENT_ROOT', str(tmp_path / 'intents'))
    monkeypatch.setenv('FACTORY_PLANNER_ROOT', str(tmp_path / 'plans'))
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.setenv('PYTHONPATH', str(Path(__file__).resolve().parents[2]))
    monkeypatch.setenv('FACTORY_CONTINUOUS_WAVE_TIMEOUT_S', '75')
    monkeypatch.setenv('TMPDIR', str(tmp_path))
    command_for = WaveExecutor.command_for

    def replay_command(executor, target):
        assert command_for(executor, target)
        return [sys.executable, str(Path(__file__).resolve())]

    monkeypatch.setattr(WaveExecutor, 'command_for', replay_command)
    app = create_cockpit_app(dist_dir=dist, read_only=False, lab_url='', rsi_url='', rsi_ops_dir=tmp_path)
    # Unix socket keeps the ephemeral API off the shared 5175 listener.
    socket = tmp_path / 'sock'
    server = uvicorn.Server(uvicorn.Config(app, uds=str(socket), log_level='warning', ws='none'))
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    try:
        deadline = monotonic() + 4
        while not server.started and thread.is_alive() and monotonic() < deadline:
            sleep(0.01)
        assert server.started
        with httpx.Client(transport=httpx.HTTPTransport(uds=str(socket)), base_url='http://cockpit.test',
                          timeout=4) as client:
            yield client, root
    finally:
        server.should_exit = True
        thread.join(timeout=4)
        assert not thread.is_alive()


def _open_intake(page, origin):
    page.goto(origin + '/?view=cockpit')
    page.get_by_test_id('unified-cockpit-shell').wait_for()
    if page.get_by_test_id('factory-runs-open-run-launcher').is_visible():
        page.get_by_test_id('factory-runs-open-run-launcher').click()
    else:
        page.get_by_test_id('cockpit-nav-factory').click()
        page.get_by_role('button', name='1. Intent (Contract)', exact=True).click()
    page.get_by_test_id('factory-runs-wave-intake-prompt').wait_for()


def _submit_replay(client, prompt):
    response = client.post(RUNS, json=dict(prompt=prompt, dimension_shape='2x1x1',
                                          iterations_k=1, deliveries_per_run=2, carry_over_best=False))
    assert response.is_success, response.text
    return response.json()['campaign_id']


def _campaign(client, campaign_id, *, timeout=80):
    from time import monotonic, sleep

    deadline = monotonic() + timeout
    row = None
    while monotonic() < deadline:
        response = client.get(RUNS)
        response.raise_for_status()
        row = next((value for value in response.json()['campaigns'] if value['campaign_id'] == campaign_id), None)
        if row and row['status'] in {'completed', 'failed', 'stopped_gracefully'}:
            return row
        sleep(0.08)
    pytest.fail(f'No terminal Cockpit status for {campaign_id}: {row}')


def _assert_report(client, row, root):
    from hashlib import sha256
    import json

    assert row['status'] == 'completed', (row['error'], (root / row['wave_id'] / 'worker.log').read_text())
    wave = row['wave_id']
    path = f'/api/factory/cockpit/waves/{wave}/artifact/lab-report.json'
    response = client.get(path)
    assert response.is_success, response.text
    assert response.content == (root / wave / 'lab-report.json').read_bytes()
    assert sha256(response.content).hexdigest() == row['report_sha256']
    report = json.loads(response.content)
    assert report['campaign_id'] == row['campaign_id'] and report['wave_id'] == wave
    return row['report_sha256']


def test_replays_agent_tool_calls_through_cockpit(replay_cockpit):
    import json
    from pathlib import Path

    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.taskgraph import plan_get

    client, root = replay_cockpit
    assert 'tailnet-cockpit' in client.get('/').text
    try:
        from playwright.sync_api import expect, sync_playwright
    except ImportError:
        sync_playwright = None

    def browser_run(runtime):
        with runtime.chromium.launch() as browser:
            page = browser.new_page()
            page.set_default_timeout(4000)

            def forward(route):
                request = route.request
                response = client.request(request.method, request.url, headers=request.headers,
                                          content=request.post_data_buffer)
                route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

            origin = str(client.base_url).rstrip('/')
            page.route(origin + '/**', forward)
            _open_intake(page, origin)
            page.get_by_test_id('wave-intake-profile').select_option('bluezone-sm89')
            page.get_by_test_id('factory-runs-wave-intake-prompt').fill(PROMPT)
            page.get_by_test_id('cdr-advanced-overrides-toggle').click()
            # Preview the managed 8-delivery recipe without launching it.
            page.get_by_test_id('intake-mode-continuous').click()
            page.get_by_role('button', name='N=8', exact=True).click()
            page.get_by_test_id('wave-shape-4x1x2').click()
            page.get_by_test_id('bluezone-resident').check()
            preview = page.get_by_test_id('factory-runs-wave-request-preview')
            preview.click()
            request = json.loads(preview.locator('..').locator('pre').inner_text())
            assert request['dimension_shape'] == dict(C=4, D=1, R=2)
            assert request['continuous_run']['deliveries_per_run'] == 8
            assert request['continuous_run']['bluezone_resident'] is True
            page.get_by_test_id('cdr-kv-cache-select').select_option('f16')
            expect(page.get_by_test_id('bluezone-resident')).not_to_be_visible()
            assert 'bluezone_resident' not in json.loads(preview.locator('..').locator('pre').inner_text())['continuous_run']
            page.get_by_test_id('cdr-kv-cache-select').select_option('auto')
            page.get_by_test_id('bluezone-resident').uncheck()
            preview.click()
            page.get_by_test_id('wave-shape-input').fill('2x1x1')
            page.get_by_test_id('intake-mode-single').click()
            with page.expect_response(lambda result: result.request.method == 'POST' and result.url.endswith(RUNS)) as post:
                page.get_by_test_id('factory-runs-wave-intake-submit').click()
            response = post.value
            assert response.ok, response.text()
            assert response.request.post_data_json['prompt'] == PROMPT
            campaign_id = response.json()['campaign_id']
            row = _campaign(client, campaign_id)
            digest = _assert_report(client, row, root)
            # After the terminal snapshot arrives, the start acknowledgement must not contradict it.
            expect(page.get_by_test_id('factory-runs-wave-intake-feedback')).not_to_contain_text(
                '(running)', timeout=15_000,
            )
            _open_intake(page, origin)
            expect(page.get_by_test_id('factory-runs-campaign-id')).to_have_attribute('data-raw-id', campaign_id)
            # Cockpit abbreviates long IDs on screen and copies the full value from the badge.
            badge = page.get_by_test_id('factory-runs-lab-report-sha256')
            expect(badge).to_be_visible()
            expect(badge).to_have_attribute('data-raw-id', digest)
            expect(badge).to_contain_text(f'{digest[:8]}…{digest[-7:]}')
            page.goto(f'{origin}/software-factory/cockpit?loop=factory&sub=intent')
            page.get_by_test_id('factory-runs-wave-history-toggle').click()
            history = page.locator(f'[data-testid="factory-runs-wave-history-campaign"][data-variant="{campaign_id}"]')
            attempt_id = row['wave_attempts'][0]['attempt_id']
            attempt = history.locator(f'[data-testid="factory-runs-wave-attempt"][data-variant="{attempt_id}"]')
            expect(attempt).to_be_visible()
            expect(attempt.locator(f'[data-raw-id="{attempt_id}"]')).to_be_visible()
            expect(history).to_contain_text('Completed')
            return row

    row = None
    if sync_playwright is not None:
        with sync_playwright() as runtime:
            if Path(runtime.chromium.executable_path).is_file():
                row = browser_run(runtime)
    if row is None:
        row = _campaign(client, _submit_replay(client, PROMPT))
        _assert_report(client, row, root)

    wave = root / row['wave_id']
    attempt, = row['wave_attempts']
    request = json.loads((wave / 'wave-request.json').read_text())
    assert attempt['status'] == 'completed' and attempt['terminal']
    assert attempt['attempt_id'] == request['attempt_id']
    trace = json.loads((wave / 'replay-trajectory.json').read_text())
    assert [tool for node, tool in trace if node == 'integrate_matvec'] == ['scheduler.brief', 'scheduler.propose']
    with Store.open_readonly(wave / 'factory-1') as store:
        nodes = plan_get(store, row['campaign_id'])['nodes']
        assert [node['node_id'] for node in nodes] == ['inspect_engine', 'integrate_matvec', 'deliver']
        assert all(node['state'] == 'done' for node in nodes)
        assert len(nodes[0]['evidence_ids']) == 3


def test_exhaustion_surfaces_native_terminal_error(replay_cockpit):
    from jiuwenswarm.factory import scheduler
    from jiuwenswarm.factory.store import Store

    client, root = replay_cockpit
    campaign_id = _submit_replay(client, PROMPT + ' [replay exhaustion]')
    row = _campaign(client, campaign_id)
    assert row['status'] == 'failed' and 'iteration_exhausted' in row['error'], (
        row, (root / row['wave_id'] / 'worker.log').read_text(),
    )
    attempt, = row['wave_attempts']
    assert attempt['status'] == 'failed' and attempt['terminal']
    assert attempt['stage'] == 'factory' and attempt['error_id'] == 'iteration_exhausted'
    with Store.open_readonly(root / row['wave_id'] / 'factory-1') as store:
        ended, = scheduler.turn_outcomes(store, campaign_id, 'integrate_matvec')
        assert ended['outcome'] == 'iteration_exhausted'
    assert not row['report_sha256']


def test_historical_waves_cannot_satisfy_a_new_campaign(replay_cockpit):
    from jiuwenswarm.factory.gui_wave_executor import write_json

    client, root = replay_cockpit
    for label in ('5.45', '5.48'):
        wave = root / ('run' + label)
        wave.mkdir(parents=True)
        write_json(wave / 'wave-handoff.json', {
            'campaign_id': wave.name, 'target_profile': 'bluezone-sm89', 'model': 'Granite-4.0-H-Tiny',
            'deliveries': [{'combo_id': 'historical'}],
        })
        write_json(wave / 'historical-leaderboard.json', {'results': [
            dict(id='historical', quant='Q4_K_M', fresh_decode_mean=999, stage1_ok=True, parity_vs_quant_stock=True),
        ]})
        write_json(wave / 'lab-report.json', {'campaign_id': wave.name, 'report_sha256': 'a' * 64})
    snapshots = client.get('/api/factory/cockpit/snapshot').json()['cdr_waves']['waves']
    assert {'run5.45', 'run5.48'} <= {row['wave_id'] for row in snapshots}

    campaign_id = _submit_replay(client, PROMPT + ' [replay stale metrics]')
    row = _campaign(client, campaign_id)
    assert row['status'] == 'failed'
    assert row['best_tok_s'] is None and row['report_sha256'] is None
    assert row['error'] == 'Lab report does not match the submitted campaign'
    attempt, = row['wave_attempts']
    assert attempt['status'] == 'incomplete' and not attempt['terminal']
    assert attempt['error_id'] == 'report_mismatch'
    assert client.get(f"/api/factory/cockpit/waves/{row['wave_id']}/artifact/lab-report.json").status_code == 404

if __name__ == '__main__':
    from pathlib import Path
    import sys

    _fixture_worker(*(Path(item) for item in sys.argv[1:]))
