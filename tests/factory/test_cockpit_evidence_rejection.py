"""The Scheduler view keeps the latest host rejection as history for its own run."""
import os
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from deploy.factory.cockpit_tailnet_server import create_cockpit_app
from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
from jiuwenswarm.factory.store import Store


def check(store, seq, rejection=None, **fields):
    values = dict(node_id='inspect_engine', output='cc:factory.engine_inspector', state='finished',
                  passed=False, outcome='fail', decided_by='host', reason='private reviewer text')
    if rejection:
        values['evidence_rejection'] = rejection
    values.update(fields)
    obs_id = f'node-check:inspect_engine:cc:factory.engine_inspector:{seq}:deadbeef'
    store.append_observation('inspect', dict(obs_id=obs_id, kind='node_check', values=values))


@pytest.fixture
def cockpit(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('FACTORY_EXTRA_SCHEDULER_HOMES', str(tmp_path))
    root = tmp_path / 'gui-wave-crun-0123456789ab-iter1'
    for batch in ('factory-1', 'factory-2'):
        with Store(root / batch) as store:
            store.create_task(dict(task_id='inspect', objective='Inspect source'))
            if batch == 'factory-2':
                continue

            rejection = dict(output='engine_map', unlinked_ids=['profile-1', '/tmp/private', 'x' * 201],
                             stale_ids=['old-map'], parent_observations={'profile-1': 'map-1', 'foreign': 'secret'})
            check(store, 1, dict(rejection, unlinked_ids=['earlier']))
            check(store, 2, rejection)
            check(store, 3, dict(rejection, unlinked_ids=['forged']), decided_by='reviewer')
            check(store, 4, passed=True, outcome='pass')
    app = create_cockpit_app(lab_url='', rsi_url='', rsi_ops_dir=tmp_path / 'rsi')
    with TestClient(app, base_url='http://cockpit.test') as client:
        yield client


def test_snapshot_reports_only_the_matching_store_and_safe_fields(cockpit):
    response = cockpit.get('/api/factory/cockpit/snapshot')
    assert response.status_code == 200
    runs = {r['store_name']: r for r in response.json()['loops']['factory']['scheduler_runs']}
    assert 'last_evidence_rejection' not in runs['factory-2']
    rejection = runs['factory-1']['last_evidence_rejection']
    assert rejection.pop('observed_at')
    assert rejection == dict(node_id='inspect_engine', output='engine_map', unlinked_ids=['profile-1'],
                             stale_ids=['old-map'], parent_observations={'profile-1': 'map-1'}, omitted_count=2)
    assert 'private reviewer text' not in response.text


def test_managed_scheduler_bounds_history_without_mutating_run_state(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_EXTRA_SCHEDULER_HOMES', raising=False)
    refs = [f'profile-{i}' for i in range(16)]
    with Store(tmp_path) as store:
        store.create_task(dict(task_id='inspect', objective='Inspect source'))
        check(store, 1, dict(output='engine_map', unlinked_ids=refs, stale_ids=[], parent_observations={}))
    run = dict(run_id='run', task_id='inspect', state='completed')
    scheduler = SimpleNamespace(listing=lambda: {'runs': [run]}, _homes=lambda: [('run', tmp_path, 'inspect', {})])
    row, = FactoryLoopAdapter(scheduler_service=scheduler).collect()['scheduler_runs']
    assert row['state'] == 'completed' and 'last_evidence_rejection' not in run
    history = row['last_evidence_rejection']
    assert history['unlinked_ids'] == refs[:12] and history['omitted_count'] == 4


@pytest.mark.skipif(os.getenv('COCKPIT_TEST_BUILT_SPA') != '1', reason='Requires npm build and Chromium')
def test_scheduler_shows_evidence_history_and_parent_in_the_matching_row(cockpit):
    from playwright.sync_api import expect, sync_playwright

    with sync_playwright() as runtime:
        browser = runtime.chromium.launch()
        page = browser.new_page(service_workers='block')

        def forward(route):
            if not route.request.url.startswith('http://cockpit.test/') or route.request.method != 'GET':
                return route.abort()
            response = cockpit.get(route.request.url)
            route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)

        page.route('**/*', forward)
        page.goto('http://cockpit.test/software-factory/cockpit?loop=factory&sub=scheduler')
        history = page.get_by_test_id('factory-runs-evidence-rejection')
        expect(history).to_have_attribute('data-variant', 'factory-1:inspect')
        history.get_by_text('Last evidence rejection · inspect_engine / engine_map').click()
        expect(history.get_by_text('No link to this node or its attempts · profile-1')).to_be_visible()
        expect(history.get_by_text('Stale for that revision · old-map')).to_be_visible()
        expect(history.get_by_text('For profile-1, cite parent observation map-1.')).to_be_visible()
        browser.close()
