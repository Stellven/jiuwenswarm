"""Bluezone managed sweep and acceptance separation. GPU-independent."""
from __future__ import annotations

from contextlib import nullcontext
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import struct
import sys
import tarfile
import threading
from types import SimpleNamespace

import pytest

from jiuwenswarm.factory import (
    bluezone_resident as resident, bluezone_screen as screen, cdr_fast_build, engineering_report, gui_kernel_profile,
    gui_wave_executor as executor, gui_wave_lab as lab, lab_build,
)


def _stream(monkeypatch, events):
    requests = []

    def respond(req, timeout):
        requests.append(json.loads(req.data))
        return BytesIO(b''.join(b'data: ' + json.dumps(e).encode() + b'\n' for e in events))

    monkeypatch.setattr(screen.HTTP, 'open', respond)
    return requests


def _events():
    return [dict(content='X', tokens=[1]), dict(content='Y', tokens=[4]),
            dict(stop=True, stop_type='limit', tokens_predicted=2,
                 timings={'predicted_n': 2, 'predicted_per_second': 8.0})]


def test_one_stream_includes_ids_content_and_native_timings(monkeypatch):
    events = _events()
    events[-1]['timings'].update(draft_n=7, draft_n_accepted=3)
    requests = _stream(monkeypatch, events)
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: pytest.fail('duplicate completion'))
    row = lab._completion('http://localhost', lab.WORKLOADS[0], single=True)
    assert len(requests) == 1 and requests[0]['stream'] and requests[0]['return_tokens']
    assert not requests[0]['cache_prompt']
    assert lab._signature(row) == ([1, 4], 'XY', 'limit')
    assert row['client_decode_tok_s'] == row['decode_tok_s'] > 0
    assert row['ttft_ms'] > 0 and row['itl_p95_ms'] > 0
    assert row['server_decode_tok_s'] == 8.0
    assert (row['draft_n'], row['draft_n_accepted']) == (7, 3)
    assert screen.draft_counts({}) == {}
    with pytest.raises(ValueError):
        screen.draft_counts(dict(draft_n=2, draft_n_accepted=3))


def test_only_the_screen_warmup_uses_32_tokens(monkeypatch):
    calls = []

    def respond(endpoint, payload, timeout):
        calls.append(payload['n_predict'])
        return dict(content='ok', tokens=[3], stop=True, stop_type='eos', timings={'predicted_per_second': 1})

    monkeypatch.setattr(lab, '_fetch', respond)
    for single in (True, False):
        lab._completion('http://localhost', lab.WORKLOADS[0], warmup=True, single=single)
    assert calls == [32, 16]


@pytest.mark.parametrize('change', ['truncated', 'missing_stop', 'negative', 'missing_id', 'wrong_count'])
def test_malformed_stream_never_earns_a_retry_as_a_valid_sample(monkeypatch, change):
    events = _events()
    if change == 'truncated':
        events[-1]['truncated'] = True
    elif change == 'missing_stop':
        events.pop()
    elif change == 'negative':
        events[0]['tokens'] = [-1]
    elif change == 'missing_id':
        events[1].pop('tokens')
    else:
        events[-1]['tokens_predicted'] = 3
    _stream(monkeypatch, events)
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: pytest.fail('masked invalid evidence'))
    with pytest.raises(ValueError):
        lab._completion('http://localhost', lab.WORKLOADS[0], single=True)


def test_incomplete_timing_uses_checked_legacy_pair(monkeypatch):
    events = _events()
    del events[-1]['timings']
    requests = _stream(monkeypatch, events)
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: dict(
        content='XY', tokens=[1, 4], stop=True, stop_type='limit', timings={'predicted_per_second': 9}))
    result = lab._completion('http://localhost', lab.WORKLOADS[0], single=True)
    assert result['sampling'] == 'legacy_fallback' and len(requests) == 2
    assert result['tokens'] == [1, 4]


@pytest.mark.parametrize('path', ['screen', 'paired', 'fallback'])
@pytest.mark.parametrize('widths', [(1,) * 32, (4,) * 8, (3, 7, 2, 20)])
def test_token_rate_uses_verified_tokens_after_first_arrival(monkeypatch, path, widths):
    ids = list(range(32))
    events, ticks, count = [], [0.0], 0
    for width in widths:
        events.append(dict(content='x' * width, tokens=ids[count:count + width]))
        count += width
        ticks.append(count / 100)
    ticks.append(ticks[-1])
    events.append(dict(stop=True, stop_type='limit', tokens_predicted=32,
                       timings={} if path == 'fallback' else dict(predicted_n=32, predicted_per_second=150)))
    requests = _stream(monkeypatch, events)
    clock = iter(ticks * 2)
    monkeypatch.setattr(screen, 'time', SimpleNamespace(monotonic=lambda: next(clock)))
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: dict(
        content='x' * 32, tokens=ids, stop=True, stop_type='limit', timings={'predicted_per_second': 150}))
    row = lab._completion('http://localhost', lab.WORKLOADS[0], single=path != 'paired', record_drafts=True)
    assert len(requests) == (2 if path == 'fallback' else 1)
    assert row['decode_tok_s'] == pytest.approx(100)
    assert row['server_decode_tok_s'] == 150
    assert row['stream_events'] == len(widths) and row['first_event_tokens'] == widths[0]
    assert row['decode_seconds'] == pytest.approx((32 - widths[0]) / 100)
    assert row['ttft_ms'] == pytest.approx(10 * widths[0])


@pytest.mark.parametrize('single', [False, True])
def test_one_chunk_or_zero_elapsed_has_no_timing_verdict(monkeypatch, single):
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: dict(
        content='XY', tokens=[1, 4], stop=True, stop_type='limit', timings={'predicted_per_second': 9}))
    monkeypatch.setattr(screen, 'time', SimpleNamespace(monotonic=lambda: 1.0))
    for events in (_events(), [dict(content='XY', tokens=[1, 4]), _events()[-1]]):
        _stream(monkeypatch, events)
        with pytest.raises(ValueError, match='arrivals'):
            lab._completion('http://localhost', lab.WORKLOADS[0], single=single)


def test_paired_stream_must_match_token_ids_even_when_text_matches(monkeypatch):
    _stream(monkeypatch, _events())
    monkeypatch.setattr(lab, '_fetch', lambda *a, **k: dict(
        content='XY', tokens=[1, 9], stop=True, stop_type='limit', timings={'predicted_per_second': 9}))
    with pytest.raises(ValueError, match='differs'):
        lab._completion('http://localhost', lab.WORKLOADS[0])


def test_shared_stock_has_three_independently_measured_references():
    calls = []

    def stage(tier, single):
        calls.append((tier, single))
        return {'marker': tier}

    refs = screen.stock_references(stage)
    assert calls == [('screen', True), (1, False), (2, False)]
    assert [refs[str(k)]['samples']['marker'] for k in ('screen', 1, 2)] == ['screen', 1, 2]


