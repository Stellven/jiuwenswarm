"""Exercise the optional Lab Manager device queue through the offline Cockpit."""
import os
from socket import socket

from fastapi.testclient import TestClient
import pytest

import test_cockpit_ux_e2e as ux
from deploy.factory.cockpit_tailnet_server import create_cockpit_app
from jiuwenswarm.factory import cockpit_adapters
from jiuwenswarm.factory.lab_mailbox import now
from test_cockpit_ux_e2e import browser  # noqa: F401
from test_lab_device_dispatch import cluster, heart, rid, send  # noqa: F401

ACTIVE = 'labreq-0123456789abcdef01234567'
RETAINED = 'labreq-0123456789abcdef89abcdef'


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    for name in tuple(os.environ):
        if name.startswith(('FACTORY_', 'RSI_')):
            monkeypatch.delenv(name)
    monkeypatch.setenv('HOME', str(tmp_path))


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    device = dict(profile='bluezone-sm89', lease_owner=None, gpu_uuid=None, free_vram_bytes=None,
                  observed_at='2026-12-15T14:01:21Z', queue_depth=0)
    queue = dict(
        devices=[
            dict(device, target_id='bluezone-0', state='busy', lease_owner=ACTIVE, queue_depth=2,
                 gpu_uuid='GPU-00000000-1111-2222-3333-444444444444', free_vram_bytes=7 << 30, internal='private'),
            dict(device, target_id='bluezone-1', state='idle', gpu_uuid='GPU-00000000-1111-2222-3333-555555555555',
                 free_vram_bytes=0),
            dict(device, target_id='spark-a', profile='spark-gb10', state='stale', available_unified_bytes=83 << 30),
            dict(device, target_id='spark-b', profile='spark-gb10', state='offline', lease_owner=RETAINED,
                 observed_at=None),
        ],
        pending=[
            dict(request_id='req-wait', target_id=None, state='queued'),
            dict(request_id='req-pinned', target_id=None, target_affinity='bluezone-0', state='queued'),
            dict(request_id=ACTIVE, target_id='bluezone-0', state='active'),
            dict(request_id=RETAINED, target_id='spark-b', state='active'),
        ],
        deliveries=[dict(request_id='req-assigned', target_id='bluezone-0', state='requested')],
        unavailable_targets=['spark-b'],
    )

    def remote(url, method, path, **kwargs):
        data = {'/v1/health': {}, '/v1/requests': {'requests': []}, '/v1/queue': queue}
        return (200, data[path]) if path in data else (404, {})

    monkeypatch.setattr(cockpit_adapters, '_http_json', remote)
    app = create_cockpit_app(dist_dir=ux.DIST, lab_url='http://lab.test', rsi_url='', rsi_ops_dir=tmp_path / 'rsi')
    with TestClient(app, base_url=ux.OFFLINE_ORIGIN) as client:
        yield client, queue


def test_cockpit_tracks_real_manager_assignments_and_offline_leases(cluster, tmp_path, monkeypatch):
    manager, api, workers = cluster
    heart(workers['pc-a'], 1)  # Two mailbox names share one GPU. Only pc-b owns the request.
    spark = workers['spark-a']
    spark.publish_device(dict(spark.device(), observed_at=now(), profile='spark-gb10',
                              free_vram_bytes=None, available_unified_bytes=81 << 30))
    send(api, 1, target_affinity='pc-b')
    send(api, 2)
    send(api, 3, target_affinity='pc-b')
    monkeypatch.setenv('FACTORY_LAB_TOKEN_FILE', str(manager.factory_token_file))
    app = create_cockpit_app(dist_dir=ux.DIST, lab_url=api.url, rsi_url='', rsi_ops_dir=tmp_path / 'rsi',
                             read_only=False)
    with TestClient(app, base_url=ux.OFFLINE_ORIGIN) as client, socket() as offline:
        queued = client.get('/api/factory/cockpit/lab/requests').json()
        assert queued['summary']['queue_depth'] == 3 and queued['queue']['shared_pending'] == 1
        manager.dispatcher.tick()
        offline.bind(('127.0.0.1', 0))  # Owned but never listening.
        manager.targets_cfg['pc-b']['mailbox_url'] = f'http://127.0.0.1:{offline.getsockname()[1]}'
        reads = []
        http = cockpit_adapters._http_json

        def trace(url, method, path, **kwargs):
            if path.startswith(f'/v1/requests/{rid(1)}/'):
                reads.append(path.rsplit('/', 1)[1])
            return http(url, method, path, **kwargs)

        monkeypatch.setattr(cockpit_adapters, '_http_json', trace)
        snapshot = client.get('/api/factory/cockpit/snapshot').json()
        lab = snapshot['loops']['lab']
        assert reads == ['package']  # The Manager still has it. Worker-only reads would time out.
        devices = {d['target_id']: d for d in lab['queue']['devices']}
        assert len(devices) == 4 and snapshot['kpi']['lab']['online_devices'] == 3
        assert devices['spark-a']['available_unified_bytes'] == 81 << 30
        assert devices['spark-a']['free_vram_bytes'] is None
        assert devices['pc-b']['state'] == 'offline' and devices['pc-b']['queue_depth'] == 1
        assert devices['pc-b']['lease_owner'] == devices['pc-a']['lease_owner'] == rid(1)
        assert lab['summary']['queue_depth'] == 2 and lab['summary']['running_count'] == 1
        assigned = next(item for item in lab['requests'] if item['request_id'] == rid(1))
        assert assigned['target_id'] == 'pc-b' and assigned['accepted_by'] is None


