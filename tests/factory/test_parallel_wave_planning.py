"""Offline concurrency and replay checks at the managed wave's dispatch boundary."""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip('fcntl', reason='The Bluezone worker uses POSIX file locks')

from jiuwenswarm.factory import (  # noqa: E402
    agent_runtime, ai_planner, controller, gui_wave_executor as wave, intent_compiler,
    profile_gaps, scheduler_handoff,
)


@pytest.mark.parametrize('raw,limit', [(None, 4), ('', 4), ('0', 4), ('-3', 4), ('nan', 4), ('2.5', 4),
                                        (' 1 ', 1), ('2', 2), ('8', 8)])
def test_planning_limit(monkeypatch, raw, limit):
    if raw is None:
        monkeypatch.delenv('FACTORY_BRIDGE_CONCURRENCY', raising=False)
    else:
        monkeypatch.setenv('FACTORY_BRIDGE_CONCURRENCY', raw)
    assert wave._planning_concurrency() == limit


@pytest.mark.parametrize('limit', [1, 2, 4])
def test_slots_bound_the_entire_batch_and_preserve_order(limit):
    async def exercise():
        active = peak = 0
        barrier = asyncio.Barrier(limit)

        async def plan(index):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await barrier.wait()
            await asyncio.sleep(0)
            active -= 1
            return index

        slots = asyncio.Semaphore(limit)
        result = await wave._plan_group(plan, [(i,) for i in range(8)], slots)
        assert result == list(range(8)) and peak == limit and not active
        assert not slots.locked()

    asyncio.run(asyncio.wait_for(exercise(), 5))


@pytest.fixture
def managed(tmp_path, monkeypatch):
    campaign = 'crun-0123456789ab'
    folder = tmp_path / wave.wave_id(campaign, 1)
    folder.mkdir()
    spec = dict(campaign_id=campaign, target_profile=wave.BLUEZONE, prompt='Reduce decode latency on Bluezone',
                dimension_shape='4x4x4', deliveries_per_run=16)
    profile = tmp_path / 'profile.json'
    profile.write_text(json.dumps({'top_ops': [{'op': 'MUL_MAT', 'shape': [1536, 1, 1, 1], 'gpu_us_per_token': 12}]}))
    monkeypatch.setenv('FACTORY_BLUEZONE_ENGINE_REVISION', '1' * 40)
    monkeypatch.delenv('FACTORY_BRIDGE_CONCURRENCY', raising=False)
    monkeypatch.delenv('FACTORY_CAMPAIGN_PROFILE_GAPS', raising=False)
    monkeypatch.setenv('FACTORY_SOURCE_MIRROR_DIR', str(tmp_path / 'no-mirror'))
    monkeypatch.setattr(agent_runtime, 'runtime_problems', lambda *a, **kw: [])
    monkeypatch.setattr(wave.tla_check, 'preflight', lambda env: None)
    monkeypatch.setattr(wave.tla_check, 'MAX_PARALLEL', 4)
    monkeypatch.setattr(wave.reviewer_preflight, 'preflight', lambda: None)
    monkeypatch.setattr(wave, '_inputs', lambda root, **kw: {'profile': profile})
    monkeypatch.setattr(wave, '_gpu_ids', lambda: ['left', 'right'])
    monkeypatch.setattr(wave, 'check_isolation', lambda: None)
    monkeypatch.setattr(wave, 'gpu_locks', lambda _: nullcontext())

    template = (Path(__file__).with_name('fixtures') / 'bluezone-stock-contract.yaml').read_bytes()
    compiled, dispatch = [], []

    async def compile_batch(request, directory, **kwargs):
        batch_id = request['task_id']
        compiled.append((batch_id, directory.name, kwargs['delivery_count']))
        directory.mkdir()
        data = template.replace(b'gui-wave-crun-0123456789ab-iter1-batch1', batch_id.encode())
        (directory / 'contract.yaml').write_bytes(data)
        return {'state': 'succeeded'}

    monkeypatch.setattr(intent_compiler, 'compile_intent', compile_batch)

    def admit(graph, home, *, source_intent_id, task_id, **kwargs):
        batch_id = task_id.split('-plan-')[0]
        assert wave.read_object(graph) == {'batch': batch_id, 'intent': source_intent_id}
        dispatch.append(int(batch_id.rsplit('batch', 1)[1]))
        return dict(task_id=task_id, run_id=task_id)

    # No Lab work. The simulated Scheduler returns no candidates after
    # recording the order of every planned handoff.
    monkeypatch.setattr(scheduler_handoff, 'ingest_graph_for_scheduler', admit)
    monkeypatch.setattr(profile_gaps, 'offer_releases', lambda *a: None)
    monkeypatch.setattr(profile_gaps, 'route_campaign_profiles', lambda *a: None)
    monkeypatch.setattr(wave, '_delivery_sources', lambda *a, **kw: [])

    class StubController:
        def __init__(self, *args, **kwargs):
            task = dict(source={'pre_integration_commit': '1' * 40}, allowed_effects=[])
            self.store = SimpleNamespace(get_task=lambda _: task, close=lambda: None, append_observation=lambda *args: None)

        async def run(self, task_id):
            return {'outcome': 'partial'}

    monkeypatch.setattr(controller, 'Controller', StubController)
    return SimpleNamespace(spec=spec, folder=folder, compiled=compiled, dispatch=dispatch, compile=compile_batch)