@pytest.mark.parametrize('arm', [
    {'env': {'LD_PRELOAD': '1'}}, {'env': {'LLAMA_MAMBA_BLOCK_FUSE': 'yes'}},
    {'args': ['--model', 'other']}, {'args': ['--port', '8000']}, {'args': ['--batch-size']},
    {'args': ['--batch-size', '0']}, {'args': ['--flash-attn', 'on', '--flash-attn', 'off']},
])
def test_invalid_arm_cannot_modify_driver(arm):
    with pytest.raises(ValueError):
        screen.arm_runtime(arm)


def test_custody_keeps_distinct_runtime_arms_and_respects_the_gate(tmp_path, monkeypatch):
    from jiuwenswarm.factory import lab_manager, lab_packaging

    source = dict(base_commit='1' * 40, head_tree='2' * 40, base_bundle='base.git')
    meta = tmp_path / 'source.json'
    meta.write_text(json.dumps(dict(schema=lab_build.SOURCE, recipe='source-only', source=source)))
    bundle = tmp_path / 'bundle.tar'
    with tarfile.open(bundle, 'w') as archive:
        archive.add(meta, arcname='source.json')
    artifact = dict(location=bundle.name, sha256=lab_build.sha256_file(bundle))
    arms = {f'r{i}': dict(subject='src', args=['--batch-size', str(size)], env={})
            for i, size in enumerate((16, 32, 16))}
    package = dict(
        contract=dict(document=dict(arms=[dict(id=name, role='candidate') for name in arms])),
        subjects=dict(src=dict(kind='source', identity=dict(source, artifact_id='source'))),
        lab_task=dict(arms=arms, extensions={
            lab_packaging.WAVE_COMPARISON_EXTENSION: {'gate_policy': 'quality_non_inferiority'}}))
    store = SimpleNamespace(home=tmp_path, get_task=lambda task: {},
                            read=lambda *args: {'values': {'package_id': 'admitted'}},
                            artifact_bytes=lambda *args: json.dumps(package).encode(),
                            read_artifact=lambda *args: artifact)
    monkeypatch.setattr(lab_manager, 'custody_receipt', lambda *args: 'receipt')
    nodes = [dict(kind='deliver', state='done', evidence_ids=['receipt'], node_id='node')]
    rows = executor._delivery_sources(store, 'task', nodes)
    assert len(rows) == 3 and len({screen.delivery_key(row) for row in rows}) == 2
    assert all(row['gate_policy'] == 'quality_non_inferiority' for row in rows)
    assert screen.launch(rows[1]['runtime'])[0] == ['--batch-size', '32']
    arms['r1'].update(env={'GGML_CUDA_GRANITE_SSM_DECODE': '1'}, activation_markers=['SSM active'])
    standard = executor._delivery_sources(store, 'task', nodes)
    runtime = standard[1]['runtime']
    assert runtime['activation_markers'] == ['SSM active']
    cmd, env = lab._server(tmp_path / 'llama-server', dict(model=meta, cuda=tmp_path), 'left', 'localhost', runtime)
    assert cmd[-2:] == ['--batch-size', '32'] and env['GGML_CUDA_GRANITE_SSM_DECODE'] == '1'
    candidates = [dict(row, id=f'candidate-{i}') for i, row in enumerate(standard)]
    assert len(executor._unique_launches(candidates)[0]) == 2
    arms['r0']['env'] = {'LD_PRELOAD': 'untrusted'}
    with pytest.raises(ValueError, match='environment'):
        executor._delivery_sources(store, 'task', nodes)
    arms.clear()
    for batch in (2, 4, 6, 8):
        args, env = screen.launch(dict(speculation=dict(mode='ngram-cache', batch=batch)))
        arms[f'b{batch}'] = dict(subject='src', args=args, env=env)
    package['contract']['document']['arms'] = [dict(id=name, role='candidate') for name in arms]
    rows = executor._delivery_sources(store, 'task', nodes)
    assert [r['runtime']['speculation']['batch'] for r in rows] == [2, 4, 6, 8]
    assert len({screen.delivery_key(row) for row in rows}) == 4


@pytest.mark.parametrize('mode', ['ngram-mod', 'ngram-simple', 'ngram-map-k', 'ngram-cache'])
@pytest.mark.parametrize('batch', range(2, 9))
def test_pinned_ngram_arm_roundtrip(mode, batch):
    runtime = {'speculation': dict(mode=mode, lookup=4, batch=batch)}
    args, env = screen.launch(runtime)
    arm = dict(args=args, env=env)
    assert screen.arm_runtime(arm) == runtime
    assert screen.launch(screen.merged_runtime({}, screen.arm_runtime(arm))) == (args, env)
    with pytest.raises(ValueError):
        screen.arm_runtime(dict(arm, env=dict(env, LLAMA_M6_MAMBA_SPEC_BATCH='999')))


@pytest.mark.parametrize('batch', [None, '1', '9', '02', '-2', 2, 'Ⅵ', ''])
def test_cache_requires_canonical_batch(batch):
    env = {} if batch is None else {'LLAMA_M6_MAMBA_SPEC_BATCH': batch}
    with pytest.raises(ValueError, match='batch'):
        screen.arm_runtime(dict(args=['--spec-type', 'ngram-cache'], env=env))


def test_only_unique_effective_launches_can_take_finalist_slots(lab_run):
    run, candidates, calls = lab_run
    defaults = dict(switches={'LLAMA_MAMBA_BLOCK_FUSE': True})
    source = dict(base_commit='1' * 40, head_tree='2' * 40)
    rows = []
    for i, arm in enumerate([{}, {'env': {'LLAMA_MAMBA_BLOCK_FUSE': '1'}},
                             *[{'args': ['--batch-size', str(n)]} for n in (4, 8, 16)]]):
        rows.append(dict(candidates[i], source=source, arm=f'arm{i}',
                         runtime=screen.merged_runtime(defaults, screen.arm_runtime(arm))))
    unique, skipped = executor._unique_launches(rows)
    assert [r['id'] for r in unique] == ['id1', 'id3', 'id4', 'id5']
    assert skipped == [dict(id='id2', duplicate_of='id1', status='duplicate_runtime',
                            stage1_ok=None, parity=None, gpu_results={})]
    assert rows[1]['arm'] == 'arm1'
    run(unique)
    assert {call[0] for call in calls if call[2] == 2} == {1, 3, 4, 5}
    assert not any(call[0] == 2 for call in calls)
    assert screen.delivery_key(rows[0]) != screen.delivery_key(dict(rows[1], gate_policy='quality_non_inferiority'))
    assert screen.delivery_key(rows[0]) != screen.delivery_key(dict(rows[1], source=dict(source, head_tree='3' * 40)))
    a = dict(rows[0], runtime=dict(speculation=dict(mode='ngram-cache', batch=4)))
    b = dict(rows[1], runtime=dict(speculation=dict(mode='ngram-cache', batch=4, lookup=8, exact=False)))
    assert screen.delivery_key(a) == screen.delivery_key(b)