def test_snapshot_separates_shared_work_from_assigned_deliveries(gateway):
    client, source = gateway
    snapshot = client.get('/api/factory/cockpit/snapshot').json()
    lab = snapshot['loops']['lab']
    assert lab['source'] == 'lab_loop_gateway'
    assert lab['queue'] == client.get('/api/factory/cockpit/lab/requests').json()['queue']
    assert lab['queue']['shared_pending'] == 1
    assert lab['queue']['deliveries'] == source['deliveries']
    assert lab['queue']['unavailable_targets'] == ['spark-b']
    assert 'internal' not in lab['queue']['devices'][0]
    assert lab['queue']['devices'][2]['available_unified_bytes'] == 83 << 30
    assert lab['queue']['devices'][2]['free_vram_bytes'] is None
    assert snapshot['kpi']['lab']['queue_depth'] == 3
    assert snapshot['kpi']['lab']['running_count'] == 2
    assert snapshot['kpi']['lab']['online_devices'] == 2


def test_queue_only_gateway_keeps_blocked_and_duplicate_jobs_distinct(gateway, monkeypatch):
    client, source = gateway
    source['pending'].extend([source['pending'][0], dict(request_id='req-blocked', target_id=None, state='blocked')])
    source['devices'].append(dict(source['devices'][1], target_id='same-physical-gpu'))
    remote = cockpit_adapters._http_json

    def without_requests(url, method, path, **kwargs):
        return (503, {}) if path == '/v1/requests' else remote(url, method, path, **kwargs)

    monkeypatch.setattr(cockpit_adapters, '_http_json', without_requests)
    lab = client.get('/api/factory/cockpit/lab/requests').json()
    assert lab['queue']['shared_pending'] == 2
    assert lab['summary']['queue_depth'] == 4
    assert lab['summary']['online_devices'] == 2


@pytest.mark.parametrize('legacy', [True, False])
def test_bad_or_legacy_device_data_preserves_delivery_history(gateway, legacy):
    client, source = gateway
    if legacy:
        del source['devices'], source['pending']
    else:
        source['devices'][0]['queue_depth'] = True
    queue = client.get('/api/factory/cockpit/lab/requests').json()['queue']
    assert queue == dict(deliveries=source['deliveries'], unavailable_targets=['spark-b'])


