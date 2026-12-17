"""Offline Bluezone campaign dispatch using fixture builds, GPU samples and profiles."""
from collections import Counter
from copy import deepcopy
import fcntl
import hashlib
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import (
    bluezone_resident, bluezone_screen as screen, bluezone_wave_worker, fresh_bluezone, gui_wave_executor,
    gui_wave_isolation, gui_wave_lab, kernel_profile,
)
from jiuwenswarm.factory.bluezone_wave_dispatch import WaveMeasurementError, dispatch_wave
from jiuwenswarm.factory.lab_build import sha256_file
from jiuwenswarm.factory.lab_dispatcher import default_dispatcher
from jiuwenswarm.factory.lab_mailbox import Mailbox, canonical
from test_bluezone_fast_screen import stage_samples
from test_kernel_profile import database, report  # noqa: F401
from test_lab_device_dispatch import cluster  # noqa: F401
from test_lab_dispatcher import BLUEZONE, GPU0, GPU1, SPARK, enqueue, lock_dir, spark  # noqa: F401
from test_lab_http import FACTORY, LAB, server  # noqa: F401


@pytest.fixture(autouse=True)
def isolate_wave_notifications(monkeypatch):
    for key in ("URL", "FILE"):
        monkeypatch.delenv("FACTORY_LAB_DISCORD_WEBHOOK_" + key, raising=False)


@pytest.fixture
def mismatch_tier():
    return None


@pytest.fixture
def wave(tmp_path, monkeypatch, lock_dir, mismatch_tier):
    for name in ('MAILBOX_URL', 'FACTORY_TOKEN', 'AGENT_TOKEN', 'FACTORY_TOKEN_FILE', 'AGENT_TOKEN_FILE'):
        monkeypatch.delenv('FACTORY_BLUEZONE_LAB_' + name, raising=False)
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'factory'))
    monkeypatch.setenv('FACTORY_LAB_CACHE', str(tmp_path / 'cache'))
    monkeypatch.setenv('FACTORY_LAB_DISPATCH_DB', str(tmp_path / 'jobs.sqlite'))
    campaign = 'crun-12345678abcd'
    directory = tmp_path / gui_wave_executor.wave_id(campaign, 1)
    directory.mkdir()
    gpus = {GPU0: '0', GPU1: '1'}
    inputs = dict(cuda=tmp_path / 'cuda', model=tmp_path / 'tiny.gguf', stock=tmp_path / 'stock',
                  profile=tmp_path / 'profile.json')
    inputs['profile'].write_bytes(b'{}')
    inputs['cuda'].mkdir()
    inputs['model'].write_bytes(b'GGUF')
    inputs['stock'].write_bytes(b'stock')
    bundle = tmp_path / 'source.bundle'
    bundle.write_bytes(b'admitted source')
    source = dict(base_commit='a' * 40, head_tree='b' * 40)
    name = directory.name + '-1'
    metadata = dict(source=source, batch_id=directory.name + '-batch1', bundle_sha256=sha256_file(bundle),
                    package_id='source-package', node_id='deliver', gate_policy='bit_exact')
    delivery = dict(metadata, id=name, bundle=bundle, custody_id='custody-1', artifact_id='source-1')
    handoff = dict(schema='factory.wave-handoff/1', campaign_id=directory.name, continuous_campaign_id=campaign,
                   target_profile=BLUEZONE, dimension_shape=dict(C=1, D=1, R=1), parent_winner=None,
                   model=inputs['model'].name, gpu_ids=list(gpus), vram_limit_mib=16376,
                   deliveries=[dict(metadata, combo_id=name, quant='Q2_K', executable_sha256=None)],
                   pipeline=[], profile_sha256=sha256_file(inputs['profile']))
    calls = []

    def build(module, args, **kwargs):
        assert module == 'jiuwenswarm.factory.gui_wave_lab'
        action, path, cache, cuda = args
        assert action == 'build' and Path(path).read_bytes() == b'admitted source'
        assert cuda == inputs['cuda']
        calls.append('build')
        app = Path(cache) / 'app'
        app.mkdir()
        binary = app / 'llama-server'
        binary.write_bytes(b'candidate')
        return dict(source, app=str(app), executable_sha256=sha256_file(binary), status='succeeded', image_built=False)

    def measure(binary, inputs, gpu, device, tier, vram_limit):
        assert device == gpus[gpu] and vram_limit == handoff['vram_limit_mib']
        _assert_pair_held(lock_dir)
        candidate = binary != inputs['stock']
        calls.append((binary.read_bytes(), tier, gpu))
        drift = candidate and tier == mismatch_tier and gpu == GPU1
        sample = dict(tokens=[4, 2, 0 if drift else 1], text='ok', stop_type='limit',
                      decode_tok_s=60 if candidate else 50, ttft_ms=10, itl_p95_ms=2)
        return {w['id']: [sample] * tier for w in gui_wave_lab.WORKLOADS if w['tier'] <= tier}, 12000

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', build)
    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', measure)
    return (directory, inputs, gpus, [delivery], handoff), calls


