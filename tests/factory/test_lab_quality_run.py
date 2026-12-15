"""Exercise the real Manager, release admission, Mailbox and Store with a deterministic scorer."""
import hashlib
import json
from pathlib import Path

import pytest

from benchmarks.ifbench import quality_native
from jiuwenswarm.factory import lab_quality_run, release
from jiuwenswarm.factory.engineering_report import _read_wave
from jiuwenswarm.factory.lab_packaging import WAVE_COMPARISON_EXTENSION
from jiuwenswarm.factory.lab_quality_report import retained_quality_passes
from jiuwenswarm.factory.lab_screening import QUALITY
from jiuwenswarm.factory.lab_screening_wave import LabScreenings
from jiuwenswarm.factory.store import Store
from tests.factory.test_bluezone_e2e_handoff_239 import campaign, report


GPU = 'GPU-12345678-abcd-abcd-abcd-1234567890ab'


def _fixture(tmp_path, monkeypatch, trait='D:D5.kv', *, loss=False):
    manager, plan = campaign(tmp_path, count=1)
    manager.factory_home = tmp_path / 'store'
    manifest = plan['handoff_manifest']
    selection = plan['deliveries'][0]
    for row in manifest['screening_plan']['tier1_main_effects']:
        if row['choices'] == selection['choices']:
            row.update(cdr_traits=[trait], gate_policy=QUALITY)
    manifest.pop('manifest_sha256')
    manifest['manifest_sha256'] = release.digest_of(manifest)
    binary = tmp_path / 'llama-server'
    binary.write_bytes(b'fixture binary')
    binary.chmod(0o700)
    digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    profile = dict(gpu_uuid=GPU, cuda_root=str(tmp_path), choices=selection['choices'], perplexity_max_ratio=1.05,
                   corpus=str(tmp_path / 'corpus.txt'))
    Path(profile['corpus']).write_text('Independent corpus')
    for role in ('candidate', 'reference'):
        model = tmp_path / (role + '.gguf')
        model.write_bytes(role.encode())
        launch = dict(argv=['--ctx-size', '9216'], env={'LLAMA_ENABLE_KERNEL': '1'} if role == 'candidate' else {},
                      mounts=[dict(role='pack', target='/pack', readonly=True)])
        profile[role] = dict(candidate_id='choice0' if role == 'candidate' else 'stock-q8',
                             engine_sha256=digest(binary), server=str(binary), model=str(model),
                             model_sha256=digest(model), launch=launch, libraries={},
                             perplexity=str(binary), perplexity_sha256=digest(binary))
    for stage, rid in selection['requests'].items():
        record = manager.deliveries[rid]
        record['assembly_receipt']['executable']['sha256'] = digest(binary)
        if stage != 'stage1':
            record['extensions'][WAVE_COMPARISON_EXTENSION]['gate_policy'] = QUALITY
        if stage == 'stage2b':
            doc = record['release']['document']
            doc['engine'] = dict(executable=dict(sha256=digest(binary)))
            doc['launch']['arms']['candidate'] = profile['candidate']['launch']
            doc['pack']['members'] = [dict(sha256=profile['candidate']['model_sha256'])]
            record['release']['digest'] = release.digest_of(doc)
        record['contract']['sha256'] = release.digest_of(record['contract']['document'])
        result = report(stage, memory=2**30)
        if stage == 'stage1':
            result['evidence']['gate_policy'] = QUALITY
            result['evidence']['checks'].pop('greedy_token_parity')
        else:
            for arm in result['evidence']['execution']['compiled_tests'][stage]['arms'].values():
                arm['native_gpu']['device_uuid'] = GPU
                arm['libraries_sha256'] = release.digest_of({})
        manager.reports[rid] = result
    path = tmp_path / 'quality.json'
    path.write_text(json.dumps(profile))
    manager.config = {'held_out_quality': {'choice0': str(path)}}
    (tmp_path / (GPU + '.lock')).touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    pins = dict(dataset_sha256='1' * 64, scorer_sha256='2' * 64, corpus_sha256='3' * 64)
    cases = [dict(id=f'case-{i}', correct=i % 2 == 0) for i in range(400)]
    tool = dict(libraries={}, perplexity_sha256=digest(binary))
    protocol = dict(version='gsm8k-ppl/2', candidate=tool, reference=tool, context=102, chunks=2, batch=102,
                    gpu_uuid=GPU)
    panel = dict(pins, protocol=protocol, case_ids=[row['id'] for row in cases], corpus_token_count=100)
    monkeypatch.setattr(quality_native, 'panel', lambda cfg: (panel, []))
    calls = []

    def measure(settings, arm, model, identity, directory, deadline):
        calls.append(arm['candidate_id'])
        assert digest(model) == identity['model_sha256']
        files = {}
        for name in ('samples.jsonl', 'server.log', 'perplexity.log'):
            (directory / name).write_text(name)
            files[name] = digest(directory / name)
        value = 6 if loss and arm == settings['candidate'] else 5
        trace = {'@executable': digest(binary)}
        return dict(pins, cases=cases, identity=identity, files=files, gpu_uuid=GPU,
                    protocol_sha256=release.digest_of(protocol), runtime=dict(server=trace, perplexity=trace),
                    perplexity=dict(value=value, token_count=100))

    monkeypatch.setattr(quality_native, 'measure', measure)
    return manager, plan, calls


