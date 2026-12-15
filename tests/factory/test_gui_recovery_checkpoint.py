"""CPU-only checkpoint regressions for authenticated native pause recovery."""
import json
import time

import pytest
from fastapi.testclient import TestClient

from jiuwenswarm.factory import final_binding, node_check, run_pause, scheduler, scheduler_actions, taskgraph
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store

from test_gui_campaign_recovery import operator_recovery, retained  # noqa: F401


@pytest.mark.parametrize('change', ['new_request', 'linked_result'])
def test_signed_checkpoint_tracks_decisive_verifier(operator_recovery, change):
    f = operator_recovery
    f.unblock()
    with Store(f.home) as store:
        graph = taskgraph.plan_get(store, f.task_id)
        node, = graph['nodes']
        node_id = node['node_id']
        context = final_binding.require_for_node(store, store.get_task(f.task_id), node, purpose='fixture check')
        packet = dict(format=node_check.FORMAT, task_id=f.task_id, node_id=node_id, output='node',
                      key='a' * 64, generation=scheduler.attempt_generation(store, f.task_id, node, graph),
                      binding=context.get('binding'), candidates={}, subjects={}, signoffs={})
        checks = node_check.NodeChecks(store)
        seq = checks._request(f.task_id, node_id, 'node', packet)
        error = dict(packet, request_seq=seq, state='finished', outcome='error', passed=False,
                     error_kind='stable_defect', reason='fixture reviewer error', issues=[], findings=[], measurements=[])
        first_result = checks._record(f.task_id, node_id, error, [])
        assert scheduler_actions.retry_check_errors(store, f.task_id) == ({node_id}, set())
        assert run_pause.current(store, f.task_id)['obs_id'] == f.pause_id
        task = store.get_task(f.task_id)

    with TestClient(f.app(), base_url=f.origin) as client:
        def post(payload):
            return client.post(f.route, json=payload, auth=f.auth, headers={'origin': f.origin})

        preview = post({'action': 'preview'}).json()

        with Store(f.home) as store:
            checks = node_check.NodeChecks(store)
            failure = dict(error, error_kind='missing_input', reason='fixture missing input')
            if change == 'new_request':
                seq = checks._request(f.task_id, node_id, 'node', dict(packet, key='b' * 64))
                result = checks._record(f.task_id, node_id, dict(failure, request_seq=seq, key='b' * 64), [])
            else:
                # Supply a later retained host receipt for the same reservation.
                result = store.append_observation(f.task_id, dict(kind=node_check.KIND, values=failure))
            assert result['obs_id'] != first_result['obs_id']
            decisive, _ = node_check.decisive(store, f.task_id, node, 'node')
            assert decisive['obs_id'] == result['obs_id']
            assert scheduler_actions.retry_check_errors(store, f.task_id) == (set(), {result['obs_id']})
            assert taskgraph.plan_get(store, f.task_id) == graph
            assert run_pause.current(store, f.task_id)['obs_id'] == f.pause_id
            # Hold the feed cursor fixed to model another retained snapshot with
            # the same signed task row and different verifier evidence.
            with store._transaction():
                store._db.execute('UPDATE tasks SET evidence_cursor=? WHERE task_id=?',
                                  (task['evidence_cursor'], f.task_id))
            assert store.get_task(f.task_id) == task

        response = post({'action': 'resume', 'confirmation': preview['confirmation']})
        assert response.status_code == 409, response.json()
        assert response.json()['code'] == 'stale_checkpoint'
        assert post({'action': 'preview'}).json()['checkpoint'] != preview['checkpoint']
        assert not f.calls


def test_signed_checkpoint_ignores_unrelated_measurement(operator_recovery):
    f = operator_recovery
    with TestClient(f.app(), base_url=f.origin) as client:
        options = dict(auth=f.auth, headers={'origin': f.origin}, json={'action': 'preview'})
        preview = client.post(f.route, **options).json()
        with Store(f.home) as store:
            store.append_observation(f.task_id, dict(kind='measurement', values={'value': 1}))
        assert client.post(f.route, **options).json()['checkpoint'] == preview['checkpoint']


def test_native_release_preserves_blocked_state_after_graph_drift(operator_recovery, monkeypatch):
    f = operator_recovery
    f.unblock()
    native_resume = run_pause.resume

    def resume_then_hold(store, task_id, *args, **kwargs):
        released = native_resume(store, task_id, *args, **kwargs)
        with Store(f.home) as edited_store:
            Controller(store=edited_store).operator(task_id, 'hold', 'deliver', 'fixture post-release hold')
        return released

    monkeypatch.setattr(run_pause, 'resume', resume_then_hold)
    with TestClient(f.app(), base_url=f.origin) as client:
        options = dict(auth=f.auth, headers={'origin': f.origin})
        preview = client.post(f.route, json={'action': 'preview'}, **options).json()
        applied = client.post(f.route, json={'action': 'resume', 'confirmation': preview['confirmation']}, **options)
        assert applied.status_code == 200, applied.json()
        for _ in range(100):
            receipt = client.get(f.route, auth=f.auth).json()
            if receipt['status'] != 'pause_released':
                break
            time.sleep(.03)
        assert not f.calls
        assert receipt['status'] == 'continuation_blocked'
        assert receipt['continuation'] == 'native_recovery_checkpoint_changed'

    with Store(f.home) as store:
        pause, release = run_pause.records(store, f.task_id)
        assert pause['obs_id'] == release['pause'] == preview['pause_id']
        assert release['obs_id'] == receipt['release_id']
        assert run_pause.current(store, f.task_id) is None
        assert taskgraph.plan_get(store, f.task_id)['nodes'][0]['hold'] == 'fixture post-release hold'
    assert json.loads(f.ledger.read_text())['completed_iterations'] == 0