def test_paired_wave_retains_verified_report_and_replays_without_execution(wave, tmp_path):
    args, calls = wave
    directory, _, gpus, deliveries, original = args
    handoff, board, contenders, receipt = dispatch_wave(*deepcopy(args))
    dispatcher = default_dispatcher(tmp_path / 'jobs.sqlite')
    job = dispatcher.get_job(receipt['job_id'])
    assert job.state == 'completed' and job.assigned_target == BLUEZONE
    assert job.receipt == receipt
    assert job.required_gpus == 2 and set(job.assigned_gpus) == set(gpus)
    assert dispatcher.status()['active_leases'] == {}
    assert receipt['package_id'] and receipt['request_id'] and len(receipt['manager_report_sha256']) == 64
    report = gui_wave_executor.campaign_report(directory, original['continuous_campaign_id'], receipt['report_sha256'])
    assert sha256_file(report) == receipt['report_sha256']
    candidate, = contenders
    assert sha256_file(candidate['binary']) == handoff['deliveries'][0]['executable_sha256']
    winner, = gui_wave_executor._ranked(handoff, board)
    assert winner['id'] == deliveries[0]['id'] and winner['speedup_vs_same_quant'] == pytest.approx(1.2)
    baseline, = [row for row in board['results'] if row.get('role') == 'baseline']
    for row in (baseline, winner):
        for tier in ('tier1', 'tier2'):
            evidence = json.loads((directory / 'lab' / f"{row['id']}-{tier}.json").read_text())
            assert set(evidence['samples']) == set(gpus)
            assert evidence['results'] == row['gpu_results'][tier]
    assert calls[0] == 'build'
    assert sorted(calls[1:]) == sorted((arm, tier, gpu) for arm in (b'stock', b'candidate')
                                       for tier in (1, 2) for gpu in gpus)
    calls.clear()
    assert dispatch_wave(*deepcopy(args)) == (handoff, board, contenders, receipt)
    assert not calls


@pytest.fixture
def managed_wave(wave, monkeypatch, lock_dir):
    args, calls = wave
    directory, inputs, gpus, deliveries, handoff = args
    defaults = dict(switches={'LLAMA_MAMBA_BLOCK_FUSE': True})
    # Three deliveries share one build. The second arm explicitly selects the source default.
    original, admitted = deliveries.pop(), handoff['deliveries'].pop()
    for i, runtime in enumerate([{}, defaults, dict(launch={'--batch-size': '16'})], 1):
        name = f'{directory.name}-{i}'
        deliveries.append(dict(original, id=name, arm=f'arm{i}', runtime=runtime))
        handoff['deliveries'].append(dict(admitted, combo_id=name, arm=f'arm{i}', runtime=runtime))
    handoff['dimension_shape']['R'] = len(deliveries)
    compile_source = bluezone_wave_worker.lab_python

    def build(module, command, **kwargs):
        _assert_pair_held(lock_dir)
        assert command[-1] == 'managed'
        result = compile_source(module, command[:-1], **kwargs)
        slot = Path(command[2]) / 'slots' / ('a' * 20)
        slot.mkdir(parents=True)
        return dict(result, slot=slot.name, runtime=defaults, runtime_libraries={})

    def link(module, command, **kwargs):
        _assert_pair_held(lock_dir)
        assert command[0] == 'link-resident'
        calls.append('link')
        driver = command[-1] / bluezone_resident.DRIVER
        driver.write_bytes(b'fixture resident launcher')
        return dict(driver_sha256=sha256_file(driver),
                    source_sha256=sha256_file(Path(bluezone_resident.__file__).with_suffix('.cpp')))

    def measure(binary, files, gpu, device, tier, limit, runtime=None, libraries=None, single=False, resident=None):
        _assert_pair_held(lock_dir)
        assert device == gpus[gpu] and limit == handoff['vram_limit_mib']
        if binary == inputs['stock']:
            assert tier in (screen.REFERENCES, screen.FORMAL_REFERENCES)
            calls.append((gpu, tier, 'stock'))
            return screen.stock_references(lambda t, _: stage_samples(t, 50), include_screen=tier == screen.REFERENCES), 10
        if resident:
            card, candidate = resident
            runtime = candidate['runtime']
        else:
            assert single == (tier == screen.SCREEN)
        assert runtime['switches'] == defaults['switches']
        batch = runtime.get('launch', {}).get('--batch-size')
        calls.append((gpu, tier, batch))
        samples = stage_samples(tier, 70 if batch else 60)
        if resident:
            card.visit += 1
            return samples, 10, dict(session=1, driver_sha256=candidate['resident']['driver_sha256'],
                                     loads=1, contexts=card.visit, resets=card.visit, load_ms=100 if card.visit == 1 else 0)
        return samples, 10

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', build)
    monkeypatch.setattr(gui_wave_isolation, 'lab_python', link)
    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', measure)
    return args, calls


@pytest.mark.parametrize('fast_screen,resident', [(True, False), (False, True), (True, True)])
def test_managed_queue_shares_build_but_measures_each_distinct_launch_once(managed_wave, fast_screen, resident):
    args, calls = managed_wave
    directory, _, gpus, deliveries, original = args
    original.update(fast_screen=fast_screen, resident=resident)
    handoff, board, contenders, receipt = dispatch_wave(*deepcopy(args))
    assert default_dispatcher().get_job(receipt['job_id']).state == 'completed'
    assert default_dispatcher().status()['active_leases'] == {}
    owner, duplicate, alternate = [row['id'] for row in deliveries]
    assert [c['id'] for c in contenders] == [owner, alternate]
    assert contenders[0]['binary'] == contenders[1]['binary']
    assert [c['runtime'] for c in contenders] == [handoff['deliveries'][i]['runtime'] for i in (0, 2)]
    assert [row['id'] for row in gui_wave_executor._ranked(handoff, board)] == [alternate, owner]
    alias = next(row for row in board['results'] if row['id'] == duplicate)
    assert alias['status'] == 'duplicate_runtime' and alias['duplicate_of'] == owner and not alias['gpu_results']
    stages = (screen.SCREEN, 1, 2) if fast_screen else (1, 2)
    reference = screen.REFERENCES if fast_screen else screen.FORMAL_REFERENCES
    expected = ['build', 'link'] if resident else ['build']
    expected.extend((gpu, reference, 'stock') for gpu in gpus)
    expected.extend((gpu, stage, batch) for gpu in gpus for stage in stages for batch in (None, '16'))
    assert Counter(calls) == Counter(expected)
    report = Mailbox(directory / 'wave-lab' / 'mailbox').latest(receipt['request_id'], 'report')['body']
    assert {(r['arm'], r['request']) for r in report['results']} == {
        (name, stage) for name in ('stock', owner, alternate) for stage in ('tier1', 'tier2')
    }
    assert {row['test_id'] for row in report['not_run']} == {f'{duplicate}-tier1', f'{duplicate}-tier2'}
    calls.clear()
    assert dispatch_wave(*deepcopy(args)) == (handoff, board, contenders, receipt)
    path = (contenders[0]['binary'].parent / bluezone_resident.DRIVER if resident
            else directory / 'lab' / f'{owner}-screen.json')
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(ValueError):
        dispatch_wave(*deepcopy(args))
    assert not calls


