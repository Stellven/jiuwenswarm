"""Exercise the real Manager, release admission, Mailbox and Store with a deterministic scorer."""
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks.ifbench import quality_native
from jiuwenswarm.factory import bluezone_runtime, lab_quality_run, release
from jiuwenswarm.lab_agent import gsm8k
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
    profile.update(dataset='test.jsonl', indices=list(range(400)), max_tokens=32, context=102, chunks=2,
                   corpus_sha256=digest(Path(profile['corpus'])))
    for role in ('candidate', 'reference'):
        model = tmp_path / (role + '.gguf')
        model.write_bytes(role.encode())
        argv = ['-m', '{pack}/candidate.gguf', '-np', '1'] if role == 'candidate' else []
        launch = dict(argv=argv + ['--ctx-size', '9216'],
                      env={'LLAMA_ENABLE_KERNEL': '1'} if role == 'candidate' else {},
                      mounts=[dict(role='pack', target='/pack', readonly=True)])
        profile[role] = dict(candidate_id='choice0' if role == 'candidate' else 'stock-q8',
                             engine_sha256=digest(binary), server=str(binary), model=str(model),
                             model_sha256=digest(model), launch=launch, libraries={},
                             perplexity=str(binary), perplexity_sha256=digest(binary))
    for stage, rid in selection['requests'].items():
        record = manager.deliveries[rid]
        record['assembly_receipt']['executable']['sha256'] = digest(binary)
        record['arm']['args'] = profile['candidate']['launch']['argv']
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
    calls = []

    def selected(dataset, indices):
        return [dict(question=f'What is {i} modulo two?', answer=f'#### {i % 2}') for i in indices]

    @contextmanager
    def server(binary, model, argv, env, log, deadline, settings, observe):
        calls.append(env['candidate_id'])
        assert argv == (['-np', '1'] if env['candidate_id'] == 'choice0' else []) + ['--ctx-size', '9216']
        command = quality_native._server_command(binary, model, argv, 12345)
        assert command.count('-m') == 1 and command[2] == str(model)
        log.write_text(json.dumps(command) + '\n' + json.dumps(dict(pid=1, gpu_uuid=GPU)) + '\n')
        observe(SimpleNamespace(pid=1), 'server')
        yield lambda payload: dict(content='#### 0', tokens_predicted=3, tokens_evaluated=12, truncated=False)

    @contextmanager
    def child(command, env, stream, settings):
        value = 6 if loss and env['candidate_id'] == 'choice0' else 5
        print('perplexity: calculating perplexity over 2 chunks, n_ctx=102, batch_size=102, n_seq=1', file=stream)
        print(f'Final estimate: PPL = {value} +/- 0.1', file=stream)
        yield SimpleNamespace(pid=2, poll=iter([None, 0]).__next__, returncode=0)

    monkeypatch.setattr(gsm8k, 'selected', selected)
    monkeypatch.setattr(quality_native, '_server', server)
    monkeypatch.setattr(quality_native, '_child', child)
    monkeypatch.setattr(quality_native, '_environment', lambda settings, arm: arm)
    monkeypatch.setattr(quality_native, '_on_gpu', lambda *args: True)
    monkeypatch.setattr(bluezone_runtime, 'loaded_libraries', lambda *a, **k: {'@executable': digest(binary)})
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
        profile['corpus_sha256'] = hashlib.sha256(Path(profile['corpus']).read_bytes()).hexdigest()
        path.write_text(json.dumps(profile))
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


@pytest.mark.parametrize('argv', [
    ['-m', '{pack}/other.gguf'], ['-m', '/tmp/candidate.gguf'], ['-m', '{pack}/../candidate.gguf'],
    ['-m', '{pack}/candidate.gguf', '--model={pack}/candidate.gguf'],
    ['--host', '0.0.0.0'], ['--port=9000'],
])
def test_native_rejects_model_and_listener_overrides(argv):
    with pytest.raises(ValueError):
        quality_native._launch_args(argv, 'candidate.gguf')


@pytest.mark.parametrize('change', ['server.log', 'perplexity.log', 'samples.jsonl', 'response', 'reference',
                                    'wrong_ppl', 'missing_case', 'wrong_gpu', 'wrong_launch'])