def _advance(tmp_path, manager, plan):
    screenings = LabScreenings(manager, tmp_path / 'campaigns')
    state = screenings.register(plan)
    for _ in range(3):
        screenings.tick()
    return screenings, state['screening_id']


@pytest.mark.parametrize(('trait', 'loss'), [('D1', False), ('D:D5.kv', True), ('D8.history', False)])
def test_auto_dispatch_only_after_stage2b_and_replay_qualified_evidence(tmp_path, monkeypatch, trait, loss):
    manager, plan, calls = _fixture(tmp_path, monkeypatch, trait, loss=loss)
    screenings, sid = _advance(tmp_path, manager, plan)
    assert not calls
    screenings.tick()
    job, = screenings._quality_jobs.values()
    job.result(timeout=20)
    screenings.tick()
    assert calls == ['stock-q8', 'choice0']
    state = screenings.get(sid)
    assert state['state'] == 'completed'
    candidate, = state['candidates'].values()
    assert candidate['stages']['stage2b']['status'] == 'passed'
    assert candidate['quality_gate'] == ('fail' if loss else 'pass')
    row, = _read_wave(screenings.directory / sid, set()).candidates
    assert row.eligible == (not loss)
    assert row.quality == ('Fail' if loss else 'Pass', '+0.00 pp', '1.200×' if loss else '1.000×')
    assert row.vram == 1024 and row.decode == 120
    assert lab_quality_run.run_screening(manager, sid, candidate)['quality_gate'] == candidate['quality_gate']
    assert calls == ['stock-q8', 'choice0']
    with Store.open_readonly(manager.factory_home) as store:
        task = candidate['quality_task_id']
        request = candidate['candidate_request_id']

        def passes():
            return retained_quality_passes(store, task, candidate['quality_evidence_id'],
                                           candidate_id='choice0', choices=candidate['choices'],
                                           candidate_identity=candidate['quality_identity'])

        assert passes() == (not loss)
        collected = store.read(task, request + ':report')
        log_id, = (key for key in collected['source_artifacts'] if key.endswith(':samples.jsonl'))
        path = manager.factory_home / store.read_artifact(task, log_id)['location']
        path.write_bytes(b'altered')
        assert not passes()


