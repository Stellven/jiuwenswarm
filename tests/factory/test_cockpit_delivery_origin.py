"""The Factory cockpit must follow request receipts when candidates finish out of order."""
import json
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import lab_mailbox
from jiuwenswarm.factory.cockpit_adapters import CockpitAggregator, FactoryLoopAdapter, LabBridgeAdapter
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.lab_collect import collect_pending
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.store import Store

from test_lab_manager import lab_task


def test_cockpit_uses_each_request_binding_and_looks_up_exact_owner(tmp_path):
    task_id = 'task-A'
    with Store(tmp_path) as store:
        store.create_task(dict(task_id=task_id, objective='Compare patches'))
        # Older publication-only receipts point to the sealed package. Report-bound ones name the dispatch.
        package = dict(package_id='p1', origin=dict(task_id=task_id, node_id='deliver_1'),
                       subjects=dict(patch=dict(kind='source', identity=dict(head_tree='a' * 40))),
                       release=dict(digest='1' * 64))
        store.put_artifact(task_id, 'lab-package:p1', json.dumps(package).encode(), 'application/json', None)
        next_patch = dict(package, package_id='p3', subjects=dict(patch=dict(kind='source',
                                                                            identity=dict(head_tree='b' * 40))))
        store.put_artifact(task_id, 'lab-package:p3', json.dumps(next_patch).encode(), 'application/json', None)
        store.put_artifact(task_id, 'release:' + 'f' * 64, b'{}', 'application/vnd.factory.release+json', None)
        first = dict(request_id='labreq-z', package_id='p1')
        second = dict(request_id='labreq-a', package_id='p2', delivery=dict(node_id='deliver_2'))
        third = dict(request_id='labreq-next', package_id='p3')
        for receipt in (first, second, third):
            store.append_observation(task_id, dict(obs_id=receipt['request_id'] + ':request',
                                                   kind='lab_request', values=receipt))
        for receipt, verdict in ((second, 'fail'), (first, 'pass')):
            values = dict(request_id=receipt['request_id'], package_id=receipt['package_id'], valid=True,
                          verdict=verdict, summary='labreq-unrelated', report_sha256='a' * 64)
            store.append_observation(task_id, dict(obs_id=receipt['request_id'] + ':report',
                                                   kind='lab_report', values=values))
    homes = [('run-A', tmp_path, task_id, {})]
    factory = FactoryLoopAdapter(scheduler_service=SimpleNamespace(_homes=lambda: homes))
    deliveries, _ = factory._inspect_store_run(*homes[0])
    assert {d['lab_request_id']: (d['node_id'], d['verdict'], d['valid'], d['release_digest'])
            for d in deliveries} == {'labreq-z': ('deliver_1', 'pass', True, '1' * 64),
                                      'labreq-a': ('deliver_2', 'fail', True, None),
                                      'labreq-next': ('deliver_1', None, None, '1' * 64)}
    assert {d['lab_request_id']: d['candidate_id'] for d in deliveries} == {
        'labreq-z': 'a' * 40, 'labreq-next': 'b' * 40, 'labreq-a': None,
    }
    assert len({d['delivery_id'] for d in deliveries}) == 3
    assert factory.find_store_for_request('labreq-unrelated') is None
    assert factory.find_store_for_request('labreq-a') == (tmp_path, task_id)


def test_same_task_name_in_two_runs_does_not_share_outcomes():
    cockpit = CockpitAggregator(factory_adapter=FactoryLoopAdapter(), lab_adapter=None, rsi_adapter=None)
    runs = [dict(run_id=rid, task_id='common') for rid in ('run-1', 'run-2')]
    requests = [dict(request_id=rid, run_id=run, task_id='common')
                for rid, run in [('req-1', 'run-1'), ('req-2', 'run-2'), ('unbound', None)]]
    _, lineages = cockpit._build_lineages(dict(scheduler_runs=runs), dict(requests=requests), {})
    assert {chain['lineage_id']: [r['request_id'] for r in chain['lab_requests']]
            for chain in lineages} == {'run-1': ['req-1'], 'run-2': ['req-2'], 'unbound': ['unbound']}

    # Even an identical request ID in a different Factory home must not replace the stored outcome.
    existing = dict(lab_request_id='req-2', run_id='run-1', task_id='common', verdict='pass')
    deliveries, lineages = cockpit._build_lineages(
        dict(scheduler_runs=runs, deliveries=[existing]),
        dict(requests=[dict(requests[1], verdict='fail')]), {},
    )
    assert [(d['run_id'], d['verdict']) for d in deliveries] == [('run-1', 'pass'), ('run-2', 'fail')]
    assert not lineages[0]['lab_requests']