def test_rejects_rehashed_invalid_raw_measurements(tmp_path, monkeypatch, change):
    manager, plan, _ = _fixture(tmp_path, monkeypatch)
    measure = quality_native.measure

    def tamper(settings, arm, model, identity, directory, deadline):
        result = measure(settings, arm, model, identity, directory, deadline)
        if arm != settings['candidate']:
            return result
        name = dict(wrong_ppl='perplexity.log', wrong_gpu='server.log', wrong_launch='server.log').get(change)
        path = directory / (name or (change if change in result['files'] else 'samples.jsonl'))
        lines = path.read_text().splitlines()
        if change in result['files']:
            lines = [change]
        elif change == 'missing_case':
            lines.pop()
        elif change == 'wrong_ppl':
            lines[-1] = lines[-1].replace('PPL = 5', 'PPL = 8')
        elif change == 'wrong_gpu':
            lines[-1] = lines[-1].replace(GPU, 'other')
        elif change == 'wrong_launch':
            lines[0] = lines[0].replace('9216', '4096')
        else:
            row = json.loads(lines[0])
            if change == 'response':
                row['response']['content'] = '#### 1'
            else:
                row['reference']['answer'] = 'Modified reference #### 0'
            lines[0] = json.dumps(row)
        path.write_text('\n'.join(lines) + '\n')
        result['files'][path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
        return result

    monkeypatch.setattr(quality_native, 'measure', tamper)
    screenings, sid = _advance(tmp_path, manager, plan)
    try:
        screenings.tick()
        job, = screenings._quality_jobs.values()
        with pytest.raises(ValueError, match='invalid raw native quality evidence'):
            job.result(timeout=20)
        screenings.tick()
        row, = screenings.get(sid)['candidates'].values()
        assert row['quality_gate'] == 'inconclusive' and 'quality_evidence_id' not in row
    finally:
        screenings.close()


def test_scheduler_can_reuse_verified_native_evidence_from_home_after_unrelated_tactics(tmp_path, monkeypatch):
    from jiuwenswarm.factory.scheduler import plan_matrix_batch
    from jiuwenswarm.factory.tactics_ledger import record_tactic
    from jiuwenswarm.factory.variant_matrix import SlotOption, SlotSpec

    manager, plan, _ = _fixture(tmp_path, monkeypatch)
    screenings, sid = _advance(tmp_path, manager, plan)
    try:
        screenings.tick()
        job, = screenings._quality_jobs.values()
        job.result(timeout=20)
        screenings.tick()
        row, = screenings.get(sid)['candidates'].values()
    finally:
        screenings.close()
    target = 'bluezone-sm89'
    task = row['quality_task_id']
    with Store(manager.factory_home) as store:
        record_tactic(store, task, dict(tactic_id='verified', outcome='winner', target_profile=target,
                                        matrix_options=row['choices'], measured_decode_tok_s=120,
                                        candidate_request_id=row['candidate_request_id'],
                                        quality_evidence_id=row['quality_evidence_id']))
        for i in range(25):
            record_tactic(store, task, dict(tactic_id=f'other-{i}', outcome='regressed',
                                            matrix_options={'C_kernel': f'other-{i}'}))
    monkeypatch.delenv('FACTORY_QUALITY_PARENT', raising=False)
    monkeypatch.setenv('FACTORY_HOME', str(manager.factory_home))
    options = dict(slots=[SlotSpec('C_kernel', (), (SlotOption('stock'), SlotOption('choice0')))],
                   parent_winner=row['choices'], target_profile=target, dimension_shape={'C': 2, 'D': 1, 'R': 1})
    identity = row['quality_identity']
    assert plan_matrix_batch(**options, quality_parent_identity=identity)[0].choices == row['choices']
    for key in ('engine_sha256', 'model_sha256', 'launch_sha256'):
        with pytest.raises(ValueError, match='passing retained'):
            plan_matrix_batch(**options, quality_parent_identity={**identity, key: 'f' * 64})


def test_screening_refuses_ambiguous_candidate_ids_before_dispatch_and_on_replay(tmp_path):
    from jiuwenswarm.factory.lab_screening_wave import _publish_results

    manager, plan = campaign(tmp_path, count=2)
    for record in manager.deliveries.values():
        record['candidate_id'] = 'shared'
    screenings = LabScreenings(manager, tmp_path / 'campaigns')
    with pytest.raises(ValueError, match='unique'):
        screenings.register(plan)
    screenings.close()
    assert not manager.dispatched
    old = dict(candidate_id='shared', stages={'stage2b': {'status': 'skipped'}})
    with pytest.raises(ValueError, match='unique'):
        _publish_results(tmp_path, dict(candidates={'a': old, 'b': old}))

    deliveries = [dict(combo_id='shared', gate_policy=QUALITY, quality_gate='fail'),
                  dict(combo_id='shared', gate_policy='bit_exact')]
    rows = [dict(id='shared', gpu=GPU, decode_tok_s=speed) for speed in (120, 40)]
    (tmp_path / 'stage2b-leaderboard.json').write_text(json.dumps(dict(results=rows)))
    for order in (deliveries, deliveries[::-1], deliveries[:1]):
        bundle = dict(schema='factory.screening-results/1', deliveries=order)
        (tmp_path / 'wave-handoff.json').write_text(json.dumps(bundle))
        with pytest.raises(ValueError, match='screening'):
            _read_wave(tmp_path, set())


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
