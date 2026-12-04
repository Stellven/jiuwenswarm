"""Standalone discovery builds and manufacture against an enrolled scheduler request."""

import hashlib
import json
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.factory import capsule_swarm, cc_factory, cc_selection
from jiuwenswarm.factory.store import Store
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService, attach_factory_routes

from test_cc_factory import CC, create_task, intake, request, role_runner  # noqa: F401


ROUTE = '/api/factory/capsule-swarm/discovery/manufacture'
LANE = 'Cache and memory'
ORIGIN = {'Origin': 'http://testserver'}


@pytest.fixture
def website(tmp_path, monkeypatch, intake):
    repo = 'https://github.com/test/token-accounting'
    intake['source']['locator'] = repo
    intake['source']['excerpt'] = {'first_line': 1, 'last_line': 2}
    intake_path = tmp_path / 'approved-intake.json'
    raw = json.dumps(intake).encode()
    intake_path.write_bytes(raw)
    home = tmp_path / 'factory'
    with Store(home) as store:
        create_task(store, request_intakes={CC: {'path': str(intake_path),
                                                'sha256': hashlib.sha256(raw).hexdigest()}})
        request_id = request(store)
    swarm_root = tmp_path / 'swarm'
    monkeypatch.setenv('FACTORY_CAPSULE_SWARM_ROOT', str(swarm_root))
    revision = intake['source']['revision']
    source_row = dict(id='discovery', repo=repo, revision=revision, status='completed',
                      lanes=[dict(name=LANE, status='completed', result=dict(
                          proposal=dict(source_path='account.py', line=2),
                          review=dict(decision='new')))])
    db = capsule_swarm._db(swarm_root)
    try:
        with db:
            db.execute('INSERT INTO runs VALUES (?,?,?)', ('discovery', 1, json.dumps(source_row)))
    finally:
        db.close()
    native_run = cc_factory.run
    monkeypatch.setattr(cc_factory, 'run', lambda *args: native_run(*args, runner=role_runner()))
    service = FactoryHttpService(roots=[home])
    factory_run_id = service.run_id(home.resolve(), 'task')
    app = FastAPI()
    attach_factory_routes(app, service=service)
    with TestClient(app) as api:
        yield api, home, swarm_root, source_row, {'lane': LANE, 'factory_run_id': factory_run_id,
                                                'request_id': request_id}


def test_build_button_reserves_one_job_without_a_scheduler_request(website, monkeypatch):
    from jiuwenswarm.factory import discovery_build

    api, _, _, _, _ = website
    route = '/api/factory/capsule-swarm/discovery/build'
    params = {'lane': LANE}
    launches = []
    monkeypatch.setattr(discovery_build, '_launch', lambda root, job, finding: launches.append(job['job_id']))
    assert api.get(route, params=params).json() == {'job': None}
    assert api.post(route, json=params, headers={'Origin': 'http://other.invalid'}).status_code == 403
    started = api.post(route, json=params, headers=ORIGIN)
    assert started.status_code == 202
    job = started.json()
    assert job['status'] == 'queued' and job['admitted'] is False
    assert api.post(route, json=params, headers=ORIGIN).json()['job_id'] == job['job_id']
    assert launches == [job['job_id']]
    assert api.get(route, params=params).json()['job']['job_id'] == job['job_id']
    assert api.get(route + '/artifacts/bundle.zip', params=params).status_code == 404


