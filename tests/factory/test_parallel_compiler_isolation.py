"""Offline regression tests for parallel Intent / Planner batch isolation."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import threading

import pytest

from jiuwenswarm.factory import ai_planner as planner, intent_compiler as compiler


@pytest.mark.parametrize('failed', [False, True])
def test_doctor_coalesces_concurrent_cold_misses(tmp_path, monkeypatch, failed):
    cli = tmp_path / 'compiler' / 'intent_compile.py'
    cli.parent.mkdir()
    cli.touch()
    lookups = threading.Barrier(4, timeout=10)
    calls = []
    lock = compiler._DOCTOR_CACHE_LOCK

    class ObserveFirstLookups:
        """Hold the cold CLI result until all callers have checked the cache."""

        def __enter__(self):
            lock.acquire()

        def __exit__(self, *_):
            lock.release()
            if not getattr(seen, 'checked', False):
                seen.checked = True
                lookups.wait()

    def run(*args, **kwargs):
        calls.append('doctor')
        if failed:
            raise TimeoutError('test timeout')
        return subprocess.CompletedProcess(args, 0, 'READY', '')

    seen = threading.local()
    monkeypatch.setattr(compiler, '_run_cli', run)
    with monkeypatch.context() as patch, ThreadPoolExecutor(max_workers=4) as pool:
        patch.setattr(compiler, '_DOCTOR_CACHE_LOCK', ObserveFirstLookups())
        futures = [pool.submit(compiler.doctor, ontology_dir=tmp_path) for _ in range(4)]
        if failed:
            for future in futures:
                with pytest.raises(TimeoutError, match='test timeout'):
                    future.result(timeout=15)
        else:
            results = [f.result(timeout=15) for f in futures]
            assert all(result['ready'] for result in results)
            assert len(set(map(id, results))) == 4
    assert len(calls) == 1
    expected = 2 if failed else 1
    failed = False
    assert compiler.doctor(ontology_dir=tmp_path)['ready']
    assert len(calls) == expected


def test_doctor_inflight_clear_does_not_replace_fresh_result(tmp_path, monkeypatch):
    cli = tmp_path / 'compiler' / 'intent_compile.py'
    cli.parent.mkdir()
    cli.touch()
    started, release = threading.Event(), threading.Event()

    def run(*args, **kwargs):
        if not started.is_set():
            started.set()
            assert release.wait(10)
            return subprocess.CompletedProcess(args, 1, 'OLD', '')
        return subprocess.CompletedProcess(args, 0, 'READY', '')

    monkeypatch.setattr(compiler, '_run_cli', run)
    with ThreadPoolExecutor(max_workers=2) as pool:
        old = pool.submit(compiler.doctor, ontology_dir=tmp_path)
        try:
            assert started.wait(10)
            other = pool.submit(compiler.doctor, ontology_dir=tmp_path, target='other')
            assert other.result(timeout=5)['ready']
            compiler.clear_doctor_cache()
            fresh = pool.submit(compiler.doctor, ontology_dir=tmp_path)
            assert fresh.result(timeout=5)['ready']
        finally:
            release.set()
        assert not old.result()['ready']
    assert compiler.doctor(ontology_dir=tmp_path)['ready']


@pytest.fixture
def contract(monkeypatch):
    monkeypatch.delenv('FACTORY_PLANNER_RELEASES', raising=False)
    monkeypatch.setattr(planner.tla_check, 'tools', lambda: ('unused', planner.tla_check.SPEC))
    return planner.req.load(Path(planner.__file__).parent / 'requirements' / 'star-deepseek-v2.contract.yaml')


@pytest.mark.asyncio
@pytest.mark.parametrize('resuming', [False, True])
async def test_cancel_during_capability_request(contract, tmp_path, monkeypatch, resuming):
    original = planner.plan_select.context
    started = asyncio.Event()

    def missing(*args, **kwargs):
        selection = original(*args, **kwargs)
        selection['missing_capabilities'] = [dict(part='example')]
        return selection

    async def request(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(planner.plan_select, 'context', missing)
    if resuming:
        status = await planner.synthesize(contract, tmp_path, request_cc=lambda *_: {'status': 'pending'})
        assert status['state'] == 'awaiting_cc'
        job = planner.resume(tmp_path, request_cc=request)
    else:
        job = planner.synthesize(contract, tmp_path, request_cc=request)
    task = asyncio.create_task(job)
    try:
        await asyncio.wait_for(started.wait(), 10)
    finally:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    status = planner.PlanningRun.load(tmp_path).status
    assert status['state'] == 'interrupted' and status['phase'] is None
    record = json.loads((tmp_path / 'plan-record.json').read_text())
    assert len(record['cc_requests']) == (2 if resuming else 1)
    assert (await planner.resume(tmp_path))['state'] == 'awaiting_cc'


@pytest.mark.asyncio
async def test_planner_cancellation_drains_evaluator(contract, tmp_path, monkeypatch):
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    release, finished = threading.Event(), threading.Event()

    async def model(*_):
        return {'text': json.dumps({'format': planner.plan_ir.FORMAT})}

    def blocked(*args, **kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(10)
        finished.set()
        return 'ir', ['done'], [], None, None

    monkeypatch.setattr(planner, 'evaluate', blocked)
    batch = asyncio.create_task(planner.synthesize(contract, tmp_path, invoke=model))
    try:
        await asyncio.wait_for(started.wait(), 10)
        for _ in range(2):
            batch.cancel()
            await asyncio.sleep(0)
            assert not batch.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await batch
    assert finished.is_set()
    assert planner.PlanningRun.load(tmp_path).status['state'] == 'interrupted'
    assert not (tmp_path / 'graph.json').exists()


@pytest.mark.asyncio
async def test_cancelled_resume_keeps_parked_plan_recoverable(contract, tmp_path, monkeypatch):
    original = planner.plan_select.context
    blockers = [{'cc': 'example'}]

    def context(*args, **kwargs):
        result = original(*args, **kwargs)
        if kwargs.get('cc_lifecycle'):
            result['lifecycle_offers'] = {'example': 'active'}
        else:
            result['lifecycle_blockers'] = blockers
        return result

    async def cancelled(*_):
        raise asyncio.CancelledError

    monkeypatch.setattr(planner.plan_select, 'context', context)
    result = await planner.synthesize(contract, tmp_path, invoke=cancelled)
    assert result['state'] == 'awaiting_lifecycle'
    for _ in range(2):
        with pytest.raises(asyncio.CancelledError):
            await planner.resume(tmp_path, cc_lifecycle={'capsules': {}}, invoke=cancelled)
        status = planner.PlanningRun.load(tmp_path).status
        assert status['state'] == 'awaiting_lifecycle' and status['lifecycle_blockers'] == blockers
