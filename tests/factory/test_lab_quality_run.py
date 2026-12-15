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
    profile = dict(gpu_uuid=GPU, choices=selection['choices'], perplexity_max_ratio=1.05,
                   corpus=str(tmp_path / 'corpus.txt'))
    Path(profile['corpus']).write_text('Independent corpus')
    for role in ('candidate', 'reference'):
        model = tmp_path / (role + '.gguf')
        model.write_bytes(role.encode())
        launch = dict(argv=['--ctx-size', '9216'], env={'LLAMA_ENABLE_KERNEL': '1'} if role == 'candidate' else {},
                      mounts=[dict(role='pack', target='/pack', readonly=True)])
        profile[role] = dict(candidate_id='choice0' if role == 'candidate' else 'stock-q8',
                             engine_sha256=digest(binary), server=str(binary), model=str(model),
                             model_sha256=digest(model), launch=launch)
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
        manager.reports[rid] = result
    path = tmp_path / 'quality.json'
    path.write_text(json.dumps(profile))
    manager.config = {'held_out_quality': {'choice0': str(path)}}
    (tmp_path / (GPU + '.lock')).touch()
    monkeypatch.setenv('FACTORY_GPU_LOCK_DIR', str(tmp_path))
    pins = dict(dataset_sha256='1' * 64, scorer_sha256='2' * 64, corpus_sha256='3' * 64)
    cases = [dict(id=f'case-{i}', correct=i % 2 == 0) for i in range(400)]
    panel = dict(pins, case_ids=[row['id'] for row in cases], corpus_token_count=100)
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
        return dict(pins, cases=cases, identity=identity, files=files, gpu_uuid=GPU,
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