def _emit_plan(doc, directory, *, raw_contract_yaml, intent_run_id, state='succeeded', **kwargs):
    batch = doc['contract']['id']
    directory.mkdir()
    (directory / 'task_input.yaml').write_bytes(raw_contract_yaml)
    wave.write_json(directory / 'graph.json', dict(batch=batch, intent=intent_run_id))
    wave.write_json(directory / 'plan-record.json', {})
    wave.write_json(directory / 'selection.json', {'lifecycle_offers': {'lane': batch}})
    status = dict(state=state, intent_run_id=intent_run_id)
    if state == 'awaiting_lifecycle':
        status['lifecycle_blockers'] = ['waiting']
    elif state == 'failed':
        status.update(round=1, rounds=1, last_problems=['timeout'])
        wave.write_json(directory / 'rounds/1/result.json', dict(
            layer='tla', problems=['timeout'], verification=dict(passed=False, runs=[dict(passed=False, error='timeout')])))
    wave.write_json(directory / 'status.json', status)
    return status


def _run(managed):
    return asyncio.run(asyncio.wait_for(wave.execute_wave(managed.spec, managed.folder), 20))


@pytest.mark.parametrize('width', [None, 0, -1, '4', 2.5, True, False])
def test_invalid_retained_planning_width_falls_back_to_serial(managed, monkeypatch, width):
    from jiuwenswarm.factory.store import Store

    spec = dict(managed.spec, iteration=1)
    with Store(wave._campaign_home(managed.folder, spec)) as host:
        wave._campaign_record(host, spec, 'cc_wave_batches', f'cc-wave-batches:{managed.folder.name}',
                              dict(width=4, planning_width=width))

    original = wave._plan_group

    async def serial(plan, attempts, slots):
        assert len(attempts) == 1
        return await original(plan, attempts, slots)

    async def synthesize(doc, directory, **kwargs):
        return _emit_plan(doc, directory, **kwargs)

    monkeypatch.setattr(wave, '_plan_group', serial)
    monkeypatch.setattr(ai_planner, 'synthesize', synthesize)
    with pytest.raises(RuntimeError, match='No usable candidates'):
        _run(managed)
    assert managed.dispatch == [1, 2, 3, 4]