@pytest.mark.parametrize('change', [
    dict(arm='different'), dict(runtime={'launch': {'--batch-size': '8'}}),
    dict(gate_policy='quality_non_inferiority'),
])
def test_managed_dispatch_rejects_changes_to_admitted_arm_before_build(managed_wave, change):
    args, calls = managed_wave
    args[-1]['fast_screen'] = True
    args[-1]['deliveries'][0].update(change)
    with pytest.raises(ValueError, match='source custody'):
        dispatch_wave(*args)
    assert not calls


def test_managed_dispatch_rejects_unmetered_formal_sample(managed_wave, monkeypatch):
    args, _ = managed_wave
    args[-1]['resident'] = True
    benchmark = gui_wave_lab.benchmark

    def unmetered(directory, *params, **options):
        rows = benchmark(directory, *params, **options)
        row = next(r for r in rows if r.get('role') != 'baseline')
        path = directory / 'lab' / f"{row['id']}-tier2.json"
        evidence = gui_wave_executor.read_object(path)
        del row['gpu_results']['tier2'][0]['gpu_seconds']
        evidence['results'] = row['gpu_results']['tier2']
        gui_wave_executor.write_json(path, evidence)
        return rows

    monkeypatch.setattr(gui_wave_lab, 'benchmark', unmetered)
    with pytest.raises(RuntimeError, match='metered'):
        dispatch_wave(*args)
    assert not (args[0] / 'lab-report.json').exists()
    assert default_dispatcher().status()['active_leases'] == {}


def test_screen_without_finalists_returns_diagnostics_and_no_formal_measurements(managed_wave):
    args, calls = managed_wave
    directory, _, _, deliveries, handoff = args
    handoff['fast_screen'] = True
    for row in [*deliveries, *handoff['deliveries']]:
        row['gate_policy'] = 'quality_non_inferiority'
    for attempt in range(2):
        with pytest.raises(WaveMeasurementError) as failed:
            dispatch_wave(*deepcopy(args))
        receipt = failed.value.receipt
        assert default_dispatcher().get_job(receipt['job_id']).state == 'failed'
        assert not gui_wave_executor._ranked(handoff, failed.value.board, allow_empty=True)
        report = Mailbox(directory / 'wave-lab' / 'mailbox').latest(receipt['request_id'], 'report')['body']
        assert report['outcome'] == 'failed' and report['not_run'] and not report['results']
        if attempt == 0:
            assert calls.count('build') == 1
            calls.clear()
    assert not calls
    assert gui_wave_executor.read_object(directory / 'lab/screening.json')['selected'] == []
    assert not list((directory / 'lab').glob('*-tier*.json'))
    assert default_dispatcher().status()['active_leases'] == {}


def test_ssh_source_checked_before_redaction_and_replayed_safely(wave):
    args, calls = wave
    source = args[3][0]['source']
    source['repository'] = 'git@github.com:org/engine.git'
    original = args[4]['deliveries'][0]
    original['source'] = dict(source, repository='git@other.example:org/engine.git')
    # These remotes have the same redacted form but are different sources.
    with pytest.raises(ValueError, match='source custody'):
        dispatch_wave(*args)
    assert not calls
    original['source'] = dict(source)
    handoff, _, contenders, receipt = dispatch_wave(*deepcopy(args))
    assert handoff['deliveries'][0]['source']['repository'] == '<redacted>:org/engine.git'
    assert contenders[0]['source'] == source
    assert dispatch_wave(*args)[-1] == receipt
    assert calls.count('build') == 1


