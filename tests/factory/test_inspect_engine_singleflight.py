"""Managed batches reuse the inspected data, never another task's verdict."""
import asyncio
from contextlib import ExitStack
from functools import lru_cache
import os
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import scheduler_direct
from jiuwenswarm.factory.store import Store


NODE = 'inspect_engine'


def test_inspect_identity_ignores_isolation_prefix_but_preserves_inputs_and_releases():
    def key(task_id, base='a', repo='engine', release='r1', profile='profile'):
        task = dict(task_id=task_id, operator_labels=dict(source_repository=repo),
                    source=dict(subpath=f'{task_id}/engine', pre_integration_commit=base * 40))
        binding = dict(inputs=dict(source=dict(source='task:source', digest=task_id),
                                   profile=dict(source='contract:cuda-op-profile', digest=profile)),
                       releases={'factory.engine_inspector': dict(release=release)})
        return scheduler_direct._inspect_key(task, binding)

    assert key('batch1') == key('batch2')
    for change in (dict(base='b'), dict(repo='other'), dict(release='r2'), dict(profile='new')):
        assert key('batch1') != key('batch2', **change)


@pytest.mark.parametrize('same_base', [False, True])
@pytest.mark.parametrize('cancel_first', [False, True])
def test_shared_store_out_of_order_exit_preserves_subscriptions(tmp_path, monkeypatch, same_base, cancel_first):
    checked, forwarded = [], []

    def accepted(host, task_id):
        checked.append(task_id)
        return 'a' * 64, dict(node_verdict='verdict', found=dict(evidence_ids=[])), []

    monkeypatch.setattr(scheduler_direct, '_accepted_map', accepted)

    async def exercise(host):
        wave = scheduler_direct.WaveInspections()
        observer = host.plan_committed = forwarded.append
        started = {key: asyncio.Event() for key in ('first', 'second')}
        finish = {key: asyncio.Event() for key in started}

        async def run(task_id):
            if task_id == 'first':
                host.plan_committed(task_id)  # release the lane before downstream work finishes
            started[task_id].set()
            await finish[task_id].wait()

        ctrl = SimpleNamespace(store=host, run=run)
        for task_id, base in [('first', 'a'), ('second', 'a' if same_base else 'b')]:
            host.create_task(dict(task_id=task_id, objective='inspect', source=dict(pre_integration_commit=base * 40)))
        first = asyncio.create_task(wave.run(ctrl, 'first'))
        await started['first'].wait()
        second = asyncio.create_task(wave.run(ctrl, 'second'))
        await started['second'].wait()
        if cancel_first:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        else:
            finish['first'].set()
            await first
        host.plan_committed('second')
        before_exit = list(checked)
        finish['second'].set()
        await second
        assert before_exit == checked == ['first', 'second']
        assert forwarded == ['first', 'second']
        assert host.plan_committed is observer

    with Store(tmp_path) as host:
        asyncio.run(asyncio.wait_for(exercise(host), 5))


@pytest.mark.parametrize('cancel', [False, True])
def test_lost_producer_releases_waiters_and_independent_commits(tmp_path, cancel):
    async def exercise():
        wave = scheduler_direct.WaveInspections()
        started, release = asyncio.Event(), asyncio.Event()
        calls = []

        async def run(task_id):
            calls.append(task_id)
            if task_id == 'first':
                started.set()
                await release.wait()
                raise RuntimeError('producer failed')
            return task_id

        with Store(tmp_path) as host:
            for key, base in [('first', 'a'), ('waiting', 'a'), ('other', 'b')]:
                host.create_task(dict(task_id=key, objective='inspect', source=dict(pre_integration_commit=base * 40)))
            ctrl = SimpleNamespace(store=host, run=run)
            first = asyncio.create_task(wave.run(ctrl, 'first'))
            await started.wait()
            waiting = asyncio.create_task(wave.run(ctrl, 'waiting'))
            await asyncio.sleep(0)
            assert await wave.run(ctrl, 'other') == 'other'
            assert calls == ['first', 'other']
            if cancel:
                first.cancel()
            release.set()
            with pytest.raises(asyncio.CancelledError if cancel else RuntimeError):
                await first
            assert await waiting == 'waiting'
            assert host.plan_committed is None

    asyncio.run(asyncio.wait_for(exercise(), 5))