@pytest.mark.parametrize('condition', ['missing', 'changed', 'wrong_build', 'overlap'])
def test_no_promotion_on_missing_or_changed_operator_plan(tmp_path, monkeypatch, condition):
    manager, plan, calls = _fixture(tmp_path, monkeypatch)
    path = Path(manager.config['held_out_quality']['choice0'])
    profile = json.loads(path.read_bytes())
    if condition == 'missing':
        manager.config.clear()
    if condition == 'wrong_build':
        profile['candidate']['engine_sha256'] = '0' * 64
        path.write_text(json.dumps(profile))
        with pytest.raises(ValueError, match='differs from the Stage 2B'):
            _advance(tmp_path, manager, plan)
        return
    if condition == 'overlap':
        Path(profile['corpus']).write_text('held-out probe extended')
        with pytest.raises(ValueError, match='overlaps'):
            _advance(tmp_path, manager, plan)
        return
    screenings, sid = _advance(tmp_path, manager, plan)
    profile['perplexity_max_ratio'] = 9
    path.write_text(json.dumps(profile))
    screenings.tick()
    if condition == 'changed':
        job, = screenings._quality_jobs.values()
        with pytest.raises(ValueError, match='profile changed'):
            job.result(timeout=10)
        screenings.tick()
    assert not calls
    row, = _read_wave(screenings.directory / sid, set()).candidates
    assert not row.eligible and row.quality[0] == 'Inconclusive'


def test_scorer_timeout_is_a_failed_attempt_with_diagnostics(tmp_path, monkeypatch):
    manager, plan, calls = _fixture(tmp_path, monkeypatch)
    screenings, sid = _advance(tmp_path, manager, plan)
    measure = quality_native.measure

    def timeout(settings, arm, model, identity, directory, deadline):
        if arm == settings['candidate']:
            (directory / 'server.log').write_text('timed out')
            (directory / 'samples.jsonl').write_text('partial')
            raise TimeoutError()
        return measure(settings, arm, model, identity, directory, deadline)

    monkeypatch.setattr(quality_native, 'measure', timeout)
    screenings.tick()
    job, = screenings._quality_jobs.values()
    with pytest.raises(TimeoutError):
        job.result(timeout=20)
    screenings.tick()
    candidate, = screenings.get(sid)['candidates'].values()
    assert candidate['quality_gate'] == 'inconclusive'
    files = list(manager.factory_home.glob('quality-runs/*/failed-*/server.log'))
    assert len(files) == 1 and files[0].read_text() == 'timed out'
    assert files[0].with_name('samples.jsonl').read_text() == 'partial'
    failed = files[0].parent.name.removeprefix('failed-')
    mailbox = lab_quality_run.Mailbox(manager.factory_home / 'quality-mailbox')
    assert mailbox.thread(failed)['state'] == 'failed'
    monkeypatch.setattr(quality_native, 'measure', measure)
    result = lab_quality_run.run_screening(manager, sid, candidate)
    assert result['quality_gate'] == 'pass' and result['candidate_request_id'] != failed
    assert calls == ['stock-q8', 'choice0']
    assert lab_quality_run.run_screening(manager, sid, candidate) == result
    assert calls == ['stock-q8', 'choice0']


def test_shutdown_cancels_queued_quality_and_restarts(tmp_path, monkeypatch):
    import threading
    manager, plan, calls = _fixture(tmp_path, monkeypatch)
    screenings, sid = _advance(tmp_path, manager, plan)
    busy = threading.Event()
    work = screenings._quality_workers.submit(busy.wait, 3)
    try:
        screenings.tick()
        job, = screenings._quality_jobs.values()
        screenings.close()
        assert job.cancelled() and not calls
    finally:
        busy.set()
        work.result()
    resumed = LabScreenings(manager, screenings.directory)
    resumed.tick()
    job, = resumed._quality_jobs.values()
    job.result(timeout=20)
    resumed.tick()
    resumed.close()
    assert calls == ['stock-q8', 'choice0']


@pytest.mark.parametrize('change', ['missing_stage_library', 'other_stage_library', 'missing_trace',
                                    'wrong_tool', 'wrong_loaded_library'])