@pytest.mark.parametrize('fresh', [False, True])
def test_no_successful_build_fails_job_and_retains_diagnostics_on_replay(wave, monkeypatch, fresh):
    args, calls = wave
    directory, inputs, gpus, deliveries, _ = args

    def fail(*args, **kwargs):
        calls.append('failed build')
        raise RuntimeError('Compiler failed')

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', fail)
    options = {}
    if fresh:
        # Fresh certification still measures stock when all candidates failed.
        deliveries[0]['cell'] = [1, 1, 1]
        options['fresh'] = {}

        def stock_only(path, files, devices, contenders, budget, **kwargs):
            assert not contenders
            lab = path / 'lab'
            lab.mkdir()
            pins = {key: sha256_file(inputs[key]) for key in ('stock', 'model')}
            gui_wave_executor.write_json(lab / 'inputs.json', dict(gpu_ids=list(gpus), sha256=pins))
            pair = [dict(gpu=g, parity=True, decode_tok_s=50) for g in devices]
            for tier in (1, 2):
                gui_wave_executor.write_json(lab / f'stock-q4-k-m-tier{tier}.json', dict(results=pair))
            return [dict(id='stock-q4-k-m', role='baseline', gpu_results=dict(tier1=pair, tier2=pair))]

        monkeypatch.setattr(gui_wave_lab, 'benchmark', stock_only)
    for _ in range(2):
        with pytest.raises(WaveMeasurementError, match='No admitted candidate built') as exc:
            dispatch_wave(*deepcopy(args), **options)
        assert exc.value.board['results'][-1]['status'] == 'build_failed'
        receipt = exc.value.receipt
        job = default_dispatcher().get_job(receipt['job_id'])
        assert job.state == 'failed' and job.receipt == receipt
        assert sha256_file(directory / 'lab-report.json') == receipt['report_sha256']
    mailbox = Mailbox(directory / 'wave-lab' / 'mailbox')
    rid, = mailbox.requests()
    report = mailbox.latest(rid, 'report')['body']
    assert report['outcome'] == 'failed' and report['not_run']
    assert [row['arm'] for row in report['results']] == (['stock', 'stock'] if fresh else [])
    assert calls == ['failed build']
    assert default_dispatcher().status()['active_leases'] == {}


def test_failed_sibling_does_not_disqualify_measured_candidate(wave, monkeypatch):
    args, _ = wave
    _, _, _, deliveries, handoff = args
    second = deliveries[0]['id'] + '-second'
    deliveries.append(dict(deliveries[0], id=second))
    handoff['deliveries'].append(dict(handoff['deliveries'][0], combo_id=second))
    build = bluezone_wave_worker.lab_python

    def fail_first(*params, **kwargs):
        monkeypatch.setattr(bluezone_wave_worker, 'lab_python', build)
        raise RuntimeError('Compiler failed')

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', fail_first)
    handoff, board, contenders, receipt = dispatch_wave(*args)
    assert default_dispatcher().get_job(receipt['job_id']).state == 'completed'
    assert receipt['outcome'] == 'partial'
    assert [row['id'] for row in contenders] == [second]
    assert gui_wave_executor._winner(handoff, board)['id'] == second


def test_incomplete_device_pair_retains_redacted_failure(wave, monkeypatch):
    args, _ = wave
    measure = gui_wave_lab._measure_on_gpu

    def fail_one(binary, inputs, gpu, *params):
        if binary != inputs['stock'] and gpu == GPU1:
            raise RuntimeError('Device offline, contact lab@example.com')
        return measure(binary, inputs, gpu, *params)

    monkeypatch.setattr(gui_wave_lab, '_measure_on_gpu', fail_one)
    with pytest.raises(WaveMeasurementError, match='No paired candidate measurements') as exc:
        dispatch_wave(*args)
    rows = exc.value.board['results'][0]['gpu_results']['tier1']
    assert rows[1]['error'] == 'Device offline, contact <redacted>'
    assert default_dispatcher().get_job(exc.value.receipt['job_id']).state == 'failed'


def test_authenticated_mailbox_receives_the_pinned_wave_report(wave, server, monkeypatch):
    args, _ = wave
    url, root = server
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_MAILBOX_URL', url)
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_FACTORY_TOKEN', FACTORY)
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_AGENT_TOKEN', LAB)
    _, _, _, receipt = dispatch_wave(*args)
    mailbox = Mailbox(root)
    request = receipt['request_id']
    assert mailbox.requests() == [request]
    package = mailbox.package(request)
    assert package['package_id'] == receipt['package_id']
    delivery, = args[3]
    identity = package['subjects'][delivery['id']]['identity']
    assert all(identity[k] == delivery[k] for k in ('package_id', 'custody_id', 'bundle_sha256'))
    thread = mailbox.thread(request)
    assert thread['state'] == 'reported' and not thread['invalid'] and not thread['ignored']
    assert mailbox.latest(request, 'accepted')['sender'] == 'lab'
    message = mailbox.latest(request, 'report')
    assert hashlib.sha256(canonical(message['body']).encode()).hexdigest() == receipt['manager_report_sha256']
    assert receipt['report_sha256'] == sha256_file(args[0] / 'lab-report.json')
    assert receipt['report_sha256'] in {ref['sha256'] for ref in message['files']}


@pytest.mark.parametrize('artifact', ['report', 'tier', 'source', 'binary'])
def test_replay_rejects_changed_artifacts_without_executing_again(wave, artifact):
    args, calls = wave
    _, _, contenders, _ = dispatch_wave(*deepcopy(args))
    candidate, = contenders
    path = {'report': args[0] / 'lab-report.json', 'tier': args[0] / 'lab' / f"{candidate['id']}-tier2.json",
            'source': candidate['bundle'], 'binary': candidate['binary']}[artifact]
    path.write_bytes(path.read_bytes() + b' ')
    calls.clear()
    with pytest.raises(ValueError):
        dispatch_wave(*deepcopy(args))
    assert not calls


@pytest.mark.parametrize('mismatch_tier', [1, 2])
def test_one_device_parity_failure_cannot_certify_a_winner(wave, mismatch_tier):
    args, calls = wave
    handoff, board, _, _ = dispatch_wave(*args)
    assert gui_wave_executor._ranked(handoff, board, allow_empty=True) == []
    candidate, = [row for row in board['results'] if row['id'] == handoff['deliveries'][0]['combo_id']]
    assert candidate['parity'] is False
    results = candidate['gpu_results'][f'tier{mismatch_tier}']
    assert {row['gpu']: row['parity'] for row in results} == {GPU0: True, GPU1: False}
    assert ((b'candidate', 2, GPU1) in calls) == (mismatch_tier == 2)