def test_manager_verdict_takes_precedence_over_mailbox_summary(monkeypatch):
    adapter = LabBridgeAdapter(manager_url='http://fixture.invalid')
    remote = dict(request_id='r', package_id='p', state='reported', verdict='completed', valid=True)
    monkeypatch.setattr(adapter, '_fetch_remote_requests', lambda url: ({}, [remote.copy()]))
    stored = dict(request_id='r', package_id='p', run_id='actual', state='reported', verdict='fail',
                  valid=True, report_sha256='a' * 64, metrics={}, custody_available=True)
    actual, = adapter.collect(stored_lab_requests=[stored])['requests']
    assert (actual['run_id'], actual['verdict'], actual['valid']) == ('actual', 'fail', True)


def test_request_detail_uses_the_received_envelope_and_verdict(tmp_path):
    rid = 'labreq-' + 'a' * 24
    pkg = dict(package_id='package-A2', origin=dict(task_id='task-A'))
    mailbox_dir, factory_dir = tmp_path / 'mailbox', tmp_path / 'factory'
    mb = lab_mailbox.Mailbox(mailbox_dir)
    mb.open_request(rid, pkg)
    mb.post(rid, 'factory', 'request')
    mb.post(rid, 'lab', 'accepted')
    raw = dict(request_id=rid, package_id=pkg['package_id'], outcome='completed', summary='late copy')
    env = mb.post(rid, 'lab', 'report', raw)
    adapter = LabBridgeAdapter(mailbox_dir=mailbox_dir)
    preliminary = adapter.get_request_detail(rid)
    assert preliminary['report'] == raw
    assert preliminary['valid'] is None
    assert not preliminary['custody_available']

    # The historical sealed package has no Lab task ID, but the received body does.
    received_body = dict(raw, lab_task_id='legacy-task', summary='first received report')
    with Store(factory_dir) as store:
        store.create_task(dict(task_id='task-A', objective='Exercise custody'))
        store.put_artifact('task-A', 'lab-package:package-A2', json.dumps(pkg).encode(), 'application/json', None)
        artifact_id = rid + ':report.json'
        store.put_artifact('task-A', artifact_id, json.dumps(dict(env, body=received_body)).encode(),
                           'application/json', None)
        store.append_observation('task-A', dict(kind='lab_report', obs_id=rid + ':report',
                                                values=dict(request_id=rid, package_id='package-A2', valid=True,
                                                            verdict='fail', problems=[]),
                                                source_artifacts=[artifact_id]))
    owner = FactoryLoopAdapter(scheduler_service=SimpleNamespace(_homes=lambda: [('run', factory_dir, 'task-A', {})]))
    detail = adapter.get_request_detail(rid, factory_adapter=owner)
    assert (detail['report'], detail['verdict'], detail['valid']) == (received_body, 'fail', True)
    assert detail['custody_available']

    with Store(factory_dir) as store:
        store.append_observation('task-A', dict(kind='lab_request', obs_id=rid + ':request',
                                                values=dict(request_id=rid, package_id='other-package')))
    assert adapter.get_request_detail(rid, factory_adapter=owner)['valid'] is None