@pytest.mark.skipif(not (ux.DIST / 'index.html').is_file(), reason='Build the Cockpit SPA first')
def test_overview_distinguishes_device_queue_from_stored_requests(browser, gateway, monkeypatch):
    from playwright.sync_api import expect

    client, queue = gateway
    collect = cockpit_adapters.FactoryLoopAdapter.collect
    remote = cockpit_adapters._http_json
    queue_response = (401, {})

    def with_history(factory):
        data = collect(factory)
        data['stored_lab_requests'] = [
            dict(request_id=rid(i), source='factory_sqlite', state='requested') for i in (1, 2)
        ]
        return data

    def manager(url, method, path, **kwargs):
        if path == '/v1/requests':
            return 401, {}
        if path == '/v1/queue':
            return queue_response
        if path == '/v1/targets':
            return 200, {'targets': []}
        return remote(url, method, path, **kwargs)

    monkeypatch.setattr(cockpit_adapters.FactoryLoopAdapter, 'collect', with_history)
    monkeypatch.setattr(cockpit_adapters, '_http_json', manager)
    snapshot = client.get('/api/factory/cockpit/snapshot').json()
    assert snapshot['loops']['lab']['status'] == 'live'
    assert snapshot['kpi']['lab']['queue_depth'] == 2  # Keep the legacy receipt count for API clients.

    page = browser.new_page(viewport={'width': 1280, 'height': 800}, service_workers='block')
    try:
        page.route('**/*', ux.OfflineCockpit(client).route)
        page.route_web_socket('**/*', lambda socket: socket.close())
        page.goto(ux.OFFLINE_ORIGIN + '/software-factory/cockpit')
        page.get_by_test_id('cockpit-poll-toggle').click()
        card = page.get_by_test_id('factory-runs-lab-kpi-summary')
        diagram = page.get_by_test_id('factory-runs-lab-queue-summary')
        expect(card).to_contain_text('Queue unavailable')
        expect(diagram).to_contain_text('Queue unavailable')
        card.click()
        notice = page.get_by_test_id('factory-runs-lab-queue-unavailable')
        expect(notice).to_contain_text('last recorded status')
        page.get_by_role('button', name='Open records (2)').click()
        expect(page.get_by_test_id('factory-runs-lab-request-queue-scroll')).to_contain_text(rid(1))
        page.get_by_test_id('cockpit-nav-overview').click()

        # A usable device queue is authoritative even when the request index is inaccessible.
        for payload, label in (
            (queue, 'Queue 3'),
            (dict(deliveries=queue['deliveries']), 'Queue unavailable'),
            (dict(devices=[], pending=[queue['pending'][0]]), 'Queue 1'),
            (dict(devices=[], pending=[]), 'Queue 0'),
        ):
            queue_response = (200, payload)
            page.get_by_test_id('cockpit-refresh-btn').click()
            expect(card).to_contain_text(label)
            expect(diagram).to_contain_text(label)
        card.click()
        expect(page.get_by_test_id('factory-runs-lab-shared-pending')).to_contain_text('Shared pending · 0')
        expect(notice).to_have_count(0)
        expect(page.get_by_role('button', name='Open records (2)')).to_be_visible()
    finally:
        page.close()


@pytest.mark.skipif(not (ux.DIST / 'index.html').is_file(), reason='Build the Cockpit SPA first')
def test_lab_panel_shows_device_leases_and_unknowns(browser, gateway):
    from playwright.sync_api import expect

    client, _ = gateway
    page = browser.new_page(viewport={'width': 1280, 'height': 800}, service_workers='block')
    try:
        page.route('**/*', ux.OfflineCockpit(client).route)
        page.route_web_socket('**/*', lambda socket: socket.close())
        page.goto(ux.OFFLINE_ORIGIN + '/software-factory/cockpit?loop=lab')
        expect(page.get_by_test_id('factory-runs-lab-shared-pending')).to_contain_text('Shared pending · 1')
        expect(page.get_by_test_id('factory-runs-lab-queue-unavailable')).to_have_count(0)
        expect(page.get_by_role('columnheader', name='Available memory')).to_be_visible()
        busy = page.get_by_test_id('factory-runs-lab-device-bluezone-0')
        expect(busy.get_by_role('cell')).to_have_text([
            'bluezone-0bluezone-sm89', 'GPU-00000000-1111-2222-3333-444444444444', 'busy', '7.0 GiB VRAM',
            '2', ACTIVE, '2026-12-15 14:01:21',
        ])
        expect(page.get_by_test_id('factory-runs-lab-device-bluezone-1')).to_contain_text('0.0 GiB VRAM')
        spark = page.get_by_test_id('factory-runs-lab-device-spark-a')
        expect(spark).to_contain_text('stale')
        expect(spark.get_by_role('cell').nth(3)).to_have_text('83.0 GiB shared')
        offline = page.get_by_test_id('factory-runs-lab-device-spark-b')
        expect(offline).to_contain_text('offline')
        expect(offline).to_contain_text(RETAINED)
        expect(offline.get_by_role('cell').nth(3)).to_have_text('Unknown')
        expect(page.get_by_test_id('lab-filter-active')).to_have_text('Active (0)')
        assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
    finally:
        page.close()