def _inspection(store, folder, task_id, base):
    from jiuwenswarm.factory import node_contract, node_finalize, scheduler, taskgraph
    from test_node_contracts import write_contract
    from test_scheduler_runtime_v2 import graph_node, proposal

    inspect = proposal(NODE)
    inspect.update(inputs=[{'name': 'source', 'from': 'task:source'}],
                   outputs=[dict(name='engine_map', kind='evidence', criteria=['Name the pinned revision'])],
                   ccs=[dict(cc='factory.engine_inspector', outputs=['engine_map'], checker=dict(tools=[]))])
    delivery = dict(node_id='deliver', stage='preliminary', kind='deliver', objective='Deliver evidence',
                    predecessors=[NODE], hands_to='lab_manager', verifier=dict(review=True),
                    outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='factory.evidence', outputs=['request'], checker=dict(tools=[]))])
    folder.mkdir()
    contract = write_contract(folder, dict(format=node_contract.FORMAT, nodes=[inspect, delivery]))
    task = store.create_task(dict(task_id=task_id, objective='Inspect', contract_id=contract,
                                  source=dict(subpath=f'{task_id}/engine', pre_integration_commit=base)))
    taskgraph.seed_plan(store, task)
    store.advance_decision(task_id, 0, {'hypothesis': 'Inspect the pinned source'})
    final = node_finalize.draft_final(inspect)
    result = scheduler.finalize(store, task_id, NODE, final, 'Bind source inspection')
    assert result['admitted'], result
    scheduler.bind_dispatch(store, task_id, graph_node(store, task_id, NODE))


@pytest.mark.skipif(os.name == 'nt', reason='Factory NodeChecks uses fcntl')
def test_same_base_uses_one_inspection_and_distinct_task_local_verdicts(tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_check, scheduler, scheduler_actions
    from test_node_kit_fixtures import RoleReviewer, judge_candidate
    from test_scheduler_runtime_v2 import graph_node

    home = tmp_path / 'factory'
    monkeypatch.setenv('FACTORY_HOME', str(home))
    locate = lru_cache(None)(node_check.capsule_folder)
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: locate(cc, tuple(roots) if roots else None))
    monkeypatch.setattr(node_check, 'default_reviewer', RoleReviewer)
    start = node_check.NodeChecks.start

    def immediate(self, *args, **kwargs):
        return start(self, *args, **dict(kwargs, background=False))

    monkeypatch.setattr(node_check.NodeChecks, 'start', immediate)
    calls, verdicts = [], set()

    async def exercise():
        wave = scheduler_direct.WaveInspections()
        first_done = asyncio.Event()

        def threaded(task_id, node):
            # The parallel scheduler opens an independent connection in to_thread.
            with Store(home) as worker:
                return scheduler_direct.execute_direct_node(worker, task_id, node)

        async def run(store, task_id):
            base = store.get_task(task_id)['source']['pre_integration_commit']
            node = graph_node(store, task_id, NODE)
            for _ in range(4):
                if scheduler_actions.complete_verified_node(store, task_id):
                    break
                if task_id == 'batch1':
                    direct = await asyncio.to_thread(threaded, task_id, node)
                else:
                    direct = scheduler_direct.execute_direct_node(store, task_id, node)
                if direct:
                    continue
                calls.append(base)
                await asyncio.sleep(0)  # let every waiting batch contend before publication
                anchor = store.put_artifact(task_id, None, b'kernel anchor', 'text/plain', None)
                obs = store.append_observation(task_id, dict(
                    kind='engine_map', source_artifacts=[anchor['artifact_id']],
                    values=dict(node_id=NODE, revision=base, hypotheses=['use kernel anchor'])))
                judge_candidate(node_check.NodeChecks(store), task_id, NODE,
                                {'engine_map': {'refs': {'evidence_ids': [obs['obs_id']]}}})
            node = graph_node(store, task_id, NODE)
            accepted, failure = scheduler._accepted(store, task_id, node, 'engine_map')
            assert not failure, failure
            record = store.read(task_id, accepted['engine_map_hypotheses'][0]['record'])
            assert record['values']['revision'] == base
            assert store.artifact_bytes(task_id, record['source_artifacts'][0]) == b'kernel anchor'
            assert not store.get_task(task_id)['constraints'].get('read_tasks')
            if task_id in ('batch0', 'batch4'):
                assert not record['host_run']
            else:
                assert record['host_run']['lineage']['source_task_id'] == 'batch0'
                first_done.set()
            verdicts.add((task_id, accepted['node_verdict']))
            if task_id == 'batch0':
                await asyncio.wait_for(first_done.wait(), 90)  # release followers before downstream work finishes
            return base

        with ExitStack() as stack:
            jobs = []
            for index, base in enumerate(['a' * 40] * 4 + ['b' * 40]):
                task = f'batch{index}'
                store = stack.enter_context(Store(home))
                _inspection(store, tmp_path / task, task, base)
                ctrl = SimpleNamespace(store=store, run=lambda tid, s=store: run(s, tid))
                jobs.append(wave.run(ctrl, task))
            results = await asyncio.gather(*jobs)
            assert results == ['a' * 40] * 4 + ['b' * 40]

    asyncio.run(exercise())
    assert sorted(calls) == ['a' * 40, 'b' * 40]
    assert len(verdicts) == 5
