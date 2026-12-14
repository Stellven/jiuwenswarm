"""Local HTTP transport qualification; all measurements are CPU fixtures, no GPU."""
import json
from http.server import ThreadingHTTPServer
import threading

import pytest

from deploy.lab_agent.lab_loop_manager import NSparkLabManager, make_handler
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_collect import collect_pending
from jiuwenswarm.factory.lab_discord import DiscordReportNotifier
from jiuwenswarm.factory.lab_discord_outbox import DiscordNotificationOutbox, notification_authorized
from jiuwenswarm.factory.lab_http import RemoteError, RemoteMailbox
from jiuwenswarm.factory.lab_mailbox import request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id
from jiuwenswarm.factory.store import ScopeDenied, Store
from deploy.lab_agent.sol_lab import add_contract_tests
from test_lab_combined_plan import contract
from test_lab_sol_integration import submission
from test_lab_discord_notifications import notification_lab, _windows_posix_compat
from lab_discord_fixture import _parse_multipart


def _compose(store, tmp_path, relay, task_id):
    document = contract()
    document['extensions']['factory.lab-loop'] = {'target_affinity': 'spark-01'}
    add_contract_tests(document, submission())
    path = tmp_path / (task_id + '.json')
    path.write_text(json.dumps(document), encoding='utf-8')
    store.create_task(dict(task_id=task_id, objective='CPU HTTP qualification', contract_id=str(path)))
    manager = LabManager(store, relay, route='mailbox')
    draft = manager.draft_task(task_id, {'candidate': 'engine'},
                              {'engine': {'kind': 'stock', 'identity': {'name': 'fixture'}}})
    assert draft['problems'] == []
    composed = manager.compose(task_id, draft['lab_task'], node_id='deliver-combined')
    package = json.loads(store.artifact_bytes(task_id, composed['artifact_id']))
    return manager, composed, package


def _report(mailbox, request_id, package):
    agent = LabAgent(mailbox, 'cpu-http-fixture', 'operator', 'spark-gb10')
    agent.accept(request_id, 'CPU fixture only; no engine or GPU execution')
    document = package['contract']['document']
    results, checks = [], []
    for test in package['lab_task']['tests']:
        for arm in test['arms']:
            for metric in test.get('measure', []):
                for request in test.get('requests', []):
                    results.append(dict(test_id=test['id'], arm=arm, request=request,
                                        metric=metric, unit=document['measurement']['metrics'][metric]['unit'],
                                        samples=[1.0]))
            if test.get('check'):
                checks.append(dict(test_id=test['id'], check=test['check'], arm=arm, verdict='pass'))
    agent.report(request_id, dict(outcome='completed', summary='Synthetic HTTP transport fixture',
                                 results=results, checks=checks,
                                 sections={name: 'Synthetic HTTP fixture' for name in ('setup', 'results', 'deviations')},
                                 limits=['No GPU, inference engine or official SOL evaluator was executed.']))


@pytest.mark.parametrize('collector', ['manager', 'standalone'])
def test_authenticated_forwarding_http_restart_and_dedup(notification_lab, tmp_path, monkeypatch, collector):
    lab = notification_lab
    # Only hardware readiness is a fixture; auth, sealed package transport,
    # report validation, durable Store/outbox, and webhook HTTP are real.
    monkeypatch.setattr(lab.manager, '_check_target_eligibility',
                        lambda *a, **k: (True, None, [], 200, {}))
    task_id = 'http-' + collector
    relay = RemoteMailbox(lab.gateway_url, token='ftok')
    with Store(lab.manager.factory_home) as store:
        manager, composed, package = _compose(store, tmp_path, relay, task_id)
        request_id = request_id_for(task_id, composed['package_id'], 'same-key', run_id=package_run_id(package))
        with pytest.raises(RemoteError) as denied:
            RemoteMailbox(lab.gateway_url, token='wrong-test-token').open_request(request_id, package)
        assert denied.value.status == 401
        assert request_id not in lab.manager.req_custody
        sent = manager.send(task_id, composed['package_id'], 'same-key', actor_node='deliver-combined')
        assert sent['request_id'] == request_id
        assert request_id != request_id_for(task_id, composed['package_id'], 'same-key', run_id='another-run')
        assert notification_authorized(store, task_id, request_id) is True
    custody = lab.manager.req_custody[request_id]
    assert custody['_forwarded_notification_authorized'] is True
    assert custody['published'] is True
    assert custody['node_id'] == 'deliver-combined'
    persisted = json.loads((lab.manager.factory_home.parent / 'manager-runs.json').read_text())
    assert persisted['req_custody'][request_id]['_forwarded_notification_authorized'] is True
    assert persisted['req_custody'][request_id]['package_sha256'] == custody['package_sha256']
    _report(RemoteMailbox(lab.mailbox_url, token='ltok'), request_id, package)
    assert lab.state['received'] == []
    home, config = lab.manager.factory_home, lab.manager.discord.config
    lab.manager.close()

    restarted = NSparkLabManager(lab.config_path)
    gateway = ThreadingHTTPServer(('127.0.0.1', 0), make_handler(restarted))
    threading.Thread(target=gateway.serve_forever, daemon=True).start()
    try:
        restored_relay = RemoteMailbox(f'http://127.0.0.1:{gateway.server_port}', token='ftok')
        assert restored_relay.package(request_id)['package_id'] == package['package_id']
        if collector == 'manager':
            restarted._collect_forwarded_reports()
            assert restarted.req_custody[request_id]['forwarded_collection_complete'] is True
            assert restarted.req_custody[request_id]['forwarded_notification']['status'] == 'pending'
        else:
            independent = DiscordNotificationOutbox(
                DiscordReportNotifier(config, state_file=home / 'discord-notifications.json'), home)
            log = []
            with Store(home) as store:
                collect_pending(store, manager=LabManager(store, restored_relay, route='mailbox'),
                                notifier=independent, log=log.append)
            assert log == [dict(task_id=task_id, request_id=request_id, state='reported', discord='pending')]
        with Store(home) as store:
            intent = store.read(task_id, request_id + ':discord-intent')['values']
            assert intent['authorized'] is True
            assert intent['delivery_key'] == restarted.discord.delivery_key
            manager = LabManager(store, restored_relay, route='mailbox')
            assert manager.report(task_id, request_id, expected_node_id='deliver-combined')['valid'] is True
            with pytest.raises(ScopeDenied, match='delivery node'):
                manager.report(task_id, request_id, expected_node_id='other-delivery')
        assert lab.state['received'] == []
        # A fresh collector recovers the durable intent after collection stopped.
        recovered = DiscordNotificationOutbox(
            DiscordReportNotifier(config, state_file=home / 'discord-notifications.json'), home)
        delivered = recovered.process_pending()
        assert len(delivered) == 1 and delivered[0]['status'] == 'sent'
        assert len(lab.state['received']) == 1
        payload, attachment = _parse_multipart(lab.state['received'][0]['content_type'], lab.state['received'][0]['body'])
        assert 'PASS' in payload['embeds'][0]['title']
        assert attachment and b'SOL' in attachment[1]
        restarted._collect_forwarded_reports()
        again = DiscordNotificationOutbox(
            DiscordReportNotifier(config, state_file=home / 'discord-notifications.json'), home)
        assert again.register(task_id, request_id)['status'] == 'sent'
        assert again.process_pending() == []
        assert len(lab.state['received']) == 1
    finally:
        restarted.close()
        gateway.shutdown()
        gateway.server_close()
