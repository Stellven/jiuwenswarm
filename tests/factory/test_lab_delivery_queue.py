"""Multiple real source-bundle publications over HTTP with a bounded stand-in for hardware execution."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import shlex
import sys
import threading
import time

import pytest

from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, build_summary, serve
from jiuwenswarm.factory.lab_collect import collect_pending
from jiuwenswarm.factory.lab_http import MailboxServer
from jiuwenswarm.factory.lab_mailbox import Mailbox, MailboxError
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import ScopeDenied, Store

from test_lab_build import repo, run_app  # noqa: F401 - shared source checkout fixture
from test_lab_http import FACTORY, LAB, remote
from test_lab_manager import good_report, lab_task, v2


@contextmanager
def receiver(root, port=0):
    server = MailboxServer(('127.0.0.1', port), Mailbox(root), dict(factory=FACTORY, lab=LAB))
    thread = threading.Thread(target=server.serve_forever, kwargs=dict(poll_interval=0.02))
    thread.start()
    try:
        yield server.server_port
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def send_candidate(manager, checkout, base, number, task_id, delivery, *, checks_only=False):
    (checkout / 'util.c').write_text(f'int util(void){{return {number};}}\n')
    source = manager.source_bundle(task_id, checkout, base, 'hello', include_base=True)
    task = lab_task(dict(stock=dict(kind='stock', identity=dict(name='stock')), cache=source['subject']))
    task['lab_task_id'] = delivery
    if checks_only:
        task['tests'] = [test for test in task['tests'] if 'check' in test]
    package = manager.compose(task_id, task, node_id='deliver-' + delivery)
    sent = manager.send(task_id, package['package_id'], delivery)
    return sent['request_id'], package['package_id'], source['subject']['identity']['head_tree']


def command_fixture(tmp_path):
    (tmp_path / 'fixture-report.json').write_text(json.dumps(good_report()))
    script = tmp_path / 'fixture.py'
    script.write_text('''import json, sys, time
from pathlib import Path

root, package, output, payloads = map(Path, sys.argv[1:])
delivery = json.loads(package.read_text())['lab_task']['lab_task_id']
head_tree = json.loads(payloads.read_text())['cache']['head_tree']
with (root / 'executed').open('a') as log:
    print(delivery, file=log)
if delivery == 'incumbent':
    while not (root / 'release-slot').exists():
        time.sleep(0.01)
(output / 'files' / 'samples').write_text(head_tree)
(output / 'report.json').write_bytes((root / 'fixture-report.json').read_bytes())
''')
    argv = [sys.executable, str(script), str(tmp_path), '{package}', '{output}', '{payloads}']
    return CommandAdapter(shlex.join(argv), tmp_path / 'work', timeout_s=20, build_sources=True,
                          build_cache=tmp_path / 'build')


@pytest.mark.parametrize('blocked', ['prep', 'target'])
def test_busy_lab_queues_source_candidates_and_resumes_in_receipt_order(tmp_path, repo, blocked):
    checkout, base = repo
    home, mailbox_root = tmp_path / 'factory', tmp_path / 'mailbox'
    adapter = command_fixture(tmp_path)
    executed = tmp_path / 'executed'
    other_contract = 'star-deepseek-v2'
    if blocked == 'target':
        document = v2()
        document['target']['profile'] = 'other-target'
        other_contract = tmp_path / 'other-contract.json'
        other_contract.write_text(json.dumps(document))

    def step(agent):
        serve(agent, adapter, once=True)

    def pending(mailbox):
        return [row for row in mailbox.delivery_queue() if row['state'] == 'requested']

    with receiver(mailbox_root) as port, Store(home) as store:
        url = f'http://127.0.0.1:{port}'
        lab = remote(url, LAB, tmp_path, 'lab')
        agent = LabAgent(lab, 'spark-worker', 'command', 'spark-gb10')
        manager = LabManager(store, remote(url, FACTORY, tmp_path, 'factory'))
        for task_id, contract in [('task-a', 'star-deepseek-v2'), ('task-b', str(other_contract))]:
            store.create_task(dict(task_id=task_id, objective='Queue source candidates', contract_id=contract))

        incumbent, _, _ = send_candidate(manager, checkout, base, 10, 'task-a', 'incumbent')
        step(agent)
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(step, agent)
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not running.done():
                    if executed.exists() and executed.read_text().splitlines() == ['incumbent']:
                        break
                    time.sleep(0.01)
                assert executed.read_text().splitlines() == ['incumbent']
                assert lab.thread(incumbent)['state'] == 'running'
                cases = [('task-b', 'b1'), ('task-a', 'a1'), ('task-a', 'a2')]
                deliveries = [send_candidate(manager, checkout, base, i, task_id, name)
                              for i, (task_id, name) in enumerate(cases, start=11)]
                ids, packages, trees = zip(*deliveries)
                assert len(set(ids)) == len(set(packages)) == len(set(trees)) == 3
                if blocked == 'prep':
                    lab.set_delivery_readiness(ids[0], False, 'waiting for the approved input')
                queue = pending(lab)
                assert [row['request_id'] for row in queue] == list(ids)
                assert [row['package_id'] for row in queue] == list(packages)
                assert [row['origin'] for row in queue] == [
                    dict(task_id=task_id, node_id='deliver-' + name) for task_id, name in cases]
                sequences = [row['receipt_sequence'] for row in queue]
                assert sequences[0] < sequences[1] < sequences[2]
                if blocked == 'prep':
                    assert queue[0]['readiness'] == 'waiting_prep'
                    assert queue[0]['reason'] == 'waiting for the approved input'
                step(agent)  # A second poll for this busy slot must leave the queued candidates alone.
                assert pending(lab) == queue
                assert lab.thread(incumbent)['state'] == 'running'
            finally:
                (tmp_path / 'release-slot').touch()
            running.result(timeout=10)
        assert manager.report('task-a', incumbent)['valid']

    # Reopen both persistence boundaries using the same URL and empty client caches.
    with receiver(mailbox_root, port), Store(home) as store:
        lab = remote(url, LAB, tmp_path, 'restarted-lab')
        manager = LabManager(store, remote(url, FACTORY, tmp_path, 'restarted-factory'))
        spark = LabAgent(lab, 'spark-worker', 'command', 'spark-gb10')
        assert pending(lab) == queue
        assert manager.send('task-a', packages[1], 'a1')['request_id'] == ids[1]
        assert pending(lab) == queue

        # b1 is older but unavailable; a1 and a2 are both ready. Only a1 takes the slot.
        step(spark)
        assert lab.thread(ids[1])['state'] == 'accepted'
        assert [row['request_id'] for row in pending(lab)] == [ids[0], ids[2]]
        step(spark)
        assert lab.thread(ids[1])['state'] == 'reported'
        if blocked == 'prep':
            lab.set_delivery_readiness(ids[0], True)
            first_target = spark
        else:
            first_target = LabAgent(lab, 'other-worker', 'command', 'other-target')
        step(first_target)
        assert lab.thread(ids[0])['state'] == 'accepted'
        step(first_target)
        step(spark)
        step(spark)
        step(spark)  # An idle extra poll cannot repeat the final command.
        assert pending(lab) == []
        assert executed.read_text().splitlines() == ['incumbent', 'a1', 'b1', 'a2']
        for (task_id, _), (request_id, _, head_tree) in zip(cases, deliveries):
            report = manager.report(task_id, request_id)
            assert report['valid'], report['problems']
            assert store.artifact_bytes(task_id, report['report']['files'][0]['artifact_id']).decode() == head_tree


def test_reports_return_to_original_deliveries_out_of_order(tmp_path, repo, monkeypatch):
    checkout, base = repo
    cases = [('task-a', 'a1', 11), ('task-a', 'a2', 12), ('task-b', 'b1', 13)]
    with receiver(tmp_path / 'mailbox') as port, Store(tmp_path / 'factory') as store:
        url = f'http://127.0.0.1:{port}'
        manager = LabManager(store, remote(url, FACTORY, tmp_path, 'factory'))
        lab = remote(url, LAB, tmp_path, 'lab')
        agent = LabAgent(lab, 'native-fixture', 'operator')
        for task in ('task-a', 'task-b'):
            store.create_task(dict(task_id=task, objective='Check source patches', contract_id='star-deepseek-v2'))

        deliveries = {}
        claims = {}
        custody = {}
        for task, name, number in cases:
            deliveries[name] = send_candidate(manager, checkout, base, number, task, name, checks_only=True)
            request = deliveries[name][0]
            claims[name] = agent.accept(request)
            custody[name] = store.read(task, request + ':request')
        assert [row['request_id'] for row in lab.delivery_queue()] == [row[0] for row in deliveries.values()]
        assert all(len(set(column)) == 3 for column in zip(*deliveries.values()))

        reports = {}
        for task, name, number in reversed(cases):
            request, package, tree = deliveries[name]
            fetched = agent.fetch(request, build=True, build_cache=tmp_path / 'build')['cache']
            assert fetched['build']['head_tree'] == tree
            output = run_app(fetched['build'])
            assert output == f'stock {number}'
            # A2 deliberately returns 12 instead of the expected A1 baseline of 11.
            expected = 'stock 13' if task == 'task-b' else 'stock 11'
            verdict = 'pass' if output == expected else 'fail'
            sample = tmp_path / f'{name}.txt'
            sample.write_text(output)
            check = dict(test_id='parity', check='gate_unset_parity', arm='C3', verdict=verdict)
            draft = dict(outcome='completed', summary=f'Expected {expected}. Observed {output}.',
                         checks=[check], builds=dict(cache=build_summary(fetched)))
            message = agent.report(request, draft, {'samples': sample})

            if name == 'a1':
                cursors = {task_id: store.get_task(task_id)['evidence_cursor'] for task_id in ('task-a', 'task-b')}
                # A2 is sealed by the same Factory task but was never the package on A1's send receipt.
                a2_package = lab.package(deliveries['a2'][0])
                with monkeypatch.context() as patch:
                    patch.setattr(manager.mailbox, 'package', lambda _: a2_package)
                    with pytest.raises(ScopeDenied, match='differs from the sealed package'):
                        manager.report(task, request)
                wrong_report = lab.latest(deliveries['a2'][0], 'report')
                thread = manager.mailbox.thread(request)
                # Simulate a receiver reading another candidate's terminal response in this thread.
                thread['messages'] = [wrong_report if m['type'] == 'report' else m for m in thread['messages']]
                with monkeypatch.context() as patch:
                    patch.setattr(manager.mailbox, 'thread', lambda _: thread)
                    with pytest.raises(MailboxError):
                        manager.report(task, request)
                with pytest.raises(ScopeDenied):
                    manager.report('task-b', request)
                with pytest.raises(ValueError, match='Unknown lab request'):
                    manager.report(task, 'labreq-' + '0' * 24)
                for task_id, cursor in cursors.items():
                    assert store.get_task(task_id)['evidence_cursor'] == cursor

            collected = []
            collect_pending(store, manager, collected.append)
            assert collected == [dict(task_id=task, request_id=request, state='reported')]
            receipt = manager.report(task, request)
            reports[name] = receipt
            assert receipt['valid'], receipt['problems']
            recorded = store.read(task, receipt['evidence_id'])['values']
            assert recorded['package_id'] == package and recorded['request_id'] == request
            assert recorded['node_id'] == 'deliver-' + name and recorded['lab_task_id'] == name
            assert recorded['verdict'] == verdict
            assert store.artifact_bytes(task, recorded['files'][0]['artifact_id']) == sample.read_bytes()
            stored = json.loads(store.artifact_bytes(task, receipt['report_artifact_id']))
            assert stored == message and stored['body']['builds']['cache']['head_tree'] == tree
            if name == 'b1':
                assert agent.report(request, draft, {'samples': sample}) == message
                assert manager.report(task, request) == receipt
                collected.clear()
                collect_pending(store, manager, collected.append)
                assert collected == []

        assert [reports[name]['report']['verdict'] for _, name, _ in cases] == ['pass', 'fail', 'pass']
        for task, name, _ in cases:
            request = deliveries[name][0]
            assert store.read(task, request + ':request') == custody[name]
            thread = lab.thread(request)
            assert [m for m in thread['messages'] if m['type'] == 'accepted'] == [claims[name]]
            assert sum(m['type'] == 'report' for m in thread['messages']) == 1
        for task in ('task-a', 'task-b'):
            assert {row['id'] for row in store.query(task, kinds=['lab_report'])['items']} == {
                reports[name]['evidence_id'] for owner, name, _ in cases if owner == task}