def test_four_compilers_and_four_planners_overlap_without_cross_writes(managed, monkeypatch):
    compiling, planning = asyncio.Barrier(4), asyncio.Barrier(4)
    lifecycles, events = [], []
    release = [asyncio.Event() for _ in range(4)]
    release[-1].set()

    async def compile_together(*args, **kwargs):
        await compiling.wait()
        return await managed.compile(*args, **kwargs)

    async def reverse_order(doc, directory, *, cc_lifecycle, **kwargs):
        i = int(doc['contract']['id'].rsplit('batch', 1)[1]) - 1
        lifecycles.append(cc_lifecycle)
        assert not cc_lifecycle['lane_offers']
        cc_lifecycle['lane_offers'][i] = 1
        await planning.wait()
        await release[i].wait()
        events.append(i)
        if i:
            release[i - 1].set()
        return _emit_plan(doc, directory, **kwargs)

    monkeypatch.setattr(intent_compiler, 'compile_intent', compile_together)
    monkeypatch.setattr(ai_planner, 'synthesize', reverse_order)
    with pytest.raises(RuntimeError, match='No usable candidates'):
        _run(managed)
    assert events == [3, 2, 1, 0] and managed.dispatch == [1, 2, 3, 4]
    assert len({id(item) for item in lifecycles}) == len({i for _, i, _ in managed.compiled}) == 4
    assert len(list(managed.folder.glob('plan-*/graph.json'))) == 4
    assert wave._lane_offer_history(managed.folder, dict(managed.spec, iteration=1)) == {
        batch: 1 for batch, _, _ in managed.compiled}


def test_retry_splits_and_parked_siblings_resume_in_original_order(managed, monkeypatch):
    async def synthesize(doc, directory, **kwargs):
        n = int(doc['contract']['id'].rsplit('batch', 1)[1])
        return _emit_plan(doc, directory, state={1: 'failed', 3: 'awaiting_lifecycle'}.get(n, 'succeeded'), **kwargs)

    async def resume(directory, **kwargs):
        status = wave.read_object(directory / 'status.json')
        status['state'] = 'succeeded'
        wave.write_json(directory / 'status.json', status)
        return status

    monkeypatch.setattr(ai_planner, 'synthesize', synthesize)
    monkeypatch.setattr(ai_planner, 'resume', resume)
    assert _run(managed)['status'] == 'awaiting_lifecycle'
    assert not managed.dispatch and len(managed.compiled) == 4
    monkeypatch.setenv('FACTORY_BRIDGE_CONCURRENCY', '1')
    with pytest.raises(RuntimeError, match='No usable candidates'):
        _run(managed)
    assert [n for _, _, n in managed.compiled] == [4, 4, 4, 4, 2, 2]
    assert managed.dispatch == [5, 6, 2, 3, 4]
    failures = wave.read_object(managed.folder / 'batch-failures.json')['failures']
    assert [f['reason'] for f in failures] == ['tlc_timeout'] + ['partial'] * 5
    assert all(f['retry_of'].endswith('batch1') for f in failures[1:3])


@pytest.mark.parametrize('stop', ['error', 'cancel', 'cancel_wave'])
def test_cancel_or_failure_drains_siblings_and_inflight_workers(managed, monkeypatch, stop):
    async def exercise():
        started = asyncio.Barrier(5)
        drains, cancelled = [], []

        async def blocked(request, directory, *, cancel_event, _on_worker_future, **kwargs):
            done = asyncio.get_running_loop().create_future()
            _on_worker_future(done)
            drains.append(done)
            try:
                await started.wait()
                if request['task_id'].endswith('batch3') and stop != 'cancel_wave':
                    done.set_result(None)
                    if stop == 'error':
                        raise RuntimeError('fixture model offline')
                    raise asyncio.CancelledError()
                await asyncio.Event().wait()
            finally:
                cancelled.append(cancel_event)

        monkeypatch.setattr(intent_compiler, 'compile_intent', blocked)
        job = asyncio.create_task(wave.execute_wave(managed.spec, managed.folder))
        try:
            await started.wait()
            if stop == 'cancel_wave':
                job.cancel()
            while len(cancelled) < 4:
                await asyncio.sleep(0)
            if stop == 'cancel_wave':
                job.cancel()
                await asyncio.sleep(0)
            assert not job.done()
            assert sum(flag.is_set() for flag in cancelled) == (3 if stop == 'error' else 4)
        finally:
            # A test timeout must not leave fake worker futures pending at loop shutdown.
            for done in drains:
                if not done.done():
                    done.set_result(None)
        with pytest.raises(RuntimeError if stop == 'error' else asyncio.CancelledError):
            await job
        assert not managed.dispatch
        assert not any(t.get_name().startswith('plan-batch-') for t in asyncio.all_tasks())

    asyncio.run(asyncio.wait_for(exercise(), 10))