def test_switches_keep_same_source_distinct_and_reach_profile(tmp_path, monkeypatch):
    base = {'base_commit': '1' * 40, 'head_tree': '2' * 40}
    defaults = {'speculation': {'mode': 'ngram-mod', 'batch': 4},
                'switches': {'LLAMA_MAMBA_BLOCK_FUSE': True}}
    arm = screen.arm_runtime(dict(env={'LLAMA_MAMBA_BLOCK_FUSE': '0'}, args=['--batch-size', '512']))
    one = dict(source=base, id='one', bundle=tmp_path / 'one', runtime={})
    one['bundle'].write_bytes(b'source')
    one['bundle_sha256'] = lab_build.sha256_file(one['bundle'])
    two = dict(one, runtime=arm, id='two')
    assert screen.delivery_key(one) != screen.delivery_key(two)
    assert screen.delivery_key(two) != screen.delivery_key(dict(two, gate_policy='quality_non_inferiority'))
    runtime = screen.merged_runtime(defaults, arm)
    command, env = gui_kernel_profile._command(Path('bin/llama-server'), dict(
        model='weights', cuda=Path('cuda')), 'card', runtime)
    assert env['LLAMA_MAMBA_BLOCK_FUSE'] == '0' and env['CUDA_VISIBLE_DEVICES'] == 'card'
    assert '--spec-type' in command and command[-2:] == ['--batch-size', '512']
    assert defaults['switches']['LLAMA_MAMBA_BLOCK_FUSE']
    builds = tmp_path / 'builds'
    cache = builds / 'warm'
    app = cache / 'app'
    app.mkdir(parents=True)
    binary = app / 'llama-server'
    binary.write_bytes(b'built')
    calls = []

    def build(module, args, **kwargs):
        calls.append(args)
        return dict(base, app=str(app), executable_sha256=lab_build.sha256_file(binary),
                    status='succeeded', image_built=False, runtime=defaults)

    monkeypatch.setattr(executor, 'lab_python', build)
    reused = {}
    args = builds, cache, tmp_path, 'managed', reused
    first, exe1 = executor._stage_build(one, *args)
    first['runtime'] = {}
    second, exe2 = executor._stage_build(two, *args)
    assert len(calls) == 1 and exe1 == exe2 and second['reused_from'] == 'one'
    assert second['runtime'] == defaults
    exe1.write_bytes(b'changed')
    with pytest.raises(ValueError, match='differs'):
        executor._stage_build(two, *args)


@pytest.fixture
def lab_run(tmp_path, monkeypatch):
    calls = []
    binary = tmp_path / 'llama-server'
    binary.write_bytes(b'baseline')
    model = tmp_path / 'misleading-Q2_K.gguf'
    key = b'general.file_type'
    model.write_bytes(b'GGUF' + struct.pack('<IQQQ', 3, 0, 1, len(key)) + key + struct.pack('<II', 4, 15))
    inputs = dict(model=model, stock=binary)
    gpus = {'left': '0', 'right': '1'}
    monkeypatch.setattr(lab, 'gpu_locks', lambda _gpus: nullcontext())
    contenders = []
    for i in range(1, 33):
        exe = tmp_path / str(i)
        exe.write_text(str(i))
        contenders.append(dict(binary=exe, id=f'id{i}', executable_sha256=lab_build.sha256_file(exe),
                               runtime={'launch': {'--batch-size': str(i)}}, gate_policy='bit_exact'))
    contenders[-1]['gate_policy'] = 'quality_non_inferiority'

    def measure(exe, inputs, gpu, device, tier, limit, runtime=None, libraries=None, single=False, resident=None):
        i = 0 if exe == binary else int(exe.name)
        calls.append((i, gpu, tier, single, runtime))
        if 'server_log' in inputs:
            inputs['server_log'].write_text(f'candidate {i} active on {gpu}\n')
        if i == 30 and gpu == 'left':
            raise RuntimeError('missing GPU')
        if tier in (screen.REFERENCES, screen.FORMAL_REFERENCES):
            assert i == 0 and not single and not runtime
            return screen.stock_references(lambda t, s: sample_stage(i, gpu, t),
                                           include_screen=tier == screen.REFERENCES), 10
        if resident:
            _, candidate = resident
            assert candidate['id'] == f'id{i}'
            visit = sum(1 for c in calls if c[:2] == (i, gpu))
            return sample_stage(i, gpu, tier), 10, dict(
                session=i, driver_sha256=candidate['resident']['driver_sha256'], loads=1,
                contexts=visit, resets=visit, load_ms=100 if visit == 1 else 0)
        return sample_stage(i, gpu, tier), 10

    def sample_stage(i, gpu, tier):
        short = tier == screen.SCREEN
        data = {}
        for w in screen.probes(lab.WORKLOADS) if short else lab.WORKLOADS:
            if not short and w['tier'] > tier:
                continue
            count = 16 if short and i == 29 else w['n_predict']
            token = int(gpu == 'right' and i in (31, 32))
            speed = 100 + i if short else 400 - i
            sample = dict(tokens=[token] * count, text='identical', stop_type='limit', decode_tok_s=speed,
                          server_decode_tok_s=speed, client_decode_tok_s=speed,
                          itl_p95_ms=1, ttft_ms=2)
            data[w['id']] = [sample] * (1 if short else tier)
        return data

    monkeypatch.setattr(lab, '_measure_on_gpu', measure)

    def run(candidates, enabled=True, *, reuse=False):
        return lab.benchmark(tmp_path, inputs, gpus, candidates, 100, fast_screen=enabled, resident=reuse)

    return run, contenders, calls