def _assert_pair_held(lock_dir):
    # Open independent descriptors so the runner's reentrant leases cannot bypass this check.
    for gpu in (GPU0, GPU1):
        with (lock_dir / f'{gpu}.lock').open('rb') as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)


@pytest.mark.parametrize('mismatch_tier', [None, 2])
def test_only_qualified_finalists_are_profiled_under_lease(wave, lock_dir, monkeypatch, report, mismatch_tier):
    args, _ = wave
    directory, _, _, deliveries, handoff = args
    handoff['profiling'] = kernel_profile.policy(dict(profile_tier='tier3a'))
    profiled = []

    def capture(module, args, **kwargs):
        _assert_pair_held(lock_dir)
        assert args[0] == 'profile' and kwargs['devices'][0] == '/dev/nvidia0'
        job = json.loads(args[-1])
        profiled.append(job['context']['candidate_id'])
        report['tier3a']['token_sha256'] = kernel_profile.digest(job['tokens'])
        return dict(report, context=job['context'])

    monkeypatch.setattr(gui_wave_isolation, 'lab_python', capture)
    receipt = dispatch_wave(*deepcopy(args))[-1]
    name = deliveries[0]['id']
    refs = receipt.get('kernel_profiles', {})
    assert list(refs) == profiled == ([name] if mismatch_tier is None else [])
    if refs:
        assert refs[name]['status'] == 'completed'
        assert refs[name]['sha256'] == sha256_file(directory / 'lab' / name / kernel_profile.FILE)
    assert dispatch_wave(*deepcopy(args))[-1] == receipt
    assert profiled == list(refs)


def test_fresh_seed_qualification_dispatches_and_replays_once(wave, lock_dir, monkeypatch):
    from jiuwenswarm.factory.bluezone_wave_dispatch import dispatch_seed

    args, calls = wave
    directory, inputs, gpus, _, handoff = args
    binary = directory / 'seed-server'
    binary.write_bytes(b'certified-seed')
    pins = {k: sha256_file(inputs[k]) for k in ('model', 'stock')}
    seed_sha = sha256_file(binary)
    identity = dict(model=dict(fresh_bluezone.MODEL, filename=inputs['model'].name, sha256=pins['model'],
                               size=inputs['model'].stat().st_size),
                    seed=dict(commit='c' * 40, tree='d' * 40, executable_sha256=seed_sha, runtime_libraries={}),
                    stock=dict(commit='a' * 40, tree='b' * 40, executable_sha256=pins['stock'], runtime_libraries={}),
                    seed_runtime={}, cuda_runtime_libraries={})
    staged = fresh_bluezone.Inputs(inputs, directory, binary, identity)
    qualification = directory / 'qualification'
    limit = handoff['vram_limit_mib']

    def benchmark(path, files, devices, contenders, budget, *, fresh):
        _assert_pair_held(lock_dir)
        assert (path, files, devices) == (qualification, inputs, gpus)
        assert (contenders, budget, fresh) == ([staged.seed], limit, identity)
        calls.append('qualification')
        lab = path / 'lab'
        lab.mkdir()
        gui_wave_executor.write_json(lab / 'inputs.json', dict(gpu_ids=list(devices), sha256=pins, fresh_inputs=fresh))
        rows = []
        for name, rate, digest in ((staged.seed['id'], 60, seed_sha), ('stock-q4-k-m', 50, pins['stock'])):
            pair = [dict(gpu=g, parity=True, decode_tok_s=rate, vram_peak_mib=12000, ttft_p95_ms=10, itl_p95_ms=2)
                    for g in devices]
            rows.append(dict(id=name, quant='Q4_K_M', stage1_ok=True, parity=True, decode_tok_s=rate,
                             gpu_results=dict(tier1=pair, tier2=pair)))
            for tier in (1, 2):
                gui_wave_executor.write_json(lab / f'{name}-tier{tier}.json', dict(
                    id=name, tier=tier, executable_sha256=digest, input_sha256=pins, results=pair))
        rows[-1]['role'] = 'baseline'
        return rows

    monkeypatch.setattr(gui_wave_lab, 'benchmark', benchmark)
    rows = dispatch_seed(directory, staged, gpus, limit)
    assert [row['id'] for row in rows] == [staged.seed['id'], 'stock-q4-k-m']
    assert json.loads((qualification / 'lab-report.json').read_text())['results'] == rows
    assert dispatch_seed(directory, staged, gpus, limit) == rows
    assert calls == ['qualification']