def test_source_discovery_launches_real_qualification_and_surfaces_trace(website):
    api, home, _, _, payload = website
    available = api.get(ROUTE, params={'lane': LANE})
    assert available.status_code == 200, available.text
    assert available.json()['options'] == [dict(
        factory_run_id=payload['factory_run_id'], request_id=payload['request_id'],
        cc=CC, task_id='task', node_id='assembly')]
    assert available.json()['jobs'] == []

    started = api.post(ROUTE, json=payload, headers=ORIGIN)
    assert started.status_code == 202, started.text
    assert started.json()['request_id'] == payload['request_id']
    until = time.monotonic() + 20
    while time.monotonic() < until:
        job, = api.get(ROUTE, params={'lane': LANE}).json()['jobs']
        if job['status'] not in {'queued', 'running'}:
            break
        time.sleep(0.1)
    assert job['status'] == 'experimental_admitted', job
    with Store(home) as store:
        selection = cc_selection.resolve(store, 'task', payload['request_id'])
        terminal = store.read('task', job['record_id'])
        assert terminal['kind'] == cc_factory.RESULT
        assert selection['release'] == job['release']
        assert selection['registration'] == job['registration_id']
        assert selection['qualification']['runtime_qualified'] is False
    detail = api.get('/api/factory/runs/' + payload['factory_run_id'])
    assert detail.status_code == 200, detail.text
    assert {payload['request_id'], job['record_id']} <= {
        observation['obs_id'] for observation in detail.json()['records']['observations']
    }
    assert api.post(ROUTE, json=payload, headers=ORIGIN).json() == job


@pytest.mark.parametrize(('change', 'value'), [('revision', 'a' * 40), ('line', 3)])
def test_discovery_source_outside_the_enrolled_intake_cannot_manufacture(website, change, value):
    api, _, swarm_root, source_row, payload = website
    if change == 'line':
        source_row['lanes'][0]['result']['proposal']['line'] = value
    else:
        source_row[change] = value
    capsule_swarm._save(swarm_root, source_row)
    assert api.get(ROUTE, params={'lane': LANE}).json() == {'options': [], 'jobs': []}
    assert api.post(ROUTE, json=payload, headers=ORIGIN).status_code == 409
    assert api.post(ROUTE, json=dict(payload, local_path='/tmp/forged.json'), headers=ORIGIN).status_code == 400
    assert api.post(ROUTE, json=payload, headers={'Origin': 'https://other.example'}).status_code == 403


def test_unconfirmed_launch_retries_the_same_request_without_duplicate_workers(website, monkeypatch):
    api, home, swarm_root, _, payload = website
    start_worker = cc_factory.launch_request
    launched = []

    def lose_dispatch(_store, _task, request_id, _entry):
        launched.append(request_id)  # The Studio process lost the worker before it recorded a job.

    monkeypatch.setattr(cc_factory, 'launch_request', lose_dispatch)
    assert api.post(ROUTE, json=payload, headers=ORIGIN).json()['status'] == 'queued'
    assert api.post(ROUTE, json=payload, headers=ORIGIN).json()['status'] == 'queued'
    assert launched == [payload['request_id']]
    db = capsule_swarm._db(swarm_root)
    try:
        with db:
            db.execute('UPDATE manufacture_dispatches SET started=?',
                       (time.time() - capsule_swarm.MANUFACTURE_LAUNCH_GRACE - 1,))
    finally:
        db.close()
    records = api.get(ROUTE, params={'lane': LANE}).json()
    assert records['options'] == []
    assert records['jobs'][0]['status'] == 'launch_unconfirmed'
    assert records['jobs'][0]['request_id'] == payload['request_id']

    monkeypatch.setattr(cc_factory, 'launch_request', start_worker)
    retried = api.post(ROUTE, json=payload, headers=ORIGIN)
    assert retried.status_code == 202, retried.text
    until = time.monotonic() + 20
    while time.monotonic() < until:
        job, = api.get(ROUTE, params={'lane': LANE}).json()['jobs']
        if job['status'] == 'experimental_admitted':
            break
        time.sleep(0.1)
    assert job['status'] == 'experimental_admitted', job
    with Store(home) as store:
        assert cc_selection.resolve(store, 'task', payload['request_id'])['release'] == job['release']
        assert len(cc_factory._rows(store, 'task', cc_factory.JOB)) == 1


def test_synchronous_launch_failure_releases_claim(website, monkeypatch):
    api, _, _, _, payload = website

    def fail_before_launch(*args):
        raise OSError('fixture could not start the worker')

    monkeypatch.setattr(cc_factory, 'launch_request', fail_before_launch)
    response = api.post(ROUTE, json=payload, headers=ORIGIN)
    assert response.status_code == 422
    assert api.get(ROUTE, params={'lane': LANE}).json()['jobs'][0]['status'] == 'launch_unconfirmed'