@pytest.mark.parametrize(('managed', 'compiled'), [(True, False), (False, True), (True, True)])
def test_cockpit_lists_only_reports_matching_manager_custody(tmp_path, managed, compiled):
    task_id, package_id, engine = 'task-A', 'labpkg-a', 'a' * 64
    package = dict(package_id=package_id, origin=dict(task_id=task_id), release=dict(digest='b' * 64))
    values = dict(package_id=package_id, outcome='completed', valid=True, verdict='pass', problems=[])
    results = [dict(test_id='aggregate', arm='candidate', metric='decode_rate', value=52.4, unit='tokens/s')]
    if managed:
        package['contract'] = dict(sha256='c' * 64, document={'extensions': {
            'factory.engine-experiment': {'executable_sha256': engine},
        }})
        values.update(contract_sha256='c' * 64, release_digest='b' * 64, results=results)
    if compiled:
        package['lab_task'] = dict(extensions={'factory.lab-package-v2': {'engine_id': engine}})
        values.update(v2_request_id='labreq-' + 'd' * 24, engine_id=engine)

    mailbox = lab_mailbox.Mailbox(tmp_path / 'mailbox')
    expected = {}
    with Store(tmp_path) as store:
        store.create_task(dict(task_id=task_id, objective='Check report custody'))
        store.put_artifact(task_id, 'lab-package:' + package_id, json.dumps(package).encode(), 'application/json', None)
        for index, pin in enumerate(('mismatch', 'missing', 'match')):
            rid = f'labreq-{index:024x}'
            mailbox.open_request(rid, package)
            mailbox.post(rid, 'factory', 'request')
            mailbox.post(rid, 'lab', 'accepted')
            body = dict(request_id=rid, package_id=package_id, outcome='completed', results=results)
            message = mailbox.post(rid, 'lab', 'report', body)
            encoded = (lab_mailbox.canonical(message) + '\n').encode()
            aid = rid + ':report.json'
            artifact = store.put_artifact(task_id, aid, encoded, 'application/json', None)
            report = dict(values, request_id=rid)
            if pin != 'missing':
                report['report_sha256'] = artifact['sha256'] if pin == 'match' else '0' * 64
            if pin == 'match' or (pin == 'missing' and not compiled):
                expected[rid] = artifact['sha256']
            store.append_observation(task_id, dict(kind='lab_report', obs_id=rid + ':report',
                                                   values=report, source_artifacts=[aid]))

    factory = FactoryLoopAdapter(extra_store_dirs=[tmp_path])
    lab = LabBridgeAdapter(manager_url='', mailbox_dir=tmp_path / 'offline')
    deliveries, listed = factory._inspect_store_run('run-A', tmp_path, task_id, {})
    assert {row['lab_request_id']: row['report_sha256'] for row in deliveries} == expected
    assert {row['request_id']: row['report_sha256'] for row in listed} == expected
    for row in listed:
        detail = lab.get_request_detail(row['request_id'], factory_adapter=factory)
        assert row['custody_available'] and detail['custody_available']
        assert row['report_sha256'] == detail['report_sha256']
        assert row['metrics']['decode_rate'] == detail['metrics']['decode_rate'] == 52.4
    assert lab.get_request_detail('labreq-' + '0' * 24, factory_adapter=factory) is None


def test_cockpit_ignores_a_sibling_report_in_a_legacy_mailbox(tmp_path):
    mailbox = lab_mailbox.Mailbox(tmp_path)
    pending_id, completed_id = 'labreq-' + 'a' * 24, 'labreq-' + 'b' * 24
    for rid, package_id in ((pending_id, 'package-a'), (completed_id, 'package-b')):
        mailbox.open_request(rid, dict(package_id=package_id, origin=dict(task_id='task-A')))
        mailbox.post(rid, 'factory', 'request', dict(package_id=package_id))
        mailbox.post(rid, 'lab', 'accepted')
    report = mailbox.post(completed_id, 'lab', 'report', dict(request_id=completed_id, package_id='package-b',
                                                              outcome='completed', summary='Sibling output'))
    # Simulate a mailbox written by an older receiver that did not validate the report binding.
    wrong_file = tmp_path / 'requests' / pending_id / 'messages' / (report['id'] + '.json')
    wrong_file.write_text(json.dumps(dict(report, request_id=pending_id)))

    adapter = LabBridgeAdapter(manager_url='', mailbox_dir=tmp_path)
    rows = {row['request_id']: row for row in adapter.collect()['requests']}
    assert rows[pending_id]['state'] == 'accepted' and rows[pending_id]['report_sha256'] is None
    assert rows[completed_id]['state'] == 'reported'
    pending = adapter.get_request_detail(pending_id)
    assert pending['report'] is None and pending['verdict'] is None
    assert all(message['type'] != 'report' for message in pending['messages'])
    assert pending['invalid_messages'] == [dict(id=report['id'],
                                                 reason='Report request_id differs from the originating delivery')]
    assert adapter.get_request_detail(completed_id)['report'] == report['body']

    # A matching-looking report still cannot override the package named by the publication.
    wrong_file.write_text(json.dumps(dict(report, request_id=pending_id, body=dict(report['body'], request_id=pending_id))))
    (wrong_file.parent.parent / 'package.json').write_text(json.dumps(mailbox.package(completed_id)))
    pending = adapter.get_request_detail(pending_id)
    assert pending['state'] == 'accepted' and pending['report'] is None
    assert pending['invalid_messages'] == [dict(id=report['id'], reason='Lab package differs from the published delivery')]