@pytest.mark.parametrize('failure', ['lost_response', 'lost_commit', 'reconcile_outage', 'restart_during_outage'])
def test_published_agent_report_recovers_without_repeating_measurements(wave, monkeypatch, failure):
    from types import SimpleNamespace

    from jiuwenswarm.factory import bluezone_wave_dispatch
    from jiuwenswarm.factory.lab_dispatcher import HeterogeneousLabDispatcher
    from jiuwenswarm.factory.lab_http import RemoteError
    from jiuwenswarm.factory.lab_manager import LabManager

    args, calls = wave
    original = LabManager.report
    collected = []

    def collect(*params, **kwargs):
        observed = original(*params, **kwargs)
        collected.append(observed['report_sha256'])
        if failure in ('lost_response', 'reconcile_outage') and len(collected) == 1:
            if failure == 'reconcile_outage':
                mailbox = params[0].mailbox
                original_package = mailbox.package

                def unavailable_once(request_id):
                    monkeypatch.setattr(mailbox, 'package', original_package)
                    raise RemoteError('Mailbox briefly unavailable', status=503)

                monkeypatch.setattr(mailbox, 'package', unavailable_once)
            raise RemoteError('Reply lost after publication', status=503)
        return observed

    monkeypatch.setattr(LabManager, 'report', collect)
    if failure in ('lost_commit', 'restart_during_outage'):
        def stop(self, job, result):
            assert result.state == 'completed'
            raise OSError('Dispatcher stopped before SQLite commit')

        with monkeypatch.context() as patch:
            patch.setattr(HeterogeneousLabDispatcher, '_finish', stop)
            with pytest.raises(OSError, match='SQLite commit'):
                dispatch_wave(*deepcopy(args))
    if failure == 'restart_during_outage':
        def unavailable(*_):
            raise RemoteError('Mailbox unavailable', status=503)

        with monkeypatch.context() as patch:
            patch.setattr(LabManager, 'send', unavailable)
            patch.setattr(bluezone_wave_dispatch, 'time', SimpleNamespace(sleep=lambda _: None))
            with pytest.raises(RuntimeError, match='Mailbox unavailable'):
                dispatch_wave(*deepcopy(args))
        assert default_dispatcher().status()['active_leases'] == {}
    receipt = dispatch_wave(*args)[-1]
    assert collected == [receipt['manager_report_sha256']] * 2
    assert calls.count('build') == 1 and len(calls) == 9
    assert default_dispatcher().status()['active_leases'] == {}


@pytest.mark.parametrize('failed_posts', [1, 3], ids=['transient', 'retry-budget-exhausted'])
def test_staged_agent_report_recovers_without_repeating_measurements(wave, monkeypatch, failed_posts):
    from types import SimpleNamespace

    from jiuwenswarm.factory import bluezone_wave_dispatch
    from jiuwenswarm.factory.lab_agent import LabAgent
    from jiuwenswarm.factory.lab_http import RemoteError

    args, calls = wave
    attempts = []
    publish = LabAgent._publish_report

    def interrupted(agent, request_id, body, files):
        attempts.append((request_id, body, files))
        if len(attempts) <= failed_posts:
            assert agent.mailbox.thread(request_id)['state'] == 'running'
            raise RemoteError('Mailbox unavailable before report publication', status=503)
        return publish(agent, request_id, body, files)

    monkeypatch.setattr(LabAgent, '_publish_report', interrupted)
    monkeypatch.setattr(bluezone_wave_dispatch, 'time', SimpleNamespace(sleep=lambda _: None))
    if failed_posts == 3:
        with pytest.raises(RuntimeError, match='report collection pending'):
            dispatch_wave(*deepcopy(args))
        assert default_dispatcher().status()['active_leases'] == {}

    receipt = dispatch_wave(*deepcopy(args))[-1]
    request_id, body, files = attempts[0]
    assert attempts == [(request_id, body, files)] * (failed_posts + 1)
    assert receipt['request_id'] == request_id
    assert receipt['report_sha256'] == files[0]['sha256']
    assert receipt['manager_report_sha256'] == hashlib.sha256(canonical(body).encode()).hexdigest()
    assert calls.count('build') == 1 and len(calls) == 9
    assert default_dispatcher().status()['active_leases'] == {}


@pytest.fixture
def published_outage(wave, server, monkeypatch, request):
    """Exhaust the runner's read budget after the Agent successfully posts its report."""
    from functools import partial
    from types import SimpleNamespace

    from jiuwenswarm.factory import bluezone_wave_dispatch
    from jiuwenswarm.factory.lab_http import RemoteMailbox, _Handler
    from jiuwenswarm.factory.store import Store

    args, calls = wave
    url, root = server
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_MAILBOX_URL', url)
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_FACTORY_TOKEN', FACTORY)
    monkeypatch.setenv('FACTORY_BLUEZONE_LAB_AGENT_TOKEN', LAB)
    mailbox = Mailbox(root)
    get = _Handler.do_GET
    failures = []
    first_reader = getattr(request, 'param', 'factory')

    def unavailable(handler):
        requests = mailbox.requests()
        if (len(failures) < 3 and (failures or handler._role() == first_reader)
                and requests and mailbox.latest(requests[0], 'report')):
            failures.append(handler._role())
            return handler._error(503, 'Mailbox briefly unavailable')
        return get(handler)

    with monkeypatch.context() as patch:
        # Make each runner read issue one GET instead of retrying inside the transport.
        patch.setattr(bluezone_wave_dispatch, 'RemoteMailbox', partial(RemoteMailbox, retries=1))
        patch.setattr(bluezone_wave_dispatch, 'time', SimpleNamespace(sleep=lambda _: None))
        patch.setattr(_Handler, 'do_GET', unavailable)
        with pytest.raises(RuntimeError, match='503'):
            dispatch_wave(*deepcopy(args))
    assert failures == [first_reader, 'factory', 'factory']
    rid, = mailbox.requests()
    assert mailbox.thread(rid)['state'] == 'reported'
    package = mailbox.package(rid)
    with Store(args[0] / 'wave-lab') as store:
        sent = store.read(package['origin']['task_id'], rid + ':request')['values']
    dispatcher = default_dispatcher()
    job = dispatcher.get_job(sent['idem_key'])
    assert job.state == 'failed' and job.bluezone_collection_pending
    assert job.payload['package_id'] == sent['package_id'] == package['package_id']
    message = mailbox.latest(rid, 'report')
    assert job.receipt['request_id'] == rid
    assert job.receipt['manager_report_sha256'] == hashlib.sha256(canonical(message['body']).encode()).hexdigest()
    assert job.receipt['report_sha256'] == message['files'][0]['sha256'] == sha256_file(args[0] / 'lab-report.json')
    assert dispatcher.status()['active_leases'] == {}
    assert calls.count('build') == 1 and len(calls) == 9
    calls.clear()
    return args, calls, mailbox, rid, dispatcher, job


