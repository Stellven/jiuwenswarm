"""Read a local reconstruction of #329 through the real Cockpit snapshot and built SPA."""
import json
import os

import pytest
from fastapi.testclient import TestClient

from deploy.factory.cockpit_tailnet_server import create_cockpit_app


def write(path, **fields):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(fields), encoding='utf-8')


@pytest.mark.skipif(os.getenv('COCKPIT_TEST_BUILT_SPA') != '1', reason='Requires npm build and Chromium')
def test_attempts_stay_with_the_original_campaign_and_preserve_live_controls(tmp_path, monkeypatch):
    from playwright.sync_api import expect, sync_playwright

    monkeypatch.setenv('HOME', str(tmp_path))
    root = tmp_path / 'climb'
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', str(root))
    active, past = 'crun-d010ed02d399', 'crun-0123456789ab'
    wave = f'gui-wave-{active}-iter1'
    settings = dict(schema='factory.continuous-run/1', target_profile='bluezone-sm89', iterations_k=5,
                    current_iteration=1, deliveries_per_run=128)
    write(root / '.campaigns' / f'{active}.json', **settings, campaign_id=active, wave_id=wave,
          status='running', updated_at=1797340011, iterations=[dict(iteration=1, status='running')])
    # The original running campaign can be older than a full page of failed starts.
    private = "Command ['git', 'clone', '/private/repo'] returned non-zero exit status 128."
    write(root / wave / 'intent-20261214T173900Z-abcdef/status.json', state='running', phase=private)
    for offset in range(16):
        other = f'crun-{offset:012x}'
        write(root / '.campaigns' / f'{other}.json', **settings, campaign_id=other,
              status='failed', updated_at=1797340012 + offset, error=private,
              iterations=[dict(iteration=1, status='failed', note=private)])
    earlier = dict(campaign_id=past, wave_id=f'gui-wave-{past}-iter1', iteration=1,
                   attempt_id='attempt-' + 'a' * 32, stage='planner', status='abandoned', terminal=False,
                   source='recorded', started_at=1797340000, finished_at=1797340010, exit_code=23,
                   error_id='worker_exited')
    write(root / '.campaigns' / f'{past}.json', **settings, campaign_id=past, wave_id=earlier['wave_id'],
          status='failed', updated_at=1797340030, iterations=[], wave_attempts=[earlier])
    parked = 'crun-123456789abc'
    pending = dict(campaign_id=parked, wave_id=f'gui-wave-{parked}-iter1', iteration=1,
                   attempt_id='attempt-' + 'b' * 32, stage='planner', status='awaiting_lifecycle',
                   terminal=False, source='recorded', started_at=1797340031)
    write(root / '.campaigns' / f'{parked}.json', **settings, campaign_id=parked, wave_id=pending['wave_id'],
          status='awaiting_lifecycle', updated_at=1797340032, iterations=[], wave_attempts=[pending])

    def archive(name):
        folder = root / '.archives' / wave / f'attempt-{name}'
        write(folder / 'wave-request.json', campaign_id=active, wave_id=wave, iteration=1)
        return folder

    write(archive('e_pmdchx') / 'wave-result.json', status='failed', error=private)
    write(archive('ov2fn133') / 'wave-result.json', status='failed',
          error='expected str, bytes or os.PathLike object, not list')
    for i, state in enumerate(('rejected', 'failed', 'running')):
        write(archive(f'plan000{i}') / 'plan-20261214T175618Z-888bef/status.json', state=state)
    for i, state in enumerate(('running', 'succeeded')):
        write(archive(f'input00{i}') / 'intent-20261214T173900Z-abcdef/status.json', state=state)

    app = create_cockpit_app(lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'rsi')
    origin = 'http://cockpit.test'
    with TestClient(app, base_url=origin) as client, sync_playwright() as runtime:
        runs = client.get('/api/factory/cockpit/continuous-runs')
        assert '/private/repo' not in runs.text.lower()
        assert runs.json()['active_campaign_id'] == active and len(runs.json()['campaigns']) == 16
        browser = runtime.chromium.launch()
        page = browser.new_page(service_workers='block')
        errors = []
        page.on('pageerror', lambda error: errors.append(str(error)))

        def serve(route):
            request = route.request
            if request.method != 'GET' or not request.url.startswith(origin + '/'):
                return route.abort()
            response = client.get(request.url)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route('**/*', serve)
        with page.expect_response('**/api/factory/cockpit/snapshot') as snapshot:
            page.goto(f'{origin}/software-factory/cockpit?loop=factory&sub=intent')
        assert '/private/repo' not in snapshot.value.text().lower()
        page.get_by_test_id('factory-runs-wave-history-toggle').click()
        groups = page.get_by_test_id('factory-runs-wave-history-campaign')
        expect(groups.first).to_contain_text('Active campaign')
        expect(groups.filter(has_text=parked)).to_contain_text('Waiting for an eligible release')
        rows = groups.filter(has_text=active).get_by_test_id('factory-runs-wave-attempt')
        expect(rows).to_have_count(7)
        clone = rows.filter(has_text='attempt-e_pmdchx')
        for detail in ('Iteration 1', 'Archive', 'Failed', 'Exit code 128', 'Check access'):
            expect(clone).to_contain_text(detail)
        expect(rows.filter(has_text='attempt-ov2fn133')).to_contain_text('single path')
        expect(rows.filter(has_text='Planner rejected')).to_contain_text('No verified wave result')
        expect(rows.filter(has_text='attempt-input001')).to_contain_text('Last state · succeeded')
        expect(rows.get_by_text('No verified wave result', exact=True)).to_have_count(5)
        expect(rows.get_by_text('Failed', exact=True)).to_have_count(2)
        for detail in ('Abandoned', 'No verified wave result', 'Exit code 23', 'Error ID worker_exited'):
            expect(groups.filter(has_text=past)).to_contain_text(detail)
        expect(page.get_by_test_id('continuous-run-progress-banner')).to_contain_text(active)
        expect(page.get_by_test_id('continuous-run-stop-after-current')).to_have_count(0)
        expect(page.get_by_test_id('factory-runs-continuous-run-submit')).to_be_disabled()
        assert not errors
        browser.close()
