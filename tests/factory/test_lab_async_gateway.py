"""Exercise the deployed gateway against the native HTTP mailbox."""
from http.server import ThreadingHTTPServer
import json
import threading

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox
from test_lab_http import FACTORY, LAB, server  # noqa: F401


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
    with ThreadingHTTPServer(('127.0.0.1', 0), make_handler(gateway)) as httpd:
        worker = threading.Thread(target=httpd.serve_forever, kwargs=dict(poll_interval=0.02))
        worker.start()
        try:
            remote = RemoteMailbox(f'http://127.0.0.1:{httpd.server_port}', token=FACTORY)
            queue = remote.delivery_queue()
            assert [row['request_id'] for row in queue] == [first['request_id'], second['request_id']]
            assert [row['state'] for row in queue] == ['accepted', 'requested']
            assert [row['target_id'] for row in queue] == ['spark', 'spark']
            assert queue[1]['readiness'] == 'waiting_prep'
            assert queue[1]['reason'] == 'waiting for input'
            assert remote._call('GET', '/v1/queue?target_id=spark') == dict(deliveries=queue, unavailable_targets=[])
            with pytest.raises(RemoteError, match='Unknown or disabled target'):
                remote._call('GET', '/v1/queue?target_id=unknown')
        finally:
            httpd.shutdown()
            worker.join()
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
