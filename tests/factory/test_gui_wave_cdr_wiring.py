import json

import pytest

from jiuwenswarm.factory import gui_wave_executor as executor, lab_build
from jiuwenswarm.factory.cockpit_adapters import FactoryLoopAdapter


@pytest.mark.parametrize('existing', [None, {'matrix': [], 'funnel': {}}, 'invalid json'])
def test_completed_wave_writes_cdr_artifacts_readable_by_cockpit(tmp_path, existing):
    directory = tmp_path / 'gui-wave-crun-123456789abc-iter1'
    directory.mkdir()
    report_path = directory / 'cdr-filter-report.json'
    if existing is not None:
        report_path.write_text(existing if isinstance(existing, str) else json.dumps(existing))
    spec = {'target_profile': 'bluezone-sm89', 'deliveries_per_run': 2, 'weight_quant': 'Q4_K_M'}
    shape = {'C': 1, 'D': 1, 'R': 2}
    source = {'head_tree': 'a' * 40, 'patch': {'sha256': 'b' * 64, 'size': 120}}
    first, second = f'{directory.name}-1', f'{directory.name}-2'
    deliveries = [
        {'id': first, 'source': source, 'runtime': {}},
        {'id': second, 'source': source, 'runtime': {'speculation': {'mode': 'ngram-mod', 'batch': 4}}},
    ]
    board = {'results': [
        {'id': first, 'decode_tok_s': 247.5, 'parity': True},
        {'id': second, 'status': 'screened_out', 'gpu_results': {
            'screen': [{'decode_tok_s': 211}, {'decode_tok_s': 213}],
        }},
        {'id': 'stock', 'role': 'baseline', 'decode_tok_s': 230, 'parity': True},
    ]}
    executor.write_json(directory / f'{directory.name}-leaderboard.json', board)
    executor.write_json(directory / 'wave-handoff.json', {
        'schema': 'factory.wave-handoff/1', 'campaign_id': directory.name,
        'target_profile': spec['target_profile'], 'dimension_shape': shape,
    })
    executor.write_json(directory / 'wave-result.json', {'status': 'completed', 'wave_id': directory.name})
    executor._ensure_wave_cdr_report(directory, spec, shape, deliveries, board)

    native = json.loads(report_path.read_text())
    assert native == json.loads((directory / 'cdr_report.json').read_text())
    adapter = FactoryLoopAdapter(extra_store_dirs=[tmp_path])
    report = adapter.wave_cdr_report(directory.name)
    assert report['source'] == 'cdr_report'
    assert report['funnel']['patch_count'] == 1
    assert report['funnel']['unique_source_builds'] == 1
    assert [report['funnel'][key] for key in ('after_traits', 'after_ledger', 'selected_top_k')] == [2, 2, 2]
    assert report['effectiveness']['measured_count'] == 2
    rows = report['matrix']
    assert rows[1]['predicted_tok_s'] > rows[0]['predicted_tok_s'] > 0
    assert [row['actual_tok_s'] for row in rows] == [247.5, 212]
    assert rows[1]['actual_tier'] == 'screen'
    assert report['heatmap']['cells'][0]['actual_tok_s'] == 247.5

    # Recover a missing prediction without discarding recorded filter counts.
    native['funnel'].update(raw_total=3, rejected_traits=1)
    native['matrix'][0]['predicted_tok_s'] = None
    report_path.write_text(json.dumps(native))
    board['results'][0]['decode_tok_s'] = 250
    refreshed = executor._ensure_wave_cdr_report(directory, spec, shape, deliveries, board)
    assert refreshed['funnel']['rejected_traits'] == 1
    assert refreshed['matrix'][0]['predicted_tok_s'] > 0
    assert refreshed['matrix'][0]['actual_tok_s'] == 250


