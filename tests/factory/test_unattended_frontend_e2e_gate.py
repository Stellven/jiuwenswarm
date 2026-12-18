"""Paid Bluezone gate. The only campaign creation is a click in the real Cockpit."""

from hashlib import sha256
import json
import os
from pathlib import Path
from time import monotonic, sleep

import pytest

from test_deterministic_agent_replay_e2e import RUNS, _open_intake

ORIGIN = 'http://100.95.174.50:19210'
BUILDER = 'backend.build_cuda_decode_optimizer'
INSPECTORS = {'factory.engine_inspector', 'factory.source_workbench'}
SMOKE_PROMPT = (
    'Optimize steady-state greedy decode throughput for Granite-4.0-H-Tiny on Bluezone SM89. '
    'Keep Q4_K_M weights and F16 KV caches unchanged and preserve exact greedy parity.'
)

pytestmark = pytest.mark.skipif(os.getenv('BLUEZONE_LIVE_E2E') != '1', reason='Paid Bluezone gate is opt-in')


def _read(path):
    return json.loads(path.read_bytes())


def _terminal(context, campaign_id, timeout):
    deadline = monotonic() + timeout
    transient_errors = 0
    while monotonic() < deadline:
        try:
            response = context.request.get(ORIGIN + RUNS, timeout=30_000)
            transient_errors = 0
        except Exception as exc:
            transient_errors += 1
            if transient_errors >= 5:
                raise
            sleep(5)
            continue
        assert response.ok, f'Cockpit campaign readback returned HTTP {response.status}'
        row = next((c for c in response.json()['campaigns'] if c['campaign_id'] == campaign_id), None)
        if row and row['status'] not in {'running', 'stopping_after_current'}:
            return row
        sleep(5)
    pytest.fail(f'{campaign_id} did not settle in {timeout}s')


def _native_receipts(directory, campaign, shape):
    from jiuwenswarm.factory import fresh_bluezone, fresh_bluezone_evidence, lab_build, node_check, requirements
    from jiuwenswarm.factory.release_gate.ontology import verify_contract
    from jiuwenswarm.factory.store import Store
    from jiuwenswarm.factory.taskgraph import plan_get

    request = _read(directory / 'wave-request.json')
    handoff = _read(directory / 'wave-handoff.json')
    board_path = directory / f'{directory.name}-leaderboard.json'
    board = _read(board_path)
    report_path = directory / 'lab-report.json'
    report = _read(report_path)
    result = _read(directory / 'wave-result.json')
    assert request['campaign_id'] == report['campaign_id'] == handoff['continuous_campaign_id'] == campaign
    assert request['wave_id'] == report['wave_id'] == handoff['campaign_id'] == directory.name
    assert request['dimension_shape'] == handoff['dimension_shape'] == shape
    assert request['weight_quant'] == report['model']['quant'] == 'Q4_K_M'
    assert request['kv_cache'] == report['model']['kv']['k'] == report['model']['kv']['v'] == 'f16'
    assert sha256(board_path.read_bytes()).hexdigest() == report['leaderboard_sha256']
    assert report['results'] == board['results']
    measured_candidates = [row for row in report['results'] if row.get('role') != 'baseline' and row.get('status') != 'build_failed']
    assert measured_candidates, 'At least one candidate must compile and be measured in Lab'
    assert all(row['stage1_ok'] is True and row['parity'] is True
               for row in report['results'] if row.get('status') != 'build_failed')
    fresh_bluezone_evidence.certify(directory, handoff, board, request[fresh_bluezone.MODE], result)

    for batch in handoff['pipeline']:
        contract = directory / batch['intent_id'] / 'contract.yaml'
        plan = directory / batch['plan_id']
        selection = _read(plan / 'selection.json')
        assert selection['intent_run_id'] == batch['intent_id']
        assert selection['plan_id'] == batch['plan_id']
        assert selection['contract_sha256'] == sha256(contract.read_bytes()).hexdigest() == batch['contract_sha256']
        assert selection['graph_sha256'] == sha256((plan / 'graph.json').read_bytes()).hexdigest() == batch['graph_sha256']
        verify_contract(requirements.load(contract), batch['requested_size'])

        index = int(batch['batch_id'].rsplit('batch', 1)[1])
        with Store.open_readonly(directory / f'factory-{index}') as store:
            task = batch['task_id']
            nodes = plan_get(store, task)['nodes']
            inspector, = [node for node in nodes if node['node_id'] == 'inspect_engine']
            check, = node_check.accepted_entries(store, task, inspector, 'engine_map')
            assert INSPECTORS <= check['cc_signoffs'].keys() and check['node_verdict']
            integrations = [node for node in nodes if node['node_id'].startswith('integrate_')]
            assert integrations
            for integrate in integrations:
                diffs = [output['name'] for output in integrate['check']['outputs'] if output['kind'] == 'diff']
                assert diffs, integrate['node_id']
                for output in diffs:
                    evidence, = node_check.accepted_entries(store, task, integrate, output)
                    assert BUILDER in evidence['cc_signoffs'], integrate['node_id']
                    assert evidence['diff_sha256'] and evidence['diff_bytes'] > 0
                    patch, = [store.read_artifact(task, ref) for ref in evidence['source_artifacts']
                              if store.read_artifact(task, ref)['sha256'] == evidence['diff_sha256']]
                    data = store.artifact_bytes(task, patch['artifact_id'])
                    assert data.startswith(b'diff --git ')
                    assert sha256(data).hexdigest() == evidence['diff_sha256']

    for delivery in handoff['deliveries']:
        build = _read(directory / 'builds' / f"{delivery['combo_id']}.json")
        if build.get('status') == 'build_failed':
            assert delivery.get('executable_sha256') is None
            continue
        executable = Path(build['app']) / 'llama-server'
        assert executable.resolve().is_relative_to(directory / 'builds')
        assert lab_build.sha256_file(executable) == build['executable_sha256'] == delivery['executable_sha256']
    return report_path