def test_32_combos_separate_screens_from_formal_results(tmp_path, lab_run):
    run, contenders, calls = lab_run
    results = run(contenders)
    rows = {r['id']: r for r in results}
    assert len(rows) == 33
    assert len([c for c in calls if c[2] == 'screen' and c[3]]) == 64
    assert [c[2] for c in calls if not c[0]] == [screen.REFERENCES] * 2
    assert not any(c[3] for c in calls if c[2] in (1, 2))
    assert all(c[4] == contenders[c[0] - 1]['runtime'] for c in calls if c[0])
    assert rows['id32']['status'] == 'quality_pending' and rows['id32']['parity'] is None
    assert all(r['parity'] is None for r in rows['id32']['gpu_results']['screen'])
    assert rows['id31']['status'] == 'screen_failed' and not rows['id31']['screen_ok']
    assert rows['id30']['status'] == rows['id29']['status'] == 'screen_error'
    assert rows['id1']['status'] == 'screened_out' and rows['id1']['screen_ok']
    assert rows['id1']['stage1_ok'] is None and rows['id1']['parity'] is None
    assert set(rows['id1']['gpu_results']) == {'screen'}
    assert not (tmp_path / 'lab/id1-tier1.json').exists()
    doc = executor.read_object(tmp_path / 'lab/screening.json')
    assert doc['selected'] == [f'id{i}' for i in range(28, 20, -1)]
    assert rows['id28']['status'] == 'tier1_only' and rows['id28']['parity'] is None
    assert rows['id28']['stage1_ok'] and 'tier2' not in rows['id28']['gpu_results']
    handoff = dict(fast_screen=True, gpu_ids=['left', 'right'], vram_limit_mib=100,
                   deliveries=[dict(combo_id=r['id'], gate_policy=r['gate_policy']) for r in contenders])
    ranked = executor._ranked(handoff, dict(results=results))
    assert [r['id'] for r in ranked] == ['id21', 'id22', 'id23', 'id24']
    assert ranked[0]['decode_tok_s'] == 379
    for name in ('id1', 'id31', 'id32'):
        cand = engineering_report.Candidate('wave', 'board', name, rows[name], {}, False, False)
        assert not cand.eligible and cand.decode is None
    broken = deepcopy(ranked[0])
    broken['gpu_results']['screen'].pop()
    assert not executor._ranked(handoff, dict(results=[broken]), allow_empty=True)

    from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter
    executor.write_json(tmp_path / 'wave-handoff.json', dict(
        handoff, target_profile='bluezone-sm89', campaign_id=tmp_path.name, model='Granite'))
    executor.write_json(tmp_path / 'leaderboard.json', dict(results=results))
    adapter = FactoryLoopAdapter(extra_store_dirs=[tmp_path])
    wave, = adapter._scan_cdr_waves()['waves']
    cockpit = {row['id']: row for row in wave['candidates']}
    assert cockpit['id1']['screen_status'] == 'screened_out'
    assert not cockpit['id1']['eligible'] and cockpit['id1']['parity'] is None
    assert cockpit['id31']['screen_status'] == 'screen_failed'
    assert cockpit['id32']['screen_status'] == 'quality_pending'
    assert cockpit['id25']['screen_status'] == 'tier1_only' and not cockpit['id25']['eligible']
    assert cockpit['id21']['screen_status'] == 'certified'
    report = adapter.wave_cdr_report(wave['wave_id'])
    matrix = {row['combo_id']: row for row in report['matrix']}
    assert matrix['id1']['status'] == 'screened_out' and matrix['id1']['parity'] is None
    assert matrix['id21']['actual_tok_s'] == 379


def test_all_screened_out_cannot_create_a_winner(lab_run):
    run, contenders, calls = lab_run
    rows = run(contenders[-4:])
    assert len(rows) == 4 and all(call[2] == 'screen' for call in calls if call[0])
    assert all('decode_tok_s' not in row for row in rows)


@pytest.mark.parametrize('mode,dispatches,minutes', [
    ('resident', 12, 16), ('screen', 32, 44), ('all_out', 4, 4),
])
def test_usage_survives_ledger_roundtrip_without_inventing_scores(tmp_path, lab_run, mode, dispatches, minutes):
    run, contenders, _ = lab_run
    if mode == 'all_out':
        contenders = contenders[-4:]
    if mode == 'resident':
        # Last arm has a quality policy and performs no work without a screen.
        contenders = [dict(c, resident={'driver_sha256': 'b' * 64}, runtime_libraries={})
                      for c in [*contenders[:12], contenders[-1]]]
    results = run(contenders, mode != 'resident', reuse=mode == 'resident')
    for result in results:
        for samples in result['gpu_results'].values():
            for sample in samples:
                sample['gpu_seconds'] = 30
    diagnostic = mode == 'all_out'
    capsule, charged = _ledger_roundtrip(tmp_path, contenders, results, fast_screen=mode != 'resident',
                                         resident=mode == 'resident', diagnostic=diagnostic)
    assert capsule['dispatches'] == dispatches and capsule['gpu_minutes_spent'] == minutes
    assert capsule['measured_waves'] == int(not diagnostic)
    for result in results:
        if result.get('status') in screen.UNRANKED and result['gpu_results']:
            receipt = charged[result['id']]
            assert receipt['parity_passed'] is receipt['control_tok_s'] is receipt['candidate_tok_s'] is None
            assert 'device_pairs' not in receipt
            assert receipt['gpu_minutes'] == len(result['gpu_results'])


def _ledger_roundtrip(tmp_path, contenders, results, *, fast_screen, resident, diagnostic):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import plan_catalog
    from jiuwenswarm.factory.store import Store

    alias = dict(id='alias', status='duplicate_runtime', duplicate_of=contenders[0]['id'],
                 stage1_ok=None, parity=None, gpu_results={})
    results = [*results, alias]
    spec = dict(campaign_id='crun-123456abcdef', iteration=1, target_profile='bluezone-sm89')
    wave = tmp_path / executor.wave_id(spec['campaign_id'], 1)
    wave.mkdir()
    home = executor._campaign_home(wave, spec)
    release = Host(home / 'ccstore').prepare(plan_catalog.CCS / 'cuda_op_timer')
    with Store(home) as store:
        store.create_task(dict(task_id='task', objective='Account for attributable managed measurements'))
    owner = dict(home=home, task_id='task', node_id='integrate', cc_id='profiler.cuda_op_timer', release=release)
    deliveries = [dict(id=r['id'], cc_scorecard_owner=owner, executable_sha256='a' * 64)
                  for r in results if r.get('role') != 'baseline']
    handoff = dict(gpu_ids=['left', 'right'], vram_limit_mib=100, fast_screen=fast_screen,
                   resident=resident, deliveries=[
                       dict(combo_id=c['id'], gate_policy=c['gate_policy'], resident=c.get('resident'))
                       for c in contenders])
    board = dict(results=results)
    if diagnostic:
        assert not executor._ranked(handoff, board, allow_empty=True)
    score = executor._update_cc_scorecard(wave, spec, deliveries, results, certified=not diagnostic,
                                          diagnostic=diagnostic, handoff=handoff, board=board)
    history = executor._wave_receipt_history(wave, dict(spec, iteration=2))
    assert executor.read_object(wave / 'cc-wave-receipts.json')['dispatches'] == history
    charged = {row['dispatch_id']: row for row in history}
    assert len(charged) == len(history)
    assert set(charged) == {r['id'] for r in results if r['gpu_results'] and r.get('role') != 'baseline'}
    return score['capsules'][release], charged


