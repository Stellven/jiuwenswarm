"""Exercise the deployed gateway against the native HTTP mailbox."""
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
from jiuwenswarm.factory.lab_manager import LabManager
from test_lab_delivery_queue import receiver
import test_lab_http
from test_lab_http import FACTORY, LAB, remote
from test_lab_manager import lab_task, v2

server = test_lab_http.server


@contextmanager
def gateway_http(gateway):
    with ThreadingHTTPServer(('127.0.0.1', 0), make_handler(gateway)) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, kwargs=dict(poll_interval=0.02))
        worker.start()
        try:
            yield f'http://127.0.0.1:{httpd.server_port}'
        finally:
            httpd.shutdown()
            worker.join()


def test_experiments_resume_and_queue_while_spark_is_busy(tmp_path, server):
    url, mailbox = server
    factory_token, lab_token = tmp_path / 'factory.token', tmp_path / 'lab.token'
    factory_token.write_text(FACTORY)
    lab_token.write_text(LAB)
    config = tmp_path / 'sparks.json'
    config.write_text(json.dumps(dict(factory_home=str(tmp_path / 'factory'),
        factory_token_file=str(factory_token), rsi_token_file=str(factory_token),
        targets=[dict(target_id='spark', team_id='team-b', profile='spark-gb10', enabled=True,
                      mailbox_url=url, factory_token_file=str(factory_token), lab_token_file=str(lab_token))])))
    gateway = NSparkLabManager(config)
    a1 = dict(wait=False, idem_key='A1')
    first = gateway.submit_experiment(a1)
    assert first['state'] == 'queued' and first['request_id'] is None
    gateway = NSparkLabManager(config)
    gateway._publish_experiment(gateway.runs[first['run_id']])
    first = gateway.run(first['run_id'])
    agent = LabAgent(Mailbox(mailbox), 'spark', 'command')
    agent.accept(first['request_id'])
    second = gateway.submit_experiment(dict(wait=False, idem_key='A2'))
    assert second['state'] == 'queued'
    gateway._publish_experiment(gateway.runs[second['run_id']])
    second = gateway.run(second['run_id'])
    assert agent.mailbox.thread(second['request_id'])['state'] == 'requested'
    gateway = NSparkLabManager(config)
    agent.mailbox.set_delivery_readiness(second['request_id'], False, 'waiting for input')
    with gateway_http(gateway) as gateway_url:
        factory = RemoteMailbox(gateway_url, token=FACTORY)
        queue = factory.delivery_queue()
        assert [row['request_id'] for row in queue] == [first['request_id'], second['request_id']]
        assert [row['state'] for row in queue] == ['accepted', 'requested']
        assert [row['target_id'] for row in queue] == ['spark', 'spark']
        assert queue[1]['readiness'] == 'waiting_prep'
        assert queue[1]['reason'] == 'waiting for input'
        assert factory._call('GET', '/v1/queue?target_id=spark') == dict(deliveries=queue, unavailable_targets=[])
        with pytest.raises(RemoteError, match='Unknown or disabled target'):
            factory._call('GET', '/v1/queue?target_id=unknown')
    agent.mailbox.set_delivery_readiness(second['request_id'], True)
    assert gateway.submit_experiment(dict(a1, wait=True, timeout_s=0))['run_id'] == first['run_id']
    with pytest.raises(ValueError, match='different inputs'):
        gateway.submit_experiment(dict(a1, hypothesis_id='changed'))

    agent.fail(first['request_id'], 'Build failed in Lab')
    agent.accept(second['request_id'])
    package = agent.mailbox.package(second['request_id'])
    checks, results = [], []
    for test in package['lab_task']['tests']:
        for arm in test['arms']:
            if 'check' in test:
                checks.append(dict(test_id=test['id'], check=test['check'], arm=arm, verdict='pass'))
            for metric in test.get('measure', []):
                unit = package['contract']['document']['measurement']['metrics'][metric]['unit']
                for request in test.get('requests', [None]):
                    row = dict(test_id=test['id'], arm=arm, metric=metric, unit=unit, value=1, samples=[1])
                    if request:
                        row['request'] = request
                    results.append(row)
    agent.report(second['request_id'], dict(outcome='completed', summary='Smoke passed', checks=checks, results=results,
        sections=dict(setup='Fixture', results='Smoke passed', deviations='None')))
    for record in (second, first):
        gateway._collect_experiment(gateway.runs[record['run_id']])
    first = gateway.run(first['run_id'])
    second = gateway.run(second['run_id'])
    assert first['state'] == 'failed' and first['summary'] == 'Build failed in Lab'
    assert second['state'] == 'reported' and second['report_valid'] and second['outcome'] == 'completed'
    assert gateway.submit_experiment(dict(a1, wait=True)) == first
    assert len(agent.mailbox.requests()) == 2