def test_quality_rejects_another_runtime(tmp_path, monkeypatch, change):
    manager, plan, calls = _fixture(tmp_path, monkeypatch)
    if change.endswith('stage_library'):
        rid = plan['deliveries'][0]['requests']['stage2b']
        arms = manager.reports[rid]['evidence']['execution']['compiled_tests']['stage2b']['arms']
        for arm in arms.values():
            arm['libraries_sha256'] = None if change.startswith('missing') else '6' * 64
    measure = quality_native.measure

    def altered(settings, arm, model, identity, directory, deadline):
        output = measure(settings, arm, model, identity, directory, deadline)
        if change == 'missing_trace':
            del output['runtime']['server']
        elif change == 'wrong_loaded_library':
            output['runtime']['server']['libllama.so'] = '9' * 64
        elif change == 'wrong_tool':
            output['runtime']['perplexity'] = {'@executable': 'a' * 64}
        return output

    monkeypatch.setattr(quality_native, 'measure', altered)
    screenings, sid = _advance(tmp_path, manager, plan)
    screenings.tick()
    job, = screenings._quality_jobs.values()
    with pytest.raises(ValueError):
        job.result(timeout=20)
    screenings.tick()
    screenings.close()
    row, = screenings.get(sid)['candidates'].values()
    assert row['quality_gate'] == 'inconclusive' and 'quality_evidence_id' not in row
    if change.endswith('stage_library'):
        assert not calls


def test_arm_isolated_from_reference_loader_paths(tmp_path, monkeypatch):
    from jiuwenswarm.factory.bluezone_runtime import library_manifest

    app, cuda = tmp_path / 'candidate', tmp_path / 'cuda'
    app.mkdir()
    (cuda / 'lib64').mkdir(parents=True)
    for name in ('llama-server', 'llama-perplexity', 'libllama.so'):
        (app / name).write_bytes(name.encode())
    arm = dict(server=str(app / 'llama-server'), perplexity=str(app / 'llama-perplexity'),
               launch={'env': {}}, libraries=library_manifest(app / 'llama-server'))
    settings = dict(gpu_uuid=GPU, cuda_root=str(cuda))
    for key in ('LD_LIBRARY_PATH', 'LD_PRELOAD', 'LD_AUDIT'):
        monkeypatch.setenv(key, '/reference')
    env = quality_native._environment(settings, arm)
    assert env['LD_LIBRARY_PATH'].split(':') == [str(cuda / 'lib64'), str(app)]
    assert 'LD_PRELOAD' not in env and 'LD_AUDIT' not in env
    (app / 'libllama.so').write_bytes(b'reference')
    with pytest.raises(ValueError, match='manifest'):
        quality_native._environment(settings, arm)


def test_gpu_lease_survives_manager_death_until_native_exit(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    import time
    from jiuwenswarm.factory.gui_wave_isolation import gpu_locks

    if sys.platform != 'linux':
        pytest.skip('Linux GPU lease')
    (tmp_path / (GPU + '.lock')).touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    ready = tmp_path / 'ready'
    done = tmp_path / 'done'
    # Simulate a native child which remains alive even after losing its parent.
    child = """import ctypes, pathlib, sys, time
ctypes.CDLL(None).prctl(1, 0, 0, 0, 0)
pathlib.Path(sys.argv[1]).touch()
for _ in range(300):
    if pathlib.Path(sys.argv[2]).exists():
        break
    time.sleep(.02)
"""
    manager = """import os, sys, time
from benchmarks.ifbench.quality_native import _child
from jiuwenswarm.factory.gui_wave_isolation import gpu_locks
with gpu_locks([sys.argv[1]]) as fds, open(os.devnull, 'w') as log:
    with _child([sys.executable, '-c', *sys.argv[2:]], dict(os.environ), log, dict(_leases=fds)):
        time.sleep(30)
"""
    proc = subprocess.Popen([sys.executable, '-c', manager, GPU, child, str(ready), str(done)])
    try:
        for _ in range(300):
            if ready.exists() or proc.poll() is not None:
                break
            time.sleep(.02)
        assert ready.exists()
        proc.kill()
        proc.wait(timeout=5)
        with pytest.raises(RuntimeError, match='already reserved'), gpu_locks([GPU]):
            pytest.fail('GPU released before the orphaned native process stopped')
    finally:
        done.touch()
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    for _ in range(100):
        try:
            with gpu_locks([GPU]):
                return
        except RuntimeError:
            time.sleep(.02)
    pytest.fail('GPU not released after native exit')