def test_shared_tree_builds_once_and_keeps_distinct_runtime_arms(tmp_path, monkeypatch):
    cuda = tmp_path / 'cuda'
    nvcc = cuda / 'bin/nvcc'
    nvcc.parent.mkdir(parents=True)
    nvcc.write_bytes(b'cuda-toolchain')
    base, shared, distinct = '1' * 40, '2' * 40, '3' * 40
    deliveries = [
        {'id': cid, 'source': {'base_commit': base, 'head_tree': tree},
         'bundle': tmp_path / cid, 'runtime': runtime}
        for cid, tree, runtime in [('one', shared, {}), ('two', shared, {'launch': {'--batch-size': '512'}}),
                                   ('three', distinct, {})]
    ]
    for row in deliveries:
        row['bundle'].write_text(row['id'])
        row['bundle_sha256'] = lab_build.sha256_file(row['bundle'])
    calls = []

    def isolated_build(module, args, *, readonly, writable, timeout):
        action, bundle, cache, toolkit, mode, ccache, jobs = args
        row = next(row for row in deliveries if row['id'] == bundle.read_text())
        assert module == 'jiuwenswarm.factory.gui_wave_lab' and (action, mode) == ('build', 'managed')
        assert bundle != row['bundle'] and readonly == (bundle, cuda) and toolkit == cuda
        assert cache.parent.parent == tmp_path / '.cdr-build-cache'
        assert cache.name == f"{row['source']['head_tree']}-{base}"
        assert ccache == cache.parent / 'ccache' and writable == (cache, ccache)
        app = cache / 'app'
        binary = app / 'llama-server'
        # Model the isolated Lab's receipt-backed cache using its on-disk app.
        if not binary.exists():
            calls.append(row['id'])
            app.mkdir()
            binary.write_bytes(bundle.read_bytes())
        return dict(row['source'], app=str(app), status='succeeded', image_built=False,
                    executable_sha256=lab_build.sha256_file(binary))

    monkeypatch.setattr(executor, 'lab_python', isolated_build)
    def run_wave(name, rows):
        builds = tmp_path / name / 'builds'
        warm = builds / '.warm-cache'
        warm.mkdir(parents=True)
        compiled = {}
        assert executor._prebuild_shared_sources(rows, builds, warm, cuda, compiled) == {}
        return [executor._stage_build(row, builds, warm, cuda, 'managed', compiled) for row in rows]

    staged = run_wave('wave-one', deliveries)
    assert sorted(calls) == ['one', 'three']
    assert staged[0][1] == staged[1][1] != staged[2][1]
    assert 'reused_from' not in staged[0][0]
    assert staged[1][0]['reused_from'] == 'one'
    assert executor.bluezone_screen.delivery_key(deliveries[0]) != executor.bluezone_screen.delivery_key(deliveries[1])
    later, = run_wave('wave-two', deliveries[:1])
    assert sorted(calls) == ['one', 'three']
    assert later[1] != staged[0][1] and later[1].read_bytes() == staged[0][1].read_bytes()
    nvcc.write_bytes(b'updated-cuda-toolchain')
    run_wave('wave-three', deliveries[:1])
    assert sorted(calls) == ['one', 'one', 'three']


def test_managed_build_rejects_changed_bundle_before_calling_builder(tmp_path, monkeypatch):
    builds = tmp_path / 'builds'
    warm = builds / '.warm-cache'
    warm.mkdir(parents=True)
    bundle = tmp_path / 'bundle'
    bundle.write_bytes(b'admitted')
    row = dict(id='one', source=dict(base_commit='1' * 40, head_tree='2' * 40),
               bundle=bundle, bundle_sha256=lab_build.sha256_file(bundle))
    bundle.write_bytes(b'changed')
    monkeypatch.setattr(executor, 'lab_python', lambda *args, **kw: pytest.fail('Called builder with a changed bundle'))
    with pytest.raises(ValueError, match='changed after batch admission'):
        executor._stage_build(row, builds, warm, tmp_path, 'managed', {})


def test_failed_shared_source_prebuild_is_keyed_by_source_tree(tmp_path, monkeypatch):
    cuda = tmp_path / 'cuda'
    nvcc = cuda / 'bin/nvcc'
    nvcc.parent.mkdir(parents=True)
    nvcc.write_bytes(b'cuda-toolchain')
    base, broken = '1' * 40, '9' * 40
    deliveries = [
        {'id': cid, 'source': {'base_commit': base, 'head_tree': broken}, 'bundle': tmp_path / cid, 'runtime': rt}
        for cid, rt in [('arm-a', {}), ('arm-b', {'launch': {'--ubatch-size': '256'}})]
    ]
    for row in deliveries:
        row['bundle'].write_text(row['id'])
        row['bundle_sha256'] = lab_build.sha256_file(row['bundle'])
    calls = []

    def failing_builder(*args, **kwargs):
        calls.append(args)
        raise RuntimeError('nvcc compile failed')

    monkeypatch.setattr(executor, 'lab_python', failing_builder)
    builds = tmp_path / 'wave-fail' / 'builds'
    warm = builds / '.warm-cache'
    warm.mkdir(parents=True)
    compiled = {}
    errors = executor._prebuild_shared_sources(deliveries, builds, warm, cuda, compiled)
    assert (base, broken) in errors
    assert 'nvcc compile failed' in errors[(base, broken)]
    assert len(calls) == 1
    assert compiled == {}
