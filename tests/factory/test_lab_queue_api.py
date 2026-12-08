"""Operator and HTTP views of the durable delivery queue."""
import json
import threading

import pytest

from jiuwenswarm.factory.lab_agent import main
from jiuwenswarm.factory.lab_http import MailboxServer, RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import Mailbox


@pytest.fixture
def endpoint(tmp_path):
    tokens = {'factory': 'factory-token', 'lab': 'lab-token', 'rsi': 'rsi-token'}
    with MailboxServer(('127.0.0.1', 0), Mailbox(tmp_path), tokens) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.025})
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}'
        finally:
            server.shutdown()
            thread.join()


def test_operator_views_pending_and_controls_readiness_over_http(endpoint, capsys):
    factory = RemoteMailbox(endpoint, 'factory-token')
    lab = RemoteMailbox(endpoint, 'lab-token')
    first, second, staged = ['labreq-' + digit * 24 for digit in ('f', 'a', 'b')]
    origin = {'task_id': 'factory-task'}
    for request in (first, second, staged):
        factory.open_request(request, {'origin': origin, 'package_id': 'package-' + request})
    for request in (first, second):
        factory.post(request, 'factory', 'request', {})

    def cli(*args):
        assert main(['--mailbox', endpoint, '--token', 'lab-token', *args]) == 0
        return json.loads(capsys.readouterr().out)

    rows = cli('queue')
    assert [row['request_id'] for row in rows] == [first, second]
    assert rows[0]['origin'] == origin
    assert rows[0]['package_id'] == 'package-' + first
    assert rows[0]['receipt_sequence'] < rows[1]['receipt_sequence']
    held = cli('hold', first, '--reason', 'waiting for the approved image')
    assert held['reason'] == 'waiting for the approved image'
    assert cli('queue')[0] == held
    assert factory.delivery_queue()[0] == held
    ready = cli('release', first)
    assert ready['readiness'] == rows[0]['readiness'] != held['readiness']
    assert ready['receipt_sequence'] == held['receipt_sequence']
    lab.post(first, 'lab', 'accepted', {})
    assert [row['request_id'] for row in cli('queue')] == [second]
    assert lab.delivery_queue()[0]['state'] == 'accepted'
    assert factory.requests() == sorted([first, second, staged])


@pytest.mark.parametrize('profile', [[], ['--profile', 'spark-gb10']])
def test_queue_cli_reports_partial_gateway_results(profile, monkeypatch, capsys):
    cached = dict(request_id='labreq-' + 'a' * 24, state='requested', target_id='offline', lab_profile='spark-gb10')
    legacy = dict(request_id='labreq-' + 'b' * 24, state='requested', target_id='offline')
    current = dict(request_id='labreq-' + 'c' * 24, state='requested', target_id='online', lab_profile='spark-gb10')
    snapshot = dict(deliveries=[cached, legacy, current], unavailable_targets=['offline'])

    def request(self, method, path):
        assert (method, path) == ('GET', '/v1/queue')
        return snapshot

    monkeypatch.setattr(RemoteMailbox, '_call', request)
    endpoint = 'http://fixture.invalid'
    assert RemoteMailbox(endpoint, 'factory-token').delivery_queue() == [current]
    assert main(['--mailbox', endpoint, '--token', 'factory-token', *profile, 'queue']) == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == ([cached, current] if profile else snapshot['deliveries'])
    warning = json.loads(captured.err)
    assert warning['unavailable_targets'] == ['offline']
    assert 'could not be refreshed' in warning['warning']


def test_readiness_permissions_and_body_validation(endpoint):
    request = 'labreq-' + 'c' * 24
    factory = RemoteMailbox(endpoint, 'factory-token')
    lab = RemoteMailbox(endpoint, 'lab-token')
    rsi = RemoteMailbox(endpoint, 'rsi-token')
    factory.open_request(request, {'package_id': 'p', 'origin': {'task_id': 't'}})
    factory.post(request, 'factory', 'request', {})
    before = lab.delivery_queue()
    for token, status in [('rsi-token', 403), ('wrong-token', 401), ('factory-token', 403)]:
        with pytest.raises(RemoteError, match=str(status)):
            RemoteMailbox(endpoint, token).set_delivery_readiness(request, False, 'text')
    assert rsi._call('GET', f'/v1/requests/{request}/diagnoses') == {'requests': []}
    with pytest.raises(RemoteError, match='403'):
        rsi.delivery_queue()
    for bad in [[], {}, {'ready': 1}, {'ready': 'false'}, {'ready': False, 'reason': True},
                {'ready': True, 'origin': {'task_id': 'new'}}]:
        with pytest.raises(RemoteError, match='400'):
            lab._call('PUT', f'/v1/requests/{request}/readiness', bad)
    assert lab.delivery_queue() == before


def test_misdirected_report_cannot_consume_another_delivery(endpoint):
    factory = RemoteMailbox(endpoint, 'factory-token')
    lab = RemoteMailbox(endpoint, 'lab-token')
    first, second, unknown = ['labreq-' + digit * 24 for digit in ('1', '2', '3')]
    for request in (first, second):
        package = {'package_id': 'package-' + request,
                   'lab_task': {'lab_task_id': 'test-' + request},
                   'origin': {'task_id': 'same-factory-task'}}
        factory.open_request(request, package)
        factory.post(request, 'factory', 'request', {})
        lab.post(request, 'lab', 'accepted', {})
    before = {request: factory.thread(request) for request in (first, second)}
    report = {'request_id': first, 'package_id': 'package-' + first, 'lab_task_id': 'test-' + first}
    for key in report:
        with pytest.raises(RemoteError, match=key):
            lab.post(first, 'lab', 'report', dict(report, **{key: report[key].replace(first, second)}))
    with pytest.raises(RemoteError):
        lab.post(unknown, 'lab', 'report', report)
    assert {request: factory.thread(request) for request in before} == before
    lab.post(first, 'lab', 'report', report)
    assert factory.thread(first)['state'] == 'reported'
    assert factory.thread(second) == before[second]


def test_only_missing_queue_endpoint_signals_legacy_mailbox(endpoint, monkeypatch):
    with pytest.raises(NotImplementedError, match='does not support'):
        RemoteMailbox(endpoint + '/old', 'lab-token').delivery_queue()
    with pytest.raises(RemoteError, match='401'):
        RemoteMailbox(endpoint, 'wrong-token').delivery_queue()
    client = RemoteMailbox(endpoint, 'lab-token')
    for snapshot in ({'deliveries': {}}, {'deliveries': [[]]}, {'deliveries': [], 'unavailable_targets': 'offline'}):
        monkeypatch.setattr(client, '_call', lambda *args: snapshot)
        with pytest.raises(RemoteError, match='Invalid delivery queue'):
            client.delivery_queue()