@pytest.mark.parametrize('published_outage', ['factory', 'lab'], indirect=True)
def test_same_attempt_recovers_published_report_after_retry_exhaustion(published_outage):
    args, calls, mailbox, rid, dispatcher, job = published_outage
    message = mailbox.latest(rid, 'report')
    receipt = dispatch_wave(*deepcopy(args))[-1]
    assert receipt['job_id'] == job.job_id and receipt['request_id'] == rid
    assert receipt['package_id'] == job.payload['package_id']
    for key in ('manager_report_sha256', 'report_sha256'):
        assert receipt[key] == job.receipt[key]
    completed = dispatcher.get_job(job.job_id)
    assert completed.state == 'completed' and completed.receipt == receipt and not completed.bluezone_collection_pending
    assert (completed.leased_at, completed.started_at) == (job.leased_at, job.started_at)
    assert mailbox.requests() == [rid] and mailbox.latest(rid, 'report') == message
    assert dispatch_wave(*deepcopy(args))[-1] == receipt
    assert not calls and dispatcher.status()['active_leases'] == {}


def test_cockpit_retries_only_collection_after_releasing_the_pair(published_outage, monkeypatch):
    from types import SimpleNamespace

    from jiuwenswarm.factory import bluezone_wave_dispatch
    from jiuwenswarm.factory.lab_http import RemoteError
    from jiuwenswarm.factory.lab_manager import LabManager

    args, calls, mailbox, rid, dispatcher, job = published_outage
    gui_wave_executor.WaveExecutor._abandon_dispatch(args[0], None, cancelled=False)
    assert dispatcher.get_job(job.job_id) == job
    reads, waits = [], []
    original = LabManager.report

    def unavailable(manager, task, request_id):
        reads.append(request_id)
        if len(reads) <= 3:
            raise RemoteError('Service unavailable', status=503)
        return original(manager, task, request_id)

    def wait(seconds):
        if dispatcher.get_job(job.job_id).state == 'failed':
            assert dispatcher.status()['active_leases'] == {}
            waits.append(seconds)

    monkeypatch.setattr(LabManager, 'report', unavailable)
    monkeypatch.setattr(bluezone_wave_dispatch, 'time', SimpleNamespace(sleep=wait))
    receipt = dispatch_wave(*deepcopy(args), retry_collection=True)[-1]
    assert receipt['job_id'] == job.job_id and reads == [rid] * 4 and len(waits) == 1
    assert mailbox.requests() == [rid] and not calls and dispatcher.status()['active_leases'] == {}


@pytest.mark.parametrize('reason', ['abandoned', 'requested', 'changed_package', 'changed_request',
                                    'changed_report', 'changed_message'])
def test_same_attempt_cannot_revive_terminal_failure_after_outage(published_outage, reason):
    args, calls, mailbox, rid, dispatcher, job = published_outage
    folder = mailbox.root / 'requests' / rid
    messages = folder / 'messages'
    originals = {}
    if reason == 'abandoned':
        gui_wave_executor.WaveExecutor._abandon_dispatch(args[0], None, cancelled=True)
        assert not dispatcher.retry_bluezone_collection(job).bluezone_collection_pending
    elif reason == 'requested':
        # A restored mailbox may have the request but none of the Agent's messages.
        for path in messages.glob('lab-*.json'):
            originals[path] = path.read_bytes()
            path.unlink()
        assert mailbox.thread(rid)['state'] == 'requested'
    elif reason == 'changed_package':
        path = folder / 'package.json'
        originals[path] = path.read_bytes()
        package = mailbox.package(rid)
        package['lab_task']['purpose'] = 'Changed after publication'
        path.write_text(canonical(package))
    elif reason in ('changed_request', 'changed_message'):
        message = mailbox.latest(rid, 'request' if reason == 'changed_request' else 'report')
        path = messages / (message['id'] + '.json')
        originals[path] = path.read_bytes()
        if reason == 'changed_request':
            message['body']['purpose'] = 'Changed after publication'
        else:
            message['body']['limits'] = ['Changed after publication']
        path.write_text(canonical(message))
    else:
        path = args[0] / 'lab-report.json'
        originals[path] = path.read_bytes()
        path.write_bytes(originals[path] + b' ')
    with pytest.raises(RuntimeError) as rejected:
        dispatch_wave(*deepcopy(args))
    assert str(rejected.value) != job.error
    failed = dispatcher.get_job(job.job_id)
    assert failed.state == 'failed' and not failed.bluezone_collection_pending
    for path, original in originals.items():
        path.write_bytes(original)
    with pytest.raises(RuntimeError) as replay:
        dispatch_wave(*deepcopy(args))
    assert str(replay.value) == str(rejected.value)
    assert mailbox.requests() == [rid]
    assert not calls and dispatcher.status()['active_leases'] == {}