@pytest.mark.parametrize('fast_screen, failed_tier, minutes', [
    (False, 1, 0.5), (False, 2, 1.5), (True, 1, 0.7), (True, 2, 1.7),
])
@pytest.mark.parametrize('failure', ['timeout', 'empty_timeout', 'mismatch'])
def test_diagnostic_wave_charges_formal_failure_once(tmp_path, lab_run, monkeypatch, fast_screen,
                                                     failed_tier, minutes, failure):
    run, contenders, _ = lab_run
    candidate = dict(contenders[0], resident={'driver_sha256': 'b' * 64}, runtime_libraries={})
    measure = lab._measure_on_gpu

    def fail_one_gpu(exe, inputs, gpu, device, tier, *args, **kwargs):
        affected = exe == candidate['binary'] and gpu == 'left' and tier == failed_tier
        if affected and failure != 'mismatch':
            raise TimeoutError('measurement timed out' if failure == 'timeout' else '')
        measured = measure(exe, inputs, gpu, device, tier, *args, **kwargs)
        if affected:
            next(iter(measured[0].values()))[0]['tokens'][0] = 9
        return measured

    monkeypatch.setattr(lab, '_measure_on_gpu', fail_one_gpu)
    results = run([candidate], fast_screen, reuse=True)
    result = next(row for row in results if row['id'] == candidate['id'])
    stages = result['gpu_results']
    left, right = stages[f'tier{failed_tier}']
    assert ('error' in left) == (failure != 'mismatch')
    assert left['parity'] is False and right['parity'] is True
    # Distinct per-device costs catch both dropped stages and double charges.
    seconds = {'screen': (5, 7), 'tier1': (13, 17), 'tier2': (23, 37)}
    for stage, samples in stages.items():
        for sample, duration in zip(samples, seconds[stage], strict=True):
            assert sample['gpu_seconds'] >= 0
            sample['gpu_seconds'] = duration

    capsule, charged = _ledger_roundtrip(tmp_path, [candidate], results, fast_screen=fast_screen,
                                         resident=True, diagnostic=True)
    assert capsule['dispatches'] == 1 and capsule['gpu_minutes_spent'] == minutes
    assert capsule['measured_waves'] == 0 and capsule['best_speedup'] is None
    receipt = charged[candidate['id']]
    assert receipt['build_passed'] is True and receipt['gpu_minutes'] == minutes
    assert receipt['parity_passed'] is (False if failure == 'mismatch' else None)
    assert receipt['control_tok_s'] is receipt['candidate_tok_s'] is None
    assert 'device_pairs' not in receipt


def test_disagreeing_stock_controls_abort_before_any_candidate(lab_run, monkeypatch):
    run, contenders, calls = lab_run
    controls = screen.stock_references

    def damaged(measure, **kwargs):
        values = controls(measure, **kwargs)
        values['1']['samples']['code_gen'][0]['tokens'][0] = 123
        return values

    monkeypatch.setattr(screen, 'stock_references', damaged)
    with pytest.raises(RuntimeError, match='differ across stages'):
        run(contenders)
    assert all(not call[0] for call in calls)


def test_resident_staging_links_once_and_rejects_untrusted_slots(tmp_path, monkeypatch):
    base = dict(base_commit='1' * 40, head_tree='2' * 40)
    row = dict(source=base, id='one', bundle=tmp_path / 'bundle')
    row['bundle'].write_bytes(b'source')
    row['bundle_sha256'] = lab_build.sha256_file(row['bundle'])
    builds = tmp_path / 'builds'
    cache = builds / '.warm-cache'
    slot = cache / 'slots' / ('a' * 20)
    app = slot / 'app'
    app.mkdir(parents=True)
    binary = app / 'llama-server'
    binary.write_bytes(b'base')
    binary.chmod(0o755)
    receipt = dict(base, app=str(app), slot=slot.name, executable_sha256=lab_build.sha256_file(binary),
                   status='succeeded', image_built=False)
    monkeypatch.setattr(executor, 'lab_python', lambda *args, **kw: dict(receipt))
    links = []

    def stage(build, source, dest):
        links.append((build, source, dest))
        return dict(driver_sha256='d' * 64)

    monkeypatch.setattr(resident, 'stage_driver', stage)
    args = builds, cache, tmp_path, 'managed', {}
    first, binary1 = executor._stage_build(row, *args, resident=True)
    second, binary2 = executor._stage_build(dict(row, id='two'), *args, resident=True)
    assert binary1 == binary2 and first['resident'] == second['resident']
    assert first['tree_cache_hit'] is False and second['tree_cache_hit'] is True
    assert binary1 == builds / '.resident' / base['base_commit'] / 'by-tree' / base['head_tree'] / 'llama-server'
    assert len(links) == 1 and links[0][0] == slot and links[0][2] == builds / '.one/driver'
    with pytest.raises(ValueError, match='Unadmitted'):
        executor._stage_build(dict(row, id='three'), *args[:-1], {}, resident=True)
    receipt['slot'] = '../../outside'
    with pytest.raises(ValueError, match='slot'):
        changed = dict(base, head_tree='3' * 40)
        executor._stage_build(dict(row, id='four', source=changed), *args[:-1], {}, resident=True)


def test_bad_visit_closes_its_session_and_both_cards_close_on_abort(monkeypatch):
    arm = dict(binary=Path('app/llama-server'), executable_sha256='b',
               resident=dict(driver_sha256='c'), runtime_libraries={})
    closed = []
    monkeypatch.setattr(resident, '_close', lambda worker: closed.append(worker) if worker else None)
    monkeypatch.setattr(resident, '_read', lambda *a: dict(receipt=dict(
        loads=1, contexts=1, resets=0, load_ms=100)))
    worker = SimpleNamespace(stdin=BytesIO(), stdout=None)
    with pytest.raises(RuntimeError, match='abort'):
        with resident.sessions(['left', 'right'], True) as pool:
            card = pool.cards['left']
            card.process, card.key = worker, resident.group_key(arm)
            pool.cards['right'].process = 'right'
            with pytest.raises(ValueError, match='lifecycle'):
                card.measure(arm, {}, 'left', '0', 1)
            assert card.process is None and card.key is None and closed == [worker]
            raise RuntimeError('abort')
    assert closed == [worker, 'right']


def test_resident_logs_stay_with_their_visit(tmp_path, monkeypatch):
    binary = tmp_path / 'llama-server'
    binary.write_bytes(b'candidate')
    driver = tmp_path / resident.DRIVER
    driver.write_bytes(b'driver')
    candidate = dict(binary=binary, executable_sha256=lab_build.sha256_file(binary), runtime_libraries={},
                     resident=dict(driver_sha256=lab_build.sha256_file(driver)))
    worker = """
import json, sys
for visit, line in enumerate(sys.stdin, 1):
    print('visit', visit, file=sys.stderr, flush=True)
    receipt = dict(loads=1, contexts=visit, resets=visit, load_ms=1 if visit == 1 else 0)
    print(json.dumps(dict(samples={}, receipt=receipt)), flush=True)
"""
    monkeypatch.setattr(resident, 'verify_libraries', lambda *args: None)
    monkeypatch.setattr(resident, 'lab_command', lambda *args, **kwargs: [sys.executable, '-c', worker])
    with resident.sessions(['left'], True) as pool:
        for tier in (1, 2):
            log = tmp_path / f'tier{tier}.log'
            inputs = dict(model=tmp_path / 'model', cuda=tmp_path, server_log=log)
            pool.cards['left'].measure(candidate, inputs, 'left', '0', tier)
            assert log.read_text() == f'visit {tier}\n'
        existing = tmp_path / 'tier1.log'
        monkeypatch.setattr(resident, '_read', lambda *args: (_ for _ in ()).throw(RuntimeError('read failed')))
        with pytest.raises(RuntimeError, match='read failed'):
            pool.cards['left'].measure(candidate, dict(model=tmp_path / 'model', cuda=tmp_path, server_log=existing),
                                       'left', '0', 1)


