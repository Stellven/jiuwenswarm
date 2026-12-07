"""The Factory cockpit must follow request receipts when candidates finish out of order."""
import json
from types import SimpleNamespace

from jiuwenswarm.factory import lab_mailbox
from jiuwenswarm.factory.cockpit_adapters import CockpitAggregator, FactoryLoopAdapter, LabBridgeAdapter
from jiuwenswarm.factory.store import Store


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

    received_body = dict(raw, summary='first received report')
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