def test_missing_stock_evidence_prevents_publication_and_releases_lease(wave, monkeypatch):
    args, calls = wave
    benchmark = gui_wave_lab.benchmark

    def missing_control(*params, **kwargs):
        rows = benchmark(*params, **kwargs)
        (args[0] / 'lab' / 'stock-q2-k-tier2.json').unlink()
        return rows

    monkeypatch.setattr(gui_wave_lab, 'benchmark', missing_control)
    with pytest.raises(RuntimeError, match='stock-q2-k-tier2.json'):
        dispatch_wave(*args)
    assert calls.count('build') == 1
    assert not (args[0] / 'lab-report.json').exists()
    mailbox = Mailbox(args[0] / 'wave-lab' / 'mailbox')
    rid, = mailbox.requests()
    assert mailbox.thread(rid)['state'] == 'failed'
    assert default_dispatcher().status()['active_leases'] == {}


@pytest.mark.parametrize('mismatch_tier', [1])
def test_unmeasured_tier_is_explicitly_skipped_in_manager_report(wave, mismatch_tier):
    args, _ = wave
    _, _, _, receipt = dispatch_wave(*args)
    mailbox = Mailbox(args[0] / 'wave-lab' / 'mailbox')
    report = mailbox.latest(receipt['request_id'], 'report')['body']
    assert report['outcome'] == 'partial'
    assert {row['test_id'] for row in report['not_run']} == {'stock-tier2', args[3][0]['id'] + '-tier2'}
    assert {row['arm']: row['verdict'] for row in report['checks']} == {'stock': 'pass', args[3][0]['id']: 'fail'}


def test_paired_wave_and_both_registered_sparks_run_from_one_queue(wave, store, cluster, spark, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from jiuwenswarm.factory import lab_device

    args, _ = wave
    manager, api, workers = cluster
    dispatcher = default_dispatcher(spark_mailbox=api, factory_home=store.home)
    jobs = [enqueue(dispatcher, name, profile=SPARK, payload=spark[2]) for name in ('first', 'second', 'waiting')]
    building, release = Event(), Event()
    build = bluezone_wave_worker.lab_python

    def hold_build(*params, **kwargs):
        building.set()
        assert release.wait(15)
        return build(*params, **kwargs)

    monkeypatch.setattr(bluezone_wave_worker, 'lab_python', hold_build)
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(dispatch_wave, *args)
        try:
            assert building.wait(10)
            # The other workers see both Bluezone UUIDs held, even with an idle driver.
            for name, gpu in (('pc-a', GPU0), ('pc-b', GPU1)):
                monkeypatch.setenv('FACTORY_LAB_NATIVE_GPU_DEVICE', gpu)
                monkeypatch.setattr(lab_device, '_query', lambda query, pin: f'{pin}, 16000, 0' if 'uuid' in query else '')
                device = lab_device.sample(BLUEZONE, None)
                assert device['busy']
                workers[name].publish_device(device)
            for job in jobs:
                sent = dispatcher.dispatch_next(target_profile=SPARK)
                assert sent.job_id == job.job_id and sent.receipt['manager_sequence']
            manager.dispatcher.tick()
            pending = api.delivery_queue_snapshot()['pending']
            assert [row['target_id'] for row in pending] == ['spark-a', 'spark-b', None]
            leases = dispatcher.status()['active_leases'][BLUEZONE]
            assert set(leases) == {GPU0, GPU1}
        finally:
            release.set()
        receipt = running.result(timeout=10)[-1]
    assert set(leases.values()) == {receipt['job_id']}
    assert dispatcher.status()['active_leases'] == {}
    assert dispatcher.status()['targets'][SPARK]['manager_jobs'] == 3


def test_release_window_failure_preserves_gate_reason(wave, monkeypatch):
    from jiuwenswarm.factory.release_gate import contract, deployment

    args, _ = wave
    handoff = args[-1]
    handoff['scope'] = {}
    args[3][0]['release_scope'] = {}

    def expired(*args, **kwargs):
        raise contract.GateError('pending', 'gpu_clearance_required')

    monkeypatch.setattr(deployment, 'check_window', expired)
    with pytest.raises(contract.GateError, match='gpu_clearance_required'):
        dispatch_wave(*args, release={'m2_sha': 'c' * 40})
    assert default_dispatcher().status()['active_leases'] == {}


def test_cockpit_checks_report_against_attempt_and_leaderboard(wave, monkeypatch):
    import sys

    args, _ = wave
    root = args[0]
    attempt = 'attempt-' + 'c' * 32
    args[-1]['attempt_id'] = attempt
    handoff, board, _, receipt = dispatch_wave(*args)
    spec = dict(target_profile=BLUEZONE, iteration=1, attempt_id=attempt)
    campaign = dict(campaign_id=handoff['continuous_campaign_id'])
    request = dict(spec, **campaign, wave_id=root.name, parent=None)
    gui_wave_executor.write_json(root / 'wave-request.json', request)
    result = dict(request, status='completed', winner=gui_wave_executor._winner(handoff, board),
                  lab_dispatch=receipt, report_sha256=receipt['report_sha256'])
    # Isolate Cockpit's subprocess boundary from scheduling. Return the real Agent receipt.
    command = (sys.executable, '-c', 'import pathlib,sys; pathlib.Path(sys.argv[-1]).write_text(sys.argv[1])',
               json.dumps(result))
    monkeypatch.setattr(gui_wave_executor, 'BUILTIN_WORKER', command)
    executor = gui_wave_executor.WaveExecutor(root.parent)

    def run():
        gui_wave_executor.write_json(root / 'wave-result.json', dict(status='awaiting_lifecycle', wave_id=root.name))
        return executor.run(campaign, 1, spec, command)

    assert run()['best_candidate_id'] == args[3][0]['id']
    path = root / f'{root.name}-leaderboard.json'
    path.write_bytes(path.read_bytes() + b' ')
    with pytest.raises(ValueError, match='retained wave evidence'):
        run()