def test_residency_partitions_static_settings_and_reuses_last_group():
    def arm(name, lookup=4, batch=8, mode='ngram-mod'):
        return dict(binary='app/bin', executable_sha256='b', resident=dict(driver_sha256='c'),
                    runtime_libraries={'lib.so': 'x'}, id=name,
                    runtime=dict(speculation=dict(mode=mode, lookup=lookup, batch=batch)))

    first, switched, other = arm('a'), arm('b', 6), arm('c', batch=4)
    assert resident.group_key(first) == resident.group_key(switched)
    for item in (other, dict(first, binary='new/bin'), dict(first, runtime_libraries={'lib.so': 'y'}),
                 dict(first, resident=dict(driver_sha256='z')), arm('different', mode='ngram-simple')):
        assert resident.group_key(first) != resident.group_key(item)
    pool = resident.Sessions(['left', 'right'])
    assert pool.order([first, other, switched]) == [first, switched, other]
    pool.cards['left'].key = resident.group_key(other)
    assert pool.order([first, switched, other]) == [other, first, switched]


@pytest.mark.parametrize('damage', [dict(loads=2), dict(resets=0), dict(contexts=True),
                                    dict(load_ms=1), dict(load_ms=float('nan'))])
def test_resident_rejects_invalid_context_or_reload(damage):
    receipt = dict(loads=1, contexts=2, resets=2, load_ms=0.0)
    resident.validate_visit(receipt, 2)
    with pytest.raises(ValueError):
        resident.validate_visit({**receipt, **damage}, 2)


def test_resident_winner_needs_six_separate_visits_and_the_admitted_launcher(lab_run):
    run, contenders, _ = lab_run
    row = run(contenders[:1])[0]
    driver = 'b' * 64
    delivery = dict(combo_id=row['id'], resident=dict(driver_sha256=driver))
    handoff = dict(fast_screen=True, resident=True, gpu_ids=['left', 'right'], vram_limit_mib=100,
                   deliveries=[delivery])

    def ranked():
        return executor._ranked(handoff, dict(results=[row]), allow_empty=True)

    assert not ranked()
    for i, tier in enumerate(('screen', 'tier1', 'tier2'), 1):
        for sample in row['gpu_results'][tier]:
            sample['resident'] = dict(session=1, driver_sha256=driver, loads=1, contexts=i, resets=i,
                                      load_ms=600 if i == 1 else 0)
    assert ranked() == [row]
    sample['resident']['driver_sha256'] = 'f' * 64
    assert not ranked()
    sample['resident'].update(driver_sha256=driver, contexts=2, resets=2)
    assert not ranked()


@pytest.mark.parametrize('screened', [False, True])
def test_resident_full_tier1_is_independent_from_screening(lab_run, screened, tmp_path):
    run, contenders, calls = lab_run
    candidates = [dict(c, resident=dict(driver_sha256='b' * 64), runtime_libraries={})
                  for c in [*contenders[:12], contenders[-1]]]
    results = run(candidates, screened, reuse=True)
    rows = {r['id']: r for r in results}
    assert (tmp_path / 'lab/screening.json').exists() == screened
    assert [c[2] for c in calls if not c[0]] == [screen.REFERENCES if screened else screen.FORMAL_REFERENCES] * 2
    assert sum(c[2] == 1 for c in calls) == (16 if screened else 24)
    assert sum(c[2] == 2 for c in calls) == 8
    assert rows['id32']['status'] == 'quality_pending'
    assert rows['id12']['status'] == 'tier1_only' and rows['id12']['parity'] is None
    for name in ('id12', 'id32'):
        assert not engineering_report.Candidate('wave', 'board', name, rows[name], {}, False, False).eligible
        assert ('screen_ok' in rows[name]) == screened
    handoff = dict(fast_screen=screened, resident=True, gpu_ids=['left', 'right'], vram_limit_mib=100,
                   deliveries=[dict(combo_id=c['id'], resident=c['resident'], gate_policy=c['gate_policy'])
                               for c in candidates])
    ranked = executor._ranked(handoff, dict(results=results))
    start = 5 if screened else 1
    assert [r['id'] for r in ranked] == [f'id{i}' for i in range(start, start + 4)]
    del ranked[0]['gpu_results']['tier2'][0]['resident']
    assert len(executor._ranked(handoff, dict(results=results))) == 3


def test_legacy_wave_keeps_existing_stages(lab_run):
    run, contenders, calls = lab_run
    rows = run(contenders[:5], False)
    assert {c[2] for c in calls} == {1, 2}
    assert not any(c[3] for c in calls)
    assert len([r for r in rows if 'tier2' in r['gpu_results']]) == 5
    assert all('screen_ok' not in r for r in rows)
    skipped, = [r for r in rows if 'tier2' not in r['gpu_results']]
    assert skipped['stage1_ok'] and skipped['status'] == 'tier1_only' and skipped['parity'] is None
    sweep = json.loads((contenders[0]['binary'].parent / 'lab/sweep.json').read_bytes())
    assert sweep['resident'] is False and 'candidate_sessions' not in sweep


@pytest.mark.parametrize('screened', [False, True])
def test_wave_quant_comes_from_staged_gguf_header(lab_run, tmp_path, screened):
    run, contenders, _ = lab_run
    rows = run(contenders[:2], screened)
    assert {r['quant'] for r in rows} == {'Q4_K_M'}
    assert rows[-1]['id'] == 'stock-q4-k-m'
    assert json.loads((tmp_path / 'lab/inputs.json').read_text())['quant'] == 'Q4_K_M'


def test_filename_alone_cannot_pin_a_lab_quant(tmp_path):
    model = tmp_path / 'model-Q2_K.gguf'
    model.write_bytes(b'GGUF' + struct.pack('<IQQ', 3, 0, 0))
    with pytest.raises(ValueError, match='no verifiable quantization'):
        lab.staged_quant(model)


def test_marker_hits_are_scoped_to_the_candidate_and_gpu(lab_run, tmp_path):
    run, contenders, _ = lab_run
    for row in contenders[:2]:
        row['runtime']['activation_markers'] = ['candidate 1 active', 'on left']
    run(contenders[:2], False)
    for i in (1, 2):
        receipt = json.loads((tmp_path / f'lab/id{i}-tier1.json').read_text())
        assert set(receipt['server_logs']) == {'left', 'right'}
        for gpu, log in receipt['server_logs'].items():
            assert (tmp_path / 'lab' / log['file']).read_text() == f'candidate {i} active on {gpu}\n'
            assert log['activation_markers'] == {'candidate 1 active': i == 1, 'on left': gpu == 'left'}


def test_candidate_log_keeps_both_streams_out_of_driver_json(tmp_path, monkeypatch):
    from jiuwenswarm.factory import gui_wave_isolation

    # Exercise the actual measurement child and its stdout protocol without a GPU or a server.
    binary = tmp_path / 'llama-server'
    binary.write_text('#!/bin/sh\necho "kernel $LLAMA_MAMBA_BLOCK_FUSE"\necho diagnostics >&2\nexit 1\n')
    binary.chmod(0o700)
    monkeypatch.setattr(gui_wave_isolation, 'lab_command',
                        lambda module, args, **kw: [sys.executable, '-m', module, *map(str, args)])
    log = tmp_path / 'candidate.log'
    runtime = screen.arm_runtime(dict(env={'LLAMA_MAMBA_BLOCK_FUSE': '1'}))
    with pytest.raises(RuntimeError, match='exit=1'):
        lab.lab_python('jiuwenswarm.factory.gui_wave_lab',
                       ('measure', binary, 'model', tmp_path, 'left', '1', json.dumps(runtime)),
                       stderr_path=log, timeout=30)
    assert 'kernel 1' in log.read_text() and 'diagnostics' in log.read_text()