def test_offline_cockpit_uses_only_bound_terminal_outcomes(tmp_path):
    task_id, other_task = 'task-A', 'task-B'
    factory_home = tmp_path / 'factory'
    mailbox = lab_mailbox.Mailbox(tmp_path / 'mailbox')
    with Store(factory_home) as store:
        manager = LabManager(store, mailbox, route='mailbox')
        for task in (task_id, other_task):
            store.create_task(dict(task_id=task, objective='Compare patches', contract_id='star-deepseek-v2'))

        def publish(task, candidate):
            subjects = {name: dict(kind='stock', identity=dict(name=name)) for name in ('stock', 'cache')}
            package_id = manager.compose(task, lab_task(subjects), node_id=candidate)['package_id']
            request_id = manager.send(task, package_id, candidate)['request_id']
            return request_id, store.read(task, request_id + ':request')

        failed_id, failed_receipt = publish(task_id, 'deliver-a1')
        pending_id, pending_receipt = publish(task_id, 'deliver-a2')
        foreign_id, foreign_receipt = publish(other_task, 'deliver-b1')

        agent = LabAgent(mailbox, 'spark', 'command')
        agent.accept(failed_id)
        agent.fail(failed_id, 'Engine could not start')
        collected = []
        collect_pending(store, manager, collected.append)
        assert collected == [dict(task_id=task_id, request_id=failed_id, state='failed')]
        blocker = store.read(task_id, failed_id + ':terminal')

        # Neither a sibling's failed package nor a blocker in another task can close A2.
        store.append_observation(task_id, dict(kind='lab_delivery_blocker', obs_id=pending_id + ':terminal',
            values=dict(blocker['values'], request_id=pending_id), source_artifacts=blocker['source_artifacts']))
        store.append_observation(task_id, dict(kind='lab_delivery_blocker', obs_id=foreign_id + ':terminal',
            values=dict(blocker['values'], request_id=foreign_id, package_id=foreign_receipt['values']['package_id']),
            source_artifacts=foreign_receipt['source_artifacts']))
        assert store.read(task_id, failed_id + ':request') == failed_receipt
        assert store.read(task_id, pending_id + ':request') == pending_receipt

    homes = [('run-a', factory_home, task_id, {}), ('run-b', factory_home, other_task, {})]
    factory = FactoryLoopAdapter(scheduler_service=SimpleNamespace(_homes=lambda: homes))
    deliveries_a, stored_a = factory._inspect_store_run(*homes[0])
    deliveries_b, stored_b = factory._inspect_store_run(*homes[1])
    states = {row['lab_request_id']: row['lab_state'] for row in deliveries_a + deliveries_b}
    assert states == {failed_id: 'failed', pending_id: 'requested', foreign_id: 'requested'}
    failed = next(row for row in deliveries_a if row['lab_request_id'] == failed_id)
    assert failed['node_id'] == 'deliver-a1' and failed['delivered_at'] == failed_receipt['created']
    assert failed['run_id'] == failed_receipt['values']['run_id']
    assert failed['verdict'] is None and failed['valid'] is None

    adapter = LabBridgeAdapter(manager_url='', mailbox_dir=tmp_path / 'offline')
    view = adapter.collect(stored_lab_requests=stored_a + stored_b)
    assert view['summary']['failed_count'] == 1 and view['summary']['queue_depth'] == 2
    detail = adapter.get_request_detail(failed_id, factory_adapter=factory)
    assert detail['state'] == 'failed' and detail['source'] == 'factory_sqlite'
    assert detail['run_id'] == failed_receipt['values']['run_id']
    assert detail['package_id'] == failed_receipt['values']['package_id']
    assert detail['report'] is None and not detail['custody_available']
    assert adapter.get_request_detail(pending_id, factory_adapter=factory) is None
    assert adapter.get_request_detail(foreign_id, factory_adapter=factory) is None
