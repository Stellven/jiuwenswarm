"""Offline Chromium fixture for the Cockpit launcher. Requests stay in Playwright."""
import pytest

from jiuwenswarm.factory.gui_wave_executor import BLUEZONE, WaveExecutor
from jiuwenswarm.gateway.channel_manager.web.factory_cockpit_http import FactoryCockpitService
from test_cockpit_starting_point import CANDIDATE, CHOICE, WAVE, write_historical_waves
from test_cockpit_ux_e2e import DIST, OFFLINE_ORIGIN, OfflineCockpit, browser, cockpit_client


def test_starting_point_offline_browser(browser, cockpit_client, tmp_path):
    from playwright.sync_api import expect

    if not (DIST / 'index.html').is_file():
        pytest.skip('Build the Cockpit SPA first')

    write_historical_waves(tmp_path)
    service = FactoryCockpitService(wave_executor=WaveExecutor(tmp_path))
    fixture = service.factory_adapter._scan_cdr_waves()
    points = fixture['starting_points'] + [
        dict(kind='historical_carryover', wave_id='unpaired-fixture', label='Unpaired fixture',
             target_profile=BLUEZONE, paired_decode_tok_s=None),
        dict(kind='verified_parent', wave_id=WAVE, label=WAVE, candidate_id=CANDIDATE,
             target_profile=BLUEZONE, parent_ref=CHOICE, paired_decode_tok_s=465.55),
    ]
    backend = OfflineCockpit(cockpit_client)

    def route_request(route):
        if route.request.url == f'{OFFLINE_ORIGIN}/api/factory/cockpit/snapshot' and route.request.method == 'GET':
            payload = cockpit_client.get('/api/factory/cockpit/snapshot').json()
            payload['cdr_waves'].update(fixture, starting_points=points)
            route.fulfill(json=payload)
        else:
            backend.route(route)

    with browser.new_context(service_workers='block') as context:
        context.route('**/*', route_request)
        context.route_web_socket('**/*', lambda socket: socket.close())
        page = context.new_page()
        page.set_default_timeout(3500)
        page.goto(OFFLINE_ORIGIN, wait_until='domcontentloaded', timeout=4500)
        page.get_by_role('button', name='Start a run', exact=True).click()
        selector = page.get_by_test_id('factory-runs-wave-intake-starting-point')
        for number, rate in [(20, '471.08'), (39, '471.24')]:
            row = selector.locator(f'[data-variant="run5-{number}-weekend"]')
            expect(row).to_be_disabled()
            expect(row).to_contain_text(f'Historical carryover (no arm selected) · {rate} tok/s paired')
        expect(selector.locator('[data-variant="unpaired-fixture"]')).not_to_contain_text('tok/s')
        assert all(peak not in selector.text_content() for peak in ('484.12', '481.92', '484.1', '481.9'))
        verified = selector.get_by_test_id('factory-runs-wave-intake-parent-option')
        expect(verified).to_be_enabled()
        expect(verified).to_contain_text('Verified source · 465.55 tok/s paired')
        selector.select_option(CHOICE)

        target = page.get_by_test_id('wave-intake-profile')
        target.select_option('spark-gb10')
        expect(verified).to_have_count(0)
        launch = page.get_by_test_id('factory-runs-continuous-run-submit')
        launch.click()
        expect(page.get_by_role('status').filter(has_text='Choose an available starting point')).to_be_visible()
        assert not backend.submissions

        target.select_option(BLUEZONE)
        expect(selector).to_have_value(CHOICE)
        launch.click()
        expect(page.get_by_role('status').filter(has_text='Submitting')).to_be_visible()
        assert backend.submissions[-1]['initial_parent_winner'] == CHOICE
        backend.accept_run()