def test_cdr_paired_workers_keep_separate_parent_threads_and_drain_on_failure(monkeypatch):
    barrier = threading.Barrier(2, timeout=5)
    finished = threading.Event()
    closed = []
    monkeypatch.setattr(resident, '_close', lambda worker: closed.append((worker, worker.is_alive(), finished.is_set())))
    with pytest.raises(ValueError, match='distinct'):
        with cdr_fast_build.paired_gpu_sweep(['left', 'left'], resident=True):
            pytest.fail('duplicate device admitted')
    with pytest.raises(RuntimeError, match='measurement failed'):
        with cdr_fast_build.paired_gpu_sweep(['left', 'right'], resident=True) as (dispatch, group):
            def measure(gpu):
                barrier.wait()
                thread = threading.current_thread()
                group.cards[gpu].process = thread
                return thread

            first = {gpu: f.result() for gpu, f in dispatch(measure).items()}
            assert first['left'] is not first['right']
            assert first == {gpu: f.result() for gpu, f in dispatch(measure).items()}

            def fail(gpu):
                if gpu == 'left':
                    raise RuntimeError('measurement failed')
                finished.set()

            dispatch(fail)['left'].result()
    assert set(closed) == {(worker, True, True) for worker in first.values()}
    assert all(not worker.is_alive() for worker in first.values())


def test_cdr_paired_reuses_weights_across_runtime_arms_and_resets_each_visit(tmp_path, monkeypatch):
    binary = tmp_path / 'llama-server'
    driver = tmp_path / resident.DRIVER
    binary.write_bytes(b'server')
    driver.write_bytes(b'driver')
    arm = dict(binary=binary, executable_sha256=lab_build.sha256_file(binary), runtime_libraries={},
               resident=dict(driver_sha256=lab_build.sha256_file(driver)))
    starts, stops = [], []

    def start(args, **kwargs):
        starts.append(args[-1])
        return SimpleNamespace(stdin=BytesIO(), stdout=BytesIO())

    def read(stdout, *args):
        stdout.write(b'x')
        visit = stdout.tell()
        return dict(samples={}, receipt=dict(contexts=visit, resets=visit, loads=1, load_ms=7 if visit == 1 else 0))

    monkeypatch.setattr(resident, 'lab_command', lambda module, args, **kwargs: args)
    monkeypatch.setattr(resident.subprocess, 'Popen', start)
    monkeypatch.setattr(resident, '_read', read)
    monkeypatch.setattr(resident, '_close', lambda p: stops.append(p) if p else None)
    devices = {'left': '0', 'right': '1'}
    with cdr_fast_build.paired_gpu_sweep(devices, resident=True) as (dispatch, group):
        for tier, lookup, batch, session, visit in [(1, 4, 8, 1, 1), (1, 6, 8, 1, 2),
                                                    (2, 4, 8, 1, 3), (2, 4, 4, 2, 1)]:
            candidate = dict(arm, runtime=dict(speculation=dict(mode='ngram-mod', lookup=lookup, batch=batch)))
            jobs = dispatch(lambda gpu: group.cards[gpu].measure(
                candidate, dict(model='model', cuda='cuda'), gpu, devices[gpu], tier))
            for job in jobs.values():
                _, trace = job.result()
                assert (trace['session'], trace['contexts'], trace['resets']) == (session, visit, visit)
    assert sorted(starts) == ['left', 'left', 'right', 'right']
    assert len({id(p) for p in stops}) == 4


@pytest.mark.parametrize('reuse', [True, False])
def test_paired_cdr_rejects_one_card_mismatch_and_binds_report_to_campaign(lab_run, tmp_path, reuse):
    from jiuwenswarm.factory.cockpit_adapters import _verified_sweep

    run, contenders, _ = lab_run
    candidates = [dict(c, resident=dict(driver_sha256='b' * 64), runtime_libraries={})
                  for c in (contenders[0], contenders[30])]
    rows = run(candidates, False, reuse=reuse)
    rejected = next(r for r in rows if r['id'] == 'id31')
    assert [s['parity'] for s in rejected['gpu_results']['tier1']] == [True, False]
    assert not rejected['stage1_ok'] and 'tier2' not in rejected['gpu_results']
    board = dict(campaign_id=tmp_path.name, results=rows)
    board_file = tmp_path / f'{tmp_path.name}-leaderboard.json'
    executor.write_json(board_file, board)
    handoff = dict(continuous_campaign_id='campaign', gpu_ids=['left', 'right'], resident=reuse,
                   target_profile='bluezone-sm89', model='granite', vram_limit_mib=100,
                   deliveries=[dict(combo_id=c['id'], gate_policy=c['gate_policy'], resident=c['resident'])
                               for c in candidates])
    executor.write_json(tmp_path / 'wave-request.json', dict(campaign_id='campaign', deliveries_per_run=8))
    result = dict(kernel_profiles={'id1': {'status': 'completed'}})
    with pytest.raises(ValueError, match='admitted campaign'):
        executor._managed_report(tmp_path, 'another', handoff, board, result, 120)
    executor._managed_report(tmp_path, 'campaign', handoff, board, result, 120)
    report_path = executor.campaign_report(tmp_path, 'campaign', result['report_sha256'])
    report = json.loads(report_path.read_bytes())
    assert report['leaderboard_sha256'] == lab_build.sha256_file(board_file)
    assert report['kernel_profiles'] == result['kernel_profiles']
    if reuse:
        assert report['sweep']['stock_sessions'] == 2
    else:
        assert 'stock_sessions' not in report['sweep']
    assert report['sweep']['engine'] == 'cdr_fast_build.paired_gpu_sweep'
    assert report['results'] == rows
    view = _verified_sweep(tmp_path, handoff, board, result)
    assert view == dict(elapsed_s=report['sweep']['elapsed_s'], wave_elapsed_s=120, resident=reuse, profiling=False,
                        requested=8, measured=2, exact=1, certified=1, report_sha256=result['report_sha256'])
    executor.write_json(tmp_path / 'wave-request.json', dict(campaign_id='campaign', deliveries_per_run=2))
    assert _verified_sweep(tmp_path, handoff, board, result) is None
    executor.write_json(tmp_path / 'wave-request.json', dict(campaign_id='campaign', deliveries_per_run=8))
    assert _verified_sweep(tmp_path, handoff, board, dict(result, kernel_profiles={})) is None
    original = board_file.read_bytes()
    board_file.write_bytes(original + b' ')
    assert _verified_sweep(tmp_path, handoff, board, result) is None
    board_file.write_bytes(original)
    report_path.write_bytes(b'{}')
    assert _verified_sweep(tmp_path, handoff, board, result) is None
    with pytest.raises(ValueError, match='does not match'):
        executor.campaign_report(tmp_path, 'campaign', result['report_sha256'])


