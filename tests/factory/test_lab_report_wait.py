"""Manager publication and bounded collection using a synthetic Lab over the real directory mailbox."""
import json

import pytest

from jiuwenswarm.factory import final_binding, node_contract
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_mailbox import MailboxError
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.taskgraph import seed_plan

from test_lab_http import server  # noqa: F401
from test_lab_manager import build, good_report, lab_task
from test_node_contracts import finalize_planned_node, tiny_nodes, write_contract
from test_node_kit_fixtures import contract_capsules  # noqa: F401


@pytest.fixture
def delivery(store, contract_capsules, tmp_path, monkeypatch):
    task_id = 'report-wait'
    declaration = tiny_nodes()['nodes'][-1]
    declaration.pop('predecessors')
    declaration.pop('inputs')
    declaration['outputs'][0]['require_report'] = True
    path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[declaration]))
    store.create_task(dict(task_id=task_id, objective='receive report', contract_id=path))
    monkeypatch.setenv('FACTORY_NODE_ID', 'deliver')
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.setenv('FACTORY_LAB_REPORT_WAIT_S', '0.025')
    manager = LabManager(store, route='mailbox')
    subjects = {name: dict(kind='native_build', identity=dict(executable_sha256=digest),
                           build_attempt_id=build(store, task_id, digest))
                for name, digest in [('cache', 'e' * 64), ('stock', 'a' * 64)]}
    package = manager.compose(task_id, lab_task(subjects), contract_id=path, node_id='deliver')['package_id']
    seed_plan(store, store.get_task(task_id))
    store.advance_decision(task_id, 0, {'hypothesis': 'receive a report'})
    finalize_planned_node(store, task_id, 'deliver')
    final_binding.freeze_binding(store, task_id, 'deliver', ccs_roots=[contract_capsules])
    return manager, task_id, package


def test_unpublished_package_and_no_consumer(delivery):
    manager, task_id, package = delivery
    staged = 'labreq-' + 'f' * 24
    manager.mailbox.open_request(staged, json.loads(manager.store.artifact_bytes(task_id, 'lab-package:' + package)))
    assert manager.status(task_id, staged)['state'] == 'staged'
    actual = manager.send(task_id, package, 'one', wait_for_report=True)
    assert actual['published'] and actual['report_wait']['timed_out']
    assert actual['state'] == 'requested'
    assert 'acknowledgment' in actual['report_wait']['reason']
    assert manager.report(task_id, actual['request_id'])['report'] is None


def test_lost_publication_reply_then_restart_collects_same_report(delivery, monkeypatch, tmp_path):
    manager, task_id, package = delivery
    original = manager.mailbox.post
    def lose_ack(request_id, sender, kind, body, files):
        original(request_id, sender, kind, body, files)
        raise MailboxError('reply lost after server committed')
    monkeypatch.setattr(manager.mailbox, 'post', lose_ack)
    sent = manager.send(task_id, package, 'one', wait_for_report=False)
    rid = sent['request_id']
    assert sent['published'] and 'report_wait' not in sent
    restarted = LabManager(manager.store, route='mailbox')
    agent = LabAgent(restarted.mailbox, 'spark-lab', 'operator', 'spark-gb10')
    agent.accept(rid)
    samples = tmp_path / 'samples.json'
    samples.write_text('[50,49,23,24]')
    agent.report(rid, good_report(), {'samples': samples})
    received = restarted.send(task_id, package, 'one', wait_for_report=True)
    assert received['request_id'] == rid
    assert received['report_wait']['valid']
    assert received['report_wait']['evidence_id'] == rid + ':report'
    assert [m['type'] for m in received['messages']].count('request') == 1
    assert restarted.report(task_id, rid)['valid']


def test_agent_failure_ends_wait_with_recorded_reason(delivery):
    manager, task_id, package = delivery
    rid = manager.send(task_id, package, 'failed')['request_id']
    agent = LabAgent(manager.mailbox, 'spark-lab', 'operator', 'spark-gb10')
    agent.accept(rid)
    agent.fail(rid, 'Engine could not start', ['model mount unavailable'])
    result = manager.send(task_id, package, 'failed', wait_for_report=True)
    assert result['state'] == 'failed'
    assert not result['report_wait']['timed_out']
    assert result['report_wait']['reason'] == 'Engine could not start'
    assert result['messages'][-1]['problems'] == ['model mount unavailable']


def test_wait_observes_an_actual_consumer_over_http(delivery, server, tmp_path, monkeypatch):
    """The peer is a synthetic operator. HTTP, serialized report and Factory validation are real."""
    import time
    from concurrent.futures import ThreadPoolExecutor
    from test_lab_http import FACTORY, LAB, remote
    from jiuwenswarm.factory.lab_mailbox import request_published

    manager, task_id, package = delivery
    url, _ = server
    manager = LabManager(manager.store, remote(url, FACTORY, tmp_path, 'factory'), route='mailbox')
    lab = LabAgent(remote(url, LAB, tmp_path, 'lab'), 'spark-lab', 'operator', 'spark-gb10')
    samples = tmp_path / 'samples.json'
    samples.write_text('[50,49,23,24]')
    monkeypatch.setenv('FACTORY_LAB_REPORT_WAIT_S', '5')

    def consume():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            for rid in lab.mailbox.requests():
                if request_published(lab.mailbox.thread(rid)):
                    lab.accept(rid)
                    lab.progress(rid, 'synthetic samples prepared')
                    lab.report(rid, good_report(), {'samples': samples})
                    return rid
            time.sleep(0.01)
        pytest.fail('No published request reached the consumer')

    with ThreadPoolExecutor(max_workers=1) as pool:
        seen = pool.submit(consume)
        result = manager.send(task_id, package, 'http-with-consumer', wait_for_report=True)
    assert result['request_id'] == seen.result()
    assert result['state'] == 'reported'
    assert result['report_wait']['valid'] and not result['report_wait']['timed_out']
    assert [m['type'] for m in result['messages']] == ['request', 'accepted', 'progress', 'report']
    assert manager.store.read(task_id, result['report_wait']['evidence_id'])['values']['valid']


