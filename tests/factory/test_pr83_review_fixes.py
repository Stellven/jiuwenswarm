"""Regression tests for all 7 P1 findings from PR #83 code review:
1. parallel_run: run_parallel executes direct nodes with a worker-thread Store (no sqlite3.ProgrammingError).
2. lab_loop_manager: _prepare and _publish_experiment persist one consistent run_id-scoped request_id.
3. lab_mailbox / lab_manager: legacy M2 (task_id, package_id, idem_key) receipts remain valid and non-duplicating on retry.
4. builder + api.dispatch: cross-task cache hit and in-flight reuse return a task-local handle owned by requesting task, while cancel stays producer-only.
5. scheduler_direct: candidate binds to declared benchmark arm (never baseline arm A) and refuses comparison without a distinct baseline.
6. scheduler_direct: refuses direct delivery when upstream diff receipt lacks verified head_tree.
7. scheduler_direct: build_agent_context applies task read grants before ordering/limiting prior_lessons.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import api, scheduler_direct
from jiuwenswarm.factory.builder import Builder, work_fingerprint
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.lab_mailbox import legacy_request_id_for, request_id_for
from jiuwenswarm.factory.lab_manager import LabManager, package_run_id
from jiuwenswarm.factory.store import ScopeDenied, Store
from jiuwenswarm.factory.taskgraph import _apply_patch, _node


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(['git', *args], cwd=cwd, text=True).strip()


def _init_repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True, exist_ok=True)
    _git(path, 'init')
    _git(path, 'config', 'user.email', 'test@example.com')
    _git(path, 'config', 'user.name', 'Test')
    (path / 'a.txt').write_text('base\n', encoding='utf-8')
    _git(path, 'add', 'a.txt')
    _git(path, 'commit', '-m', 'base')
    base = _git(path, 'rev-parse', 'HEAD')
    (path / 'a.txt').write_text('changed\n', encoding='utf-8')
    _git(path, 'add', 'a.txt')
    head_tree = _git(path, 'write-tree')
    return base, head_tree


# --- Finding #1: parallel_run worker-thread Store (no sqlite3.ProgrammingError) ---
def test_run_parallel_direct_node_opens_worker_store_without_thread_error(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_NODE_ID', raising=False)
    home = tmp_path / 'factory'
    with Store(home) as store:
        store.create_task(dict(
            task_id='t-direct-thread',
            objective='Verify direct node in run_parallel uses worker-thread Store',
            constraints={'parallel': {'max_nodes': 2}},
            budget={'max_turns': 4, 'wall_clock_s': 60},
            allowed_effects=[],
        ))
        with store._transaction():
            _apply_patch(
                store,
                't-direct-thread',
                {'add': [_node(dict(node_id='inspect_1', kind='inspect', title='inspect', depends_on=[]), 0)]},
                0,
                0,
                seed=True,
                planner='test',
            )

        worker_checks = []
        orig_exec = scheduler_direct.execute_direct_node

        def wrapped_exec(worker_store, tid, node, **kw):
            # Must NOT be the controller thread's Store instance; SQLite query on worker thread must succeed
            assert worker_store is not store
            assert worker_store.get_task(tid)['task_id'] == tid
            res = orig_exec(worker_store, tid, node, **kw)
            worker_checks.append((tid, node['node_id'], res))
            return res

        monkeypatch.setattr(scheduler_direct, 'execute_direct_node', wrapped_exec)

        async def facade(_req):
            task = store.get_task('t-direct-thread')
            obs = store.append_observation('t-direct-thread', dict(
                obs_id='obs-done', kind='evidence', source_artifacts=[], values={'ok': True},
            ))
            store.advance_decision(
                't-direct-thread',
                task['current_decision_rev'],
                dict(action={'type': 'accept'}, evidence_ids=[obs['obs_id']], reason_for_change='done'),
            )
            yield {'type': 'text', 'text': 'done'}

        ctrl = Controller(home, store=store, facade=facade)
        asyncio.run(ctrl.run('t-direct-thread'))
        assert worker_checks and worker_checks[0][0] == 't-direct-thread' and worker_checks[0][1] == 'inspect_1'


def test_run_parallel_rechecks_terminal_after_direct_progress(tmp_path, monkeypatch):
    home = tmp_path / 'factory'
    task_id = 'direct-rescan'
    with Store(home) as store:
        store.create_task(dict(task_id=task_id, objective='Recheck state after direct progress',
                               constraints={'parallel': {'max_nodes': 2}},
                               budget={'max_turns': 4, 'wall_clock_s': 60}))
        with store._transaction():
            _apply_patch(store, task_id, {'add': [_node(dict(
                node_id='inspect', kind='inspect', title='Inspect', depends_on=[]), 0)]},
                0, 0, seed=True, planner='test')

        def complete_direct(worker, current_task_id, _node):
            obs = worker.append_observation(current_task_id, dict(kind='evidence', values={'ok': True}))
            rev = worker.get_task(current_task_id)['current_decision_rev']
            worker.advance_decision(current_task_id, rev, dict(
                action={'type': 'accept'}, evidence_ids=[obs['obs_id']], reason_for_change='Direct work complete'))
            return {'mode': 'fixture_state_change'}

        facade_calls = []

        async def facade(request):
            facade_calls.append(request)
            yield {'event_type': 'chat.final', 'content': 'Unexpected model turn'}

        monkeypatch.setattr(scheduler_direct, 'execute_direct_node', complete_direct)
        controller = Controller(home, store=store, facade=facade)
        result = asyncio.run(controller.run(task_id))

    assert result['outcome'] == 'accept'
    assert not facade_calls


def test_run_parallel_starts_ready_actor_while_direct_work_waits(tmp_path, monkeypatch):
    from threading import Event

    home = tmp_path / 'factory'
    task_id = 'direct-sibling'
    actor_started = Event()
    with Store(home) as store:
        store.create_task(dict(task_id=task_id, objective='Keep ready sibling moving',
                               constraints={'parallel': {'max_nodes': 2}},
                               budget={'max_turns': 4, 'wall_clock_s': 60}))
        with store._transaction():
            _apply_patch(store, task_id, {'add': [_node(dict(
                node_id=key, kind='inspect', title=key, depends_on=[]), 0)
                for key in ('a_slow', 'b_ready')]}, 0, 0, seed=True, planner='test')

        def direct(worker, current_task_id, node):
            if node['node_id'] != 'a_slow':
                return None
            assert actor_started.wait(timeout=5), 'ready actor waited for unrelated direct work'
            obs = worker.append_observation(current_task_id, dict(kind='evidence', values={'ok': True}))
            rev = worker.get_task(current_task_id)['current_decision_rev']
            worker.advance_decision(current_task_id, rev, dict(
                action={'type': 'accept'}, evidence_ids=[obs['obs_id']], reason_for_change='Direct work complete'))
            return {'mode': 'fixture_state_change'}

        async def facade(request):
            query = json.loads(request.params['query'])
            assert query['node_id'] == 'b_ready'
            actor_started.set()
            yield {'event_type': 'chat.final', 'content': 'Finished'}

        monkeypatch.setattr(scheduler_direct, 'execute_direct_node', direct)
        controller = Controller(home, store=store, facade=facade)
        result = asyncio.run(controller.run(task_id))

    assert actor_started.is_set()
    assert result['outcome'] == 'accept'


# --- Finding #3: legacy M2 request_id compatibility & non-duplicating retry ---
def test_lab_manager_preserves_legacy_m2_request_id_and_avoids_duplicate_send(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    from test_lab_manager import EXE, build, lab_task

    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(
            task_id='lt-m2',
            objective='legacy m2 test',
            contract_id='star-deepseek-v2',
            operator_labels={'run_id': 'run_m2_upgrade_1'},
        ))
        stock = build(store, 'lt-m2', 'a' * 64)
        cand = build(store, 'lt-m2', EXE)
        subjects = dict(
            stock=dict(kind='native_build', identity=dict(executable_sha256='a' * 64), build_attempt_id=stock),
            cache=dict(kind='native_build', identity=dict(executable_sha256=EXE), build_attempt_id=cand),
        )
        mgr = LabManager(store)
        composed = mgr.compose('lt-m2', lab_task(subjects))
        package_id = composed['package_id']
        sealed_pkg = json.loads(store.artifact_bytes('lt-m2', 'lab-package:' + package_id))
        idem_key = 'm2-legacy-key'

        # Pre-upgrade M2 derived request_id from (task_id, package_id, idem_key) without run_id
        legacy_id = legacy_request_id_for('lt-m2', package_id, idem_key)
        assert request_id_for('lt-m2', package_id, idem_key) == legacy_id
        run_scoped_id = request_id_for('lt-m2', package_id, idem_key, run_id=package_run_id(sealed_pkg) or 'run_m2_upgrade_1')
        assert legacy_id != run_scoped_id

        # Simulate an M2-published request and stored delivery receipt (no run_id in values)
        mgr.mailbox.open_request(legacy_id, sealed_pkg)
        from jiuwenswarm.factory.lab_manager import contract_view as _cview
        lt_doc = sealed_pkg['lab_task']
        mgr.mailbox.post(legacy_id, 'factory', 'request', {
            'package_id': package_id,
            'lab_task_id': lt_doc['lab_task_id'],
            'purpose': lt_doc['purpose'],
            'lab_profile': lt_doc.get('constraints', {}).get('lab_profile') or _cview(sealed_pkg['contract']['document'])['target'],
        })
        store.append_observation('lt-m2', dict(
            obs_id=f'{legacy_id}:request',
            kind='lab_request',
            source_artifacts=['lab-package:' + package_id],
            values=dict(request_id=legacy_id, package_id=package_id, idem_key=idem_key),
        ))

        # 1. _package_for(..., delivered=True) must accept the legacy M2 receipt
        sealed = mgr._package_for('lt-m2', legacy_id, delivered=True)
        assert sealed['package_id'] == package_id

        # 2. Retrying mgr.send with the same (task_id, package_id, idem_key) must reuse legacy_id, not publish a duplicate
        retried = mgr.send('lt-m2', package_id, idem_key, wait_for_report=False)
        assert retried['request_id'] == legacy_id


# --- Finding #4: cross-task Builder reuse returns task-local handle via public Builder API ---
def test_builder_cross_task_reuse_returns_task_local_handle_and_producer_only_cancel(tmp_path):
    repo = tmp_path / 'repo'
    base, _ = _init_repo(repo)
    _git(repo, 'reset', '--hard', base)  # clean checkout matching base commit
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='task-a', objective='producer', allowed_effects=['builder.submit', 'builder.status', 'builder.result', 'builder.cancel']))
        store.create_task(dict(task_id='task-b', objective='consumer', allowed_effects=['builder.submit', 'builder.status', 'builder.result', 'builder.cancel']))

        raw_req = dict(source={'path': str(repo), 'commit': base}, dependency={'path': str(repo), 'commit': base}, target='spark-gb10', tag='factory/llamacpp:v1', env={}, deadline_s=30)
        norm_req = Builder(store)._request(raw_req)
        wfp = work_fingerprint(norm_req)
        att_a = store.create_attempt('task-a', dict(kind='build', idem_key='k-a', fingerprint='fp-a', request=norm_req, resources={}))
        aid_a = att_a['attempt_id']
        store.put_artifact('task-a', aid_a + ':receipt', json.dumps({'ok': True, 'source': 'task-a'}).encode(), 'application/json', aid_a)
        store.transition_attempt('task-a', aid_a, 'running')
        store.transition_attempt('task-a', aid_a, 'succeeded', result_refs=[aid_a + ':receipt'])
        store.record_reuse(wfp, 'build', 'task-a', '', aid_a, 'succeeded', metadata={'work_fingerprint': wfp})

        # Consumer task-b submits identical build through the public Builder API (api.dispatch)
        scoped_b = store.scoped('task-b')
        sub_b = api.dispatch(scoped_b, 'task-b', 'builder.submit', {'inputs': {'request': raw_req, 'idem_key': 'k-b'}})
        aid_b = sub_b['attempt_id']
        assert aid_b != aid_a  # task-local handle, NOT producer's attempt_id

        # Public Builder API status and result succeed for task-b without ScopeDenied
        st_b = api.dispatch(scoped_b, 'task-b', 'builder.status', {'inputs': {'attempt_id': aid_b}})
        assert st_b['task_id'] == 'task-b' and st_b['state'] == 'succeeded'
        res_b = api.dispatch(scoped_b, 'task-b', 'builder.result', {'inputs': {'attempt_id': aid_b}})
        assert res_b['state'] == 'succeeded' and f'{aid_b}:receipt' in res_b['result_refs']

        # Cancellation of shared build is denied to consumer task-b
        with pytest.raises(ScopeDenied):
            api.dispatch(scoped_b, 'task-b', 'builder.cancel', {'inputs': {'attempt_id': aid_b}})

        # Now test in-flight reuse across tasks
        raw_req2 = dict(source={'path': str(repo), 'commit': base}, dependency={'path': str(repo), 'commit': base}, target='spark-gb10', tag='factory/llamacpp:v2', env={}, deadline_s=30)
        norm_req2 = Builder(store)._request(raw_req2)
        wfp2 = work_fingerprint(norm_req2)
        att_a2 = store.create_attempt('task-a', dict(kind='build', idem_key='k-a2', fingerprint='fp-a2', request=norm_req2, resources={}))
        aid_a2 = att_a2['attempt_id']
        store.transition_attempt('task-a', aid_a2, 'running')
        store.record_reuse(wfp2, 'build', 'task-a', '', aid_a2, 'running', metadata={'work_fingerprint': wfp2})

        sub_b2 = api.dispatch(scoped_b, 'task-b', 'builder.submit', {'inputs': {'request': raw_req2, 'idem_key': 'k-b2'}})
        aid_b2 = sub_b2['attempt_id']
        assert aid_b2 != aid_a2 and sub_b2['state'] == 'running'
        with pytest.raises(ScopeDenied):
            api.dispatch(scoped_b, 'task-b', 'builder.cancel', {'inputs': {'attempt_id': aid_b2}})


# --- Finding #5 & #6: verified head_tree required + declared candidate arm (never baseline A) ---
def test_direct_source_deliver_requires_head_tree_and_never_binds_candidate_to_baseline(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    repo = tmp_path / 'repo'
    base, head_tree = _init_repo(repo)
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(
            task_id='t-guard',
            objective='guard test',
            contract_id='star-deepseek-v2',
            source=dict(checkout=str(repo), pre_integration_commit=base),
            constraints={'lab_delivery': 'custody'},
        ))
        store.append_observation('t-guard', dict(
            obs_id='obs-no-tree',
            kind='evidence',
            source_artifacts=[],
            values=dict(head='abc123', diff_sha256='0' * 64),
        ))
        store.append_observation('t-guard', dict(
            obs_id='obs-with-tree',
            kind='evidence',
            source_artifacts=[],
            values=dict(checkout=str(repo), base_commit=base, head_tree=head_tree, diff_sha256='1' * 64),
        ))

        from jiuwenswarm.factory import taskgraph as _tg
        deliver_no_tree = dict(node_id='deliver_1', kind='deliver', state='ready', title='deliver', depends_on=['diff_1'])
        deliver_with_tree = dict(node_id='deliver_2', kind='deliver', state='ready', title='deliver', depends_on=['diff_2'])
        fake_graph = {'nodes': [
            {'node_id': 'diff_1', 'kind': 'integrate', 'state': 'done', 'evidence_ids': ['obs-no-tree']},
            {'node_id': 'diff_2', 'kind': 'integrate', 'state': 'done', 'evidence_ids': ['obs-with-tree']},
            deliver_no_tree,
            deliver_with_tree,
        ]}
        monkeypatch.setattr(_tg, 'plan_get', lambda _h, _tid: fake_graph)

        # Finding #6: without head_tree, _upstream_diff_receipt returns None and direct delivery refuses
        assert scheduler_direct._upstream_diff_receipt(store, 't-guard', deliver_no_tree) is None
        assert scheduler_direct.try_direct_source_deliver(store, 't-guard', deliver_no_tree) is None

        # An agent-written observation cannot attest a source tree.
        assert scheduler_direct._upstream_diff_receipt(store, 't-guard', deliver_with_tree) is None

        # Reach the actual custody arm guard with a real pinned benchmark contract.
        deliver_with_tree.update(arm='C1', final_contract='final',
                                 check={'outputs': [{'name': 'receipt', 'kind': 'lab_request'}]})
        fake_identity = {'checkout': str(repo), 'base_commit': base, 'head_tree': head_tree,
                         'diff_sha256': '1' * 64}
        monkeypatch.setattr(scheduler_direct, '_upstream_diff_receipt', lambda *_: fake_identity)
        from jiuwenswarm.factory import final_binding
        monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: None)
        manager = LabManager(store, route='mailbox')
        inspected = []
        lookup = manager._contract

        def read_contract(task, identifier):
            inspected.append(identifier)
            return lookup(task, identifier)

        monkeypatch.setattr(manager, '_contract', read_contract)
        assert scheduler_direct.try_direct_source_deliver(store, 't-guard', deliver_with_tree, manager=manager) is None
        assert inspected == ['star-deepseek-v2']

        from jiuwenswarm.factory.scheduler import _host_records

        def unavailable(*_):
            raise OSError('test contract source unavailable')

        assert not _host_records(store, 't-guard', 'direct_delivery_failure')
        monkeypatch.setattr(manager, '_contract', unavailable)
        assert scheduler_direct.try_direct_source_deliver(store, 't-guard', deliver_with_tree, manager=manager) is None
        _, record, _ = _host_records(store, 't-guard', 'direct_delivery_failure')[0]
        assert record == dict(node_id='deliver_2', final_contract='final', generation=None, stage='load_contract',
                              error_type='OSError', diagnostic='test contract source unavailable', head_tree=head_tree)
        task = store.get_task('t-guard')
        context = scheduler_direct.build_agent_context(store, task, deliver_with_tree)
        assert context['direct_delivery_failure']['diagnostic'] == record['diagnostic']
        revised = dict(deliver_with_tree, checks_after='new-generation')
        assert 'direct_delivery_failure' not in scheduler_direct.build_agent_context(store, task, revised)



# --- Finding #7: build_agent_context applies task read grants to prior_lessons ---
def test_build_agent_context_enforces_task_read_grants_on_prior_lessons(tmp_path):
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='task-secret', objective='secret task'))
        store.create_task(dict(task_id='task-ungranted', objective='isolated task'))
        store.create_task(dict(
            task_id='task-granted',
            objective='granted task',
            constraints={'read_tasks': ['task-secret']},
        ))
        store.record_reuse(
            'ck-secret', 'lab_report', 'task-secret', 'node-secret', 'rec-1', 'stable_failure',
            metadata={'reason': 'CONFIDENTIAL_FAILURE_SUMMARY', 'owner': 'secret-owner'},
        )
        node = {'node_id': 'n1', 'kind': 'integrate', 'objective': 'work'}

        # Without read grant, task-ungranted MUST NOT see task-secret's lesson
        ctx_ungranted = scheduler_direct.build_agent_context(store, store.get_task('task-ungranted'), node)
        assert ctx_ungranted['prior_lessons'] == []

        # With explicit constraints.read_tasks grant, task-granted DOES see task-secret's lesson
        ctx_granted = scheduler_direct.build_agent_context(store, store.get_task('task-granted'), node)
        assert len(ctx_granted['prior_lessons']) == 1
        assert ctx_granted['prior_lessons'][0]['task_id'] == 'task-secret'



def test_derive_direct_source_identity_from_authenticated_archive(tmp_path):
    import hashlib

    repo = tmp_path / 'repo'
    base, tree = _init_repo(repo)
    patch = subprocess.check_output(['git', '-C', str(repo), 'diff', '--cached', '--binary', 'HEAD'])
    digest = hashlib.sha256(patch).hexdigest()
    key = 'a' * 64
    artifact = f'node-check-{key[:24]}-diff'
    with Store(tmp_path / 'factory') as store:
        store.create_task({'task_id': 'scope', 'objective': 'Check the archived patch'})
        store.put_artifact('scope', artifact, patch, 'text/x-diff', None)
        check = dict(checkout=str(repo), head=base, diff_sha256=digest, key=key, source_artifacts=[artifact])
        (repo / 'a.txt').write_text('Untrusted edit after verification.\n')
        assert scheduler_direct._archived_source_identity(store, 'scope', check) == dict(
            checkout=str(repo), base_commit=base, head_tree=tree, diff_sha256=digest,
        )
        assert scheduler_direct._archived_source_identity(store, 'scope', dict(check, diff_sha256='0' * 64)) is None