def test_scheduler_replan_pause_retains_stage_without_exposing_private_details():
    from jiuwenswarm.factory import gui_wave_attempts

    pause = {'reason': 'Replan ' + 'a' * 32 + ': private source scope /private/engine'}
    error = executor.scheduler_failure('batch1', dict(outcome='paused', paused=pause))
    detail = gui_wave_attempts.failure_details(error)
    assert detail['stage'] == 'factory' and detail['error_id'] == 'scheduler_replan'
    assert 'private' not in detail['reason'] and 'a' * 32 not in detail['reason']
    assert gui_wave_attempts.failure_details('Replan advice only')['error_id'].startswith('unclassified-')


@pytest.mark.parametrize('stage,reason', [
    ('factory', 'Scheduler did not settle wave: Actor model bridge retries exhausted on turn 15'),
    ('intent', 'Intent Compiler failed: Model bridge unavailable after 5 call(s)'),
    ('intent', 'Intent Compiler failed: Intent Compiler model API failed: Error code: 502 - model_transport_failed'),
])
def test_model_bridge_outage_preserves_stage_and_redacts_worker_text(stage, reason):
    from jiuwenswarm.factory import gui_wave_attempts

    detail = gui_wave_attempts.failure_details(reason + ': private route /private/engine', stage=stage)
    assert detail['stage'] == stage and detail['error_id'] == 'model_bridge_unavailable'
    assert 'private' not in detail['reason']


@pytest.mark.parametrize('stage,run_id', [
    ('intent', 'intent-20261217T000044Z-cfea09'),
    ('planner', 'plan-20261217T000044Z-abcdef'),
])
def test_failed_stage_receipt_keeps_specific_model_diagnostic(tmp_path, monkeypatch, stage, run_id):
    from jiuwenswarm.factory import gui_wave_attempts

    async def failed_stage(spec, directory, *, on_stage):
        on_stage(stage, run_id)
        run = directory / run_id
        run.mkdir()
        status = dict(state='failed', error='Error code: 502 - model_transport_failed /private/route')
        executor.write_json(run / 'status.json', status)
        executor._phase_succeeded(status, stage.title())

    request, output = tmp_path / 'wave-request.json', tmp_path / 'wave-result.json'
    executor.write_json(request, dict(wave_id='wave', campaign_id='campaign', iteration=1, attempt_id='attempt'))
    monkeypatch.setattr(executor, 'execute_wave', failed_stage)
    monkeypatch.setattr(sys, 'argv', ['worker', str(request), str(output)])
    assert executor.main() == 1
    result = executor.read_object(output)
    assert result['status'] == 'failed' and result['stage'] == stage
    assert result['error_id'] == 'model_bridge_unavailable'
    assert result['error'] == gui_wave_attempts.failed_result(result)['reason']
    assert 'private' not in output.read_text()


@pytest.mark.parametrize('configured', [None, 'configured-actor'])
def test_resident_worker_uses_configured_actor_or_default(tmp_path, monkeypatch, configured):
    if configured is None:
        monkeypatch.delenv('FACTORY_ACTOR_MODEL', raising=False)
    else:
        monkeypatch.setenv('FACTORY_ACTOR_MODEL', configured)
    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'independent-reviewer')
    expected = configured or executor.ACTOR_MODEL
    worker = executor.WaveExecutor(tmp_path)
    campaign = dict(campaign_id='crun-123456789abc')
    spec = dict(target_profile='bluezone-sm89', bluezone_resident=True)
    script = """
import json, os, sys
from pathlib import Path
wave = json.loads(Path(sys.argv[1]).read_text())['wave_id']
Path(sys.argv[2]).write_text(json.dumps(dict(status='awaiting_lifecycle', wave_id=wave)))
print(os.environ['FACTORY_ACTOR_MODEL'], os.environ['FACTORY_REVIEW_MODEL'])
"""
    worker.run(campaign, 1, spec, [sys.executable, '-c', script])
    log = tmp_path / 'gui-wave-crun-123456789abc-iter1' / 'worker.log'
    assert log.read_text().strip() == f'{expected} independent-reviewer'
    assert executor._worker_environment()['FACTORY_ACTOR_MODEL'] == expected
    assert executor._worker_environment(fresh=True).get('FACTORY_ACTOR_MODEL') == configured
    assert executor._worker_environment(release=True)['FACTORY_ACTOR_MODEL'] == executor.ACTOR_MODEL


def test_managed_resident_campaign_propagates_only_on_bluezone():
    from jiuwenswarm.factory.cockpit_adapters import ContinuousRunController

    observed = []

    def record(_campaign, _index, spec):
        observed.append(spec)
        return dict(status='completed')

    controller = ContinuousRunController(iteration_runner=record)
    request = dict(prompt='Optimize Granite', target_profile='bluezone-sm89', iterations_k=1,
                   dimension_shape='4x1x2', deliveries_per_run=8, bluezone_resident=True,
                   profile_tier='auto', finalists=1)
    campaign = controller.start_campaign(request)
    controller.wait_for_campaign(campaign['campaign_id'], timeout=5)
    spec, = observed
    assert spec['bluezone_resident'] and spec['deliveries_per_run'] == 8
    assert spec['profiling'] == dict(profile_tier='auto', finalists=1, strict=False)
    for change in (dict(bluezone_resident='1'), dict(target_profile='spark-gb10', profile_tier='off')):
        with pytest.raises(ValueError, match='Weight reuse'):
            controller.start_campaign({**request, **change})


def test_bluezone_discovery_keeps_explicit_tool_pins_and_versioned_mounts(tmp_path, monkeypatch):
    from jiuwenswarm.factory import kernel_counters, kernel_profile

    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.setenv('PATH', '')
    monkeypatch.delenv('FACTORY_LAB_NSYS_BIN', raising=False)
    base = tmp_path / '.local/opt/bluezone-nsight/opt/nvidia/nsight-systems'
    monkeypatch.setattr(gui_kernel_profile, '_nsight_prefixes', lambda: [base.parent])
    for version in ['2026.2', '2026.10', 'unknown']:
        tool = base / version / 'bin/nsys'
        tool.parent.mkdir(parents=True)
        tool.write_bytes(b'nsys')
        tool.chmod(0o755)
    tools, mounts = gui_kernel_profile._tools('tier3a')
    assert tools == {'nsys': str(base / '2026.10/bin/nsys')}
    assert mounts == [base / '2026.10']
    monkeypatch.setenv('FACTORY_LAB_NSYS_BIN', str(tmp_path / 'missing'))
    assert gui_kernel_profile._tools('tier3a') == ({}, [])
    monkeypatch.setattr(kernel_profile, 'tool', lambda name: None)
    monkeypatch.setattr(kernel_counters, 'access', lambda: 'admin_only')
    result = kernel_counters.collect({}, [], {}, '', {}, tmp_path, 5)
    assert result['reason'] == 'counter_permission_denied' and not result['tool_available']