def test_uncommitted_send_resumes_single_publication(delivery, monkeypatch, tmp_path):
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    manager, task_id, package = delivery
    original = manager.mailbox.post
    def interrupt(request_id, sender, kind, body, files):
        raise OSError('lost connection before publication')
    monkeypatch.setattr(manager.mailbox, 'post', interrupt)
    with pytest.raises(OSError, match='before publication'):
        manager.send(task_id, package, 'retry-key')
    rid, = manager.mailbox.requests()
    intent = json.loads(manager.store.artifact_bytes(task_id, rid + ':send-intent'))
    assert intent['request_id'] == rid and intent['idem_key'] == 'retry-key'
    assert manager.status(task_id, rid)['state'] == 'staged'
    other = Mailbox(tmp_path / 'another-server')
    with pytest.raises(MailboxError, match='original mailbox required'):
        LabManager(manager.store, other, route='mailbox').send(task_id, package, 'retry-key')
    assert other.requests() == []
    monkeypatch.setattr(manager.mailbox, 'post', original)
    recovered = LabManager(manager.store, route='mailbox').send(task_id, package, 'retry-key')
    assert recovered['request_id'] == rid and recovered['published']
    assert [m['type'] for m in recovered['messages']] == ['request']


def test_running_lab_without_report_preserves_progress(delivery):
    manager, task_id, package = delivery
    sent = manager.send(task_id, package, 'running')
    agent = LabAgent(manager.mailbox, 'spark-lab', 'operator', 'spark-gb10')
    agent.accept(sent['request_id'])
    agent.progress(sent['request_id'], 'engine loading')
    status = manager.send(task_id, package, 'running', wait_for_report=True)
    assert status['state'] == 'running' and status['report_wait']['timed_out']
    assert 'progress' in status['report_wait']['reason']
    assert status['messages'][-1]['note'] == 'engine loading'


def test_concurrent_senders_share_durable_publication(delivery):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from jiuwenswarm.factory.store import Store

    manager, task_id, package = delivery
    barrier = Barrier(2)
    def publish():
        store = Store(manager.store.home)
        try:
            client = LabManager(store, route='mailbox')
            barrier.wait(timeout=5)
            return client.send(task_id, package, 'shared-key')['request_id']
        finally:
            store.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        calls = [pool.submit(publish) for _ in range(2)]
        first, second = [call.result() for call in calls]
    assert first == second
    assert [m['type'] for m in manager.status(task_id, first)['messages']] == ['request']


def test_durable_receipt_prevents_republication_to_an_empty_mailbox(delivery, tmp_path):
    from jiuwenswarm.factory.lab_mailbox import Mailbox
    manager, task_id, package = delivery
    rid = manager.send(task_id, package, 'one')['request_id']
    empty = Mailbox(tmp_path / 'replacement')
    restarted = LabManager(manager.store, empty, route='mailbox')
    with pytest.raises(MailboxError, match=rid + ': Manager already recorded publication'):
        restarted.send(task_id, package, 'one')
    assert empty.requests() == []


def test_restart_between_post_and_store_receipt(delivery, monkeypatch):
    manager, task_id, package = delivery
    def interrupt(*args):
        raise OSError('Factory stopped before storing the receipt')
    monkeypatch.setattr(manager, '_observation', interrupt)
    with pytest.raises(OSError, match='before storing the receipt'):
        manager.send(task_id, package, 'after-post')
    rid, = manager.mailbox.requests()
    restarted = LabManager(manager.store, route='mailbox')
    result = restarted.send(task_id, package, 'after-post')
    assert result['request_id'] == rid
    assert [m['type'] for m in result['messages']] == ['request']
    assert manager.store.read(task_id, rid + ':request')['values']['request_id'] == rid


def test_store_and_mailbox_failures_before_staging_are_recoverable(delivery, monkeypatch):
    manager, task_id, package = delivery
    def offline(*args):
        raise OSError('offline')
    with monkeypatch.context() as fault:
        fault.setattr(manager, '_record', offline)
        with pytest.raises(OSError, match='offline'):
            manager.send(task_id, package, 'before-open')
    assert manager.mailbox.requests() == []
    with monkeypatch.context() as fault:
        fault.setattr(manager.mailbox, 'open_request', offline)
        with pytest.raises(OSError, match='offline'):
            manager.send(task_id, package, 'before-open')
    assert manager.mailbox.requests() == []
    result = LabManager(manager.store, route='mailbox').send(task_id, package, 'before-open')
    rid = result['request_id']
    intent = json.loads(manager.store.artifact_bytes(task_id, rid + ':send-intent'))
    assert intent['package_id'] == package and intent['idem_key'] == 'before-open'
    assert result['published'] and len(result['messages']) == 1


def test_report_poll_respects_remaining_capsule_budget(delivery, monkeypatch):
    from types import SimpleNamespace
    from jiuwenswarm.factory import lab_manager

    manager, task_id, package = delivery
    monkeypatch.setenv('FACTORY_LAB_REPORT_WAIT_S', '1000')
    clock = iter([10, 50])
    monkeypatch.setattr(lab_manager, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    observed = []
    monkeypatch.setattr(manager, '_wait_for_report', lambda *args: observed.append(args[-1]))
    assert manager.send(task_id, package, 'long-transfer', wait_for_report=True)['published']
    assert observed == [5]