def test_factory_delivery_reaches_the_worker_for_its_sealed_profile(tmp_path, server, store):
    default_url, default_root = server
    factory_token = tmp_path / 'factory.token'
    factory_token.write_text(FACTORY)
    config = tmp_path / 'sparks.json'

    def target(target_id, profile, url):
        return dict(target_id=target_id, team_id='team-b', profile=profile, enabled=True,
                    mailbox_url=url, factory_token_file=str(factory_token))

    def create_delivery(manager, task_id, profile):
        contract = v2()
        contract['target']['profile'] = profile
        contract['extensions']['factory.lab-control'] = {'target_affinity': 'default'}
        contract_path = tmp_path / f'{task_id}.json'
        contract_path.write_text(json.dumps(contract))
        store.create_task(dict(task_id=task_id, objective='Route a delivery', contract_id=str(contract_path)))
        subjects = {name: dict(kind='stock', identity=dict(name=name)) for name in ('stock', 'cache')}
        delivery = lab_task(subjects)
        delivery.setdefault('constraints', {})['lab_profile'] = profile
        return manager.compose(task_id, delivery)['package_id']

    matched_root = tmp_path / 'other-profile'
    with receiver(matched_root) as port:
        config.write_text(json.dumps(dict(factory_home=str(tmp_path / 'gateway-state' / 'factory'),
            factory_token_file=str(factory_token), rsi_token_file=str(factory_token), targets=[
                target('default', 'spark-gb10', default_url),
                target('matched', 'other-profile', f'http://127.0.0.1:{port}'),
            ])))
        with gateway_http(NSparkLabManager(config)) as url:
            factory = remote(url, FACTORY, tmp_path, 'via-gateway')
            manager = LabManager(store, factory)
            package_id = create_delivery(manager, 'compatible', 'other-profile')
            request_id = manager.send('compatible', package_id, 'routed')['request_id']
            assert manager.send('compatible', package_id, 'routed')['request_id'] == request_id
            queued, = factory.delivery_queue()
            assert (queued['request_id'], queued['target_id'], queued['state']) == (request_id, 'matched', 'requested')
            assert Mailbox(default_root).requests() == []
            agent = LabAgent(Mailbox(matched_root), 'matched-worker', 'command', 'other-profile')
            serve(agent, CommandAdapter('unused', tmp_path / 'worker'), once=True)
            assert manager.status('compatible', request_id)['state'] == 'accepted'

            unsupported = create_delivery(manager, 'incompatible', 'unconfigured-profile')
            with pytest.raises(RemoteError, match='No enabled Spark target supports Lab profile'):
                manager.send('incompatible', unsupported, 'unsupported')
            assert Mailbox(default_root).requests() == []
            assert agent.mailbox.requests() == [request_id]


@pytest.mark.parametrize('poll_before_outage', [False, True])
def test_gateway_keeps_earlier_deliveries_visible_after_a_target_outage_and_restart(tmp_path, poll_before_outage):
    token_file = tmp_path / 'factory.token'
    token_file.write_text(FACTORY)
    config = tmp_path / 'sparks.json'
    older_root, free_root = tmp_path / 'older', tmp_path / 'free'
    older_request, free_request = 'labreq-' + 'a' * 24, 'labreq-' + 'b' * 24

    def target(name, port):
        return dict(target_id=name, team_id='team-b', enabled=True, profile=name,
                    mailbox_url=f'http://127.0.0.1:{port}', factory_token_file=str(token_file))

    with receiver(free_root) as free_port:
        with receiver(older_root) as older_port:
            config.write_text(json.dumps(dict(factory_home=str(tmp_path / 'factory'),
                factory_token_file=str(token_file), rsi_token_file=str(token_file),
                targets=[target('older', older_port), target('free', free_port)])))
            with gateway_http(NSparkLabManager(config)) as url:
                factory = remote(url, FACTORY, tmp_path, 'publisher')
                for request_id, profile in ((older_request, 'older'), (free_request, 'free')):
                    package = dict(package_id='package-' + profile, origin=dict(task_id='factory-task'),
                                   contract=dict(document=dict(target=profile)), lab_task={})
                    assert factory.open_request(request_id, package)
                    message = factory.post(request_id, 'factory', 'request', dict(lab_profile=profile))
                    assert message['request_id'] == request_id
                acknowledged = Mailbox(older_root).delivery_receipt(older_request)
                if poll_before_outage:
                    Mailbox(older_root).set_delivery_readiness(older_request, False, 'waiting for an input')
                    older, _ = factory.delivery_queue()
                    assert older['readiness'] == 'waiting_prep'

        # The free Spark works its queue. The older Spark's mailbox is also down.
        agent = LabAgent(Mailbox(free_root), 'free', 'command', 'free')
        serve(agent, CommandAdapter('unused', tmp_path / 'worker'), once=True)
        with gateway_http(NSparkLabManager(config)) as url:
            factory = remote(url, FACTORY, tmp_path, 'restarted-gateway')
            response = factory._call('GET', '/v1/queue')
            assert response['unavailable_targets'] == ['older']
            older, free = response['deliveries']
            assert (older['request_id'], older['state'], older['lab_profile'], older['stale']) == (
                older_request, 'requested', 'older', True)
            assert older['readiness'] == ('waiting_prep' if poll_before_outage else 'ready')
            assert (free['request_id'], free['state']) == (free_request, 'accepted')
            assert not free.get('stale')

        # A successful fresh read supersedes the cached pending state.
        with receiver(older_root, older_port):
            mailbox = Mailbox(older_root)
            mailbox.set_delivery_readiness(older_request, True)
            mailbox.post(older_request, 'lab', 'rejected')
            gateway = NSparkLabManager(config)
            restored = gateway.list_delivery_queue('older')
            assert restored['unavailable_targets'] == []
            assert restored['deliveries'][0]['state'] == 'rejected'
            assert not restored['deliveries'][0].get('stale')
            gateway._remember_publication('older', older_request, json.dumps(acknowledged))
        assert NSparkLabManager(config).list_delivery_queue('older') == dict(
            deliveries=[], unavailable_targets=['older'])