def test_unattended_frontend_bluezone_gate():
    from playwright.sync_api import expect, sync_playwright

    from deploy.lab_agent.verify_bluezone_wave import check_dispatcher, check_wave
    from jiuwenswarm.factory.gui_wave_executor import DEFAULT_ROOT
    from jiuwenswarm.factory.release_gate.contract import SHAPE, SMOKE_SHAPE, cells_for, prompt
    from jiuwenswarm.factory.variant_matrix import parse_dimension_shape

    shape_text = os.getenv('E2E_SHAPE', '2x1x1')
    shape = parse_dimension_shape(shape_text)
    assert shape in (SMOKE_SHAPE, SHAPE), 'E2E_SHAPE must be 2x1x1 or 4x1x4'
    choice = 'x'.join(str(shape[axis]) for axis in 'CDR')
    root = Path(os.getenv('BLUEZONE_E2E_RUN_ROOT', str(DEFAULT_ROOT))).expanduser().resolve(strict=True)
    assert root.is_dir() and os.access(root, os.R_OK | os.X_OK), 'The live wave directory must be mounted here'
    check_dispatcher()  # Check queue access before starting a paid campaign.
    token = os.getenv('COCKPIT_OPERATOR_TOKEN')
    if not token and (token_file := os.getenv('COCKPIT_OPERATOR_TOKEN_FILE')):
        token = Path(token_file).read_text().strip()
    assert token, 'Set the live Cockpit operator token'
    timeout = int(os.getenv('BLUEZONE_E2E_TIMEOUT_S', '28800'))
    assert timeout > 0
    prior_dirs = {path.name for path in root.glob('gui-wave-*')}

    with sync_playwright() as runtime, runtime.chromium.launch() as browser:
        context = browser.new_context(http_credentials={'username': 'operator', 'password': token, 'origin': ORIGIN})
        page = context.new_page()
        _open_intake(page, ORIGIN)
        intent_text = os.getenv('E2E_PROMPT') or (SMOKE_PROMPT if shape == SMOKE_SHAPE else prompt())
        page.get_by_test_id('wave-intake-profile').select_option('bluezone-sm89')
        page.get_by_test_id('factory-runs-wave-intake-prompt').fill(intent_text)
        page.get_by_test_id('factory-runs-fresh-bluezone-shape').select_option(choice)
        with page.expect_response(lambda res: res.request.method == 'POST'
                                  and res.url == ORIGIN + RUNS + '/fresh-bluezone', timeout=120_000) as submitted:
            page.get_by_test_id('factory-runs-fresh-bluezone-submit').click()
        response = submitted.value
        assert response.ok, response.text()
        payload = response.request.post_data_json
        assert payload['dimension_shape'] == shape and payload['deliveries_per_run'] == len(cells_for(shape))
        assert payload['iterations_k'] == 1 and payload['carry_over_best'] is False
        assert payload['weight_quant'] == 'Q4_K_M' and payload['kv_cache'] == 'f16'
        campaign_id = response.json()['campaign_id']
        row = _terminal(context, campaign_id, timeout)
        assert row['status'] == 'completed', row.get('error')
        wave = f'gui-wave-{campaign_id}-iter1'
        assert row['wave_id'] == wave and wave not in prior_dirs
        directory = root / wave
        report_path = _native_receipts(directory, campaign_id, shape)
        verified = check_wave(directory)
        assert verified['campaign_id'] == campaign_id
        print('Verified Bluezone dispatch', json.dumps(verified, sort_keys=True))
        report = context.request.get(f'{ORIGIN}/api/factory/cockpit/waves/{wave}/artifact/lab-report.json')
        assert report.ok and report.body() == report_path.read_bytes()
        digest = sha256(report.body()).hexdigest()
        assert row['report_sha256'] == _read(directory / 'wave-result.json')['report_sha256'] == digest
        _open_intake(page, ORIGIN)
        expect(page.get_by_test_id('factory-runs-campaign-id')).to_have_attribute('data-raw-id', campaign_id)
        expect(page.get_by_test_id('factory-runs-lab-report-sha256')).to_have_attribute('data-raw-id', digest)
