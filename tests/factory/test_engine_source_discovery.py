"""Pinned source discovery selects measured implementation and bounds the prompt context."""

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from jiuwenswarm.factory import engine_source_candidate as source
from jiuwenswarm.factory import engine_source_discovery as discovery
from jiuwenswarm.factory import lab_build


@pytest.fixture
def parent(tmp_path):
    checkout = tmp_path / 'engine'
    checkout.mkdir()

    def git(*args):
        return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()

    git('init', '-q')
    sources = {
        'ggml/src/frontier/span-mapper.cu': (
            '// Initial engine implementation.\n' * 6000 +
            'int launch_span_mapper(int width) {\n'
            '    int steps = 0;\n'
            '    for (int x = 0; x < width; ++x) {\n'
            '        steps += x;\n'
            '    }\n'
            '    return steps;\n'
            '}\n'
        ),
        'ggml/src/frontier/flash-attn.cu': (
            'int flash_attention_decode(int length) {\n'
            '    for (int index = 0; index < length; ++index) {\n'
            '        length += index;\n'
            '    }\n'
            '    return length;\n'
            '}\n'
        ),
        'src/prefill-core.cpp': (
            'void request_prefill(int * slots, int work) {\n'
            '    for (int i = 0; i < work; ++i) {\n'
            '        slots[i] = work;\n'
            '    }\n'
            '}\n'
        ),
        'ggml/src/unused-device/backend.cpp': (
            'int schedule(int work, bool llama_trace) {\n'
            '    if (llama_trace) { return work + 1; }\n'
            '    return work;\n'
            '}\n'
        ),
        'common/options.cpp': (
            'void add_options() {\n'
            '    add_option("--span-mapper", 12);\n'
            '    add_option("--span-mapper-width", 8);\n'
            '    add_option("--span-mapper-depth", 6);\n'
            '    const char * help = R"doc(span-mapper debugging and diagnostics)doc";\n'
            '    if (getenv("LLAMA_TRACE")) { set_count(3); }\n'
            '}\n'
        ),
        'common/backend-loader.cpp': (
            'void backend_module_load(int count) {\n'
            '    for (int i = 0; i < count; ++i) { load_module(i); }\n'
            '}\n'
        ),
        'common/compact.cpp': (
            'void compact(unsigned & count_slots_evicted, int n) {\n'
            '    if (n) { count_slots_evicted++; }\n'
            '}\n'
        ),
        'common/interface.hpp': '// span_mapper flash_attention\nint launch_span_mapper(int width);\n',
        'tests/span-mapper.cpp': 'int launch_span_mapper(int width) { return width + 19; }\n',
    }
    for name, text in sources.items():
        path = checkout / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
    git('add', '.')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'test engine')
    base = git('rev-parse', 'HEAD')
    bundle_path = tmp_path / 'source.tar'
    # Verify discovery observes the pinned patch rather than the base revision.
    name = 'ggml/src/frontier/span-mapper.cu'
    sources[name] = sources[name].replace('steps += x;', 'steps += x * 2;')
    (checkout / name).write_text(sources[name])
    bundle = lab_build.make_bundle(checkout, base, bundle_path, include_base=True)
    config = {
        'bundle': str(bundle_path), 'bundle_sha256': bundle['sha256'], 'head_tree': bundle['head_tree'],
        'root': str(tmp_path / 'worker'), 'cache': str(tmp_path / 'cache'), 'cuda': str(tmp_path / 'cuda'),
        'lock_dir': str(tmp_path / 'locks'), 'switches': {'LLAMA_TRACE': '1'}, 'repeats': 2,
        'gpu_uuid': 'GPU-00000000-0000-0000-0000-000000000001', 'gpu_index': 0, 'reference_index': 0,
    }
    for key in ('model', 'workloads', 'reference'):
        config[key] = str(tmp_path / key)
        config[f'{key}_sha256'] = '0' * 64
    config_path = tmp_path / 'worker.json'
    config_path.write_text(json.dumps(config))
    return config_path, lab_build.sha256_file(config_path), sources


def test_discovery_ranks_active_cuda_implementation_and_returns_exact_pinned_excerpt(parent):
    config, pin, sources = parent
    evidence = {
        'recipe': {'window': {'mode': 'span-mapper'}, 'flash_attention': False},
        'workloads': {'example': {'tok_s': 90, 'ttft_ms': 310, 'itl_p95_ms': 29}},
        'trace': [{'function': 'launch_span_mapper'}],
        'engine_log': 'engine startup: flash_attention disabled',
    }
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    assert result == discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    assert result['evidence']['workloads'] == evidence['workloads']
    assert result['candidates'][0]['path'] == 'ggml/src/frontier/span-mapper.cu'
    assert [row['path'] for row in result['candidates']] == [
        'ggml/src/frontier/span-mapper.cu', 'src/prefill-core.cpp',
    ]
    row = result['candidates'][0]
    assert row['start_line'] > 5900
    assert 'steps += x * 2;' in row['content']
    assert row['content'] in sources[row['path']]
    assert row['before_sha256'] == hashlib.sha256(sources[row['path']].encode()).hexdigest()
    assert row['parent_head_tree'] == result['parent_head_tree']
    assert len(json.dumps(result).encode()) < 12000
    original = source.source_context(config, row['path'], parent_config_sha256=pin)
    assert original['before_sha256'] == row['before_sha256']


def test_discovery_uses_trace_paths_without_an_assigned_file(parent):
    config, pin, _ = parent
    result = discovery.discover(
        config, parent_config_sha256=pin,
        evidence={'engine_log': 'profile /private/engine/src/prefill-core.cpp:3'},
    )
    assert len(result['candidates']) == 1
    row = result['candidates'][0]
    assert row['path'] == 'src/prefill-core.cpp'
    assert 'Observed trace location' in row['reason']
    assert '/private/' not in json.dumps(result)


def test_discovery_does_not_fabricate_source_locations(parent):
    config, pin, _ = parent
    assert discovery.discover(config, parent_config_sha256=pin, evidence={})['candidates'] == []
    with pytest.raises(ValueError, match='enrollment pin'):
        discovery.discover(config, parent_config_sha256='0' * 64, evidence={})


def test_discovery_excludes_incidental_configuration_and_startup_log_matches(parent):
    config, pin, _ = parent
    evidence = {
        'recipe': {'mode': 'span-mapper'},
        'settings': {'trace_level': 2, 'debug_backend': True, 'log': {'mode': 'file-debug'}},
        'engine_log': (
            'backend_module_load: loaded device\n' * 16 +
            'server is listening on port 5175\n'
            'trace_llama: enabled LLAMA_TRACE for --span-mapper\n'
        ),
    }
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    assert [row['path'] for row in result['candidates']] == ['ggml/src/frontier/span-mapper.cu']
    assert result['evidence']['active_settings'] == ['span_mapper']
    assert result['evidence']['trace_identifiers'] == []
    assert 'launch_span_mapper' in result['candidates'][0]['content']


def test_numeric_counter_names_reach_implementation_even_without_a_file_or_function_hint(parent):
    config, pin, _ = parent
    result = discovery.discover(config, parent_config_sha256=pin, evidence={
        'engine_log': 'server is ready\n' + 'refresh: #slots_evicted=5, SOME_SETTING=7, trace_level=3\n' * 4,
    })
    assert result['evidence']['trace_identifiers'] == ['slots_evicted']
    assert result['candidates'][0]['path'] == 'common/compact.cpp'
    assert 'count_slots_evicted++' in result['candidates'][0]['content']



def test_discovery_prefers_active_profile_counters_and_excludes_previous_edit_region(parent):
    config, pin, _ = parent
    evidence = {
        'recipe': {'mode': 'span-mapper'},
        'profile': {'signals': {
            'slots_evicted': {'symbol': 'compact', 'max': 42},
            'flash_attention': {'symbol': 'flash_attention_decode', 'max': 0},
        }},
    }
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    paths = [row['path'] for row in result['candidates']]
    assert 'common/compact.cpp' in paths
    assert 'ggml/src/frontier/flash-attn.cu' not in paths
    evidence['excluded_edits'] = [
        dict(path='common/compact.cpp', start_line=1, end_line=3),
    ]
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    assert [row['path'] for row in result['candidates']] == ['ggml/src/frontier/span-mapper.cu']


def test_active_log_label_maps_to_the_updated_variable_outside_the_emitter_excerpt():
    text = ('void refresh_records() {\n    int seen = 0;\n    int skipped = 0;\n' +
            '    while (next()) { seen++; }\n' + '    do_work();\n' * 32 +
            '    skipped++;\n    LOG("%s: n=%zu #records=%i, #empty=%i", __func__,\n'
            '        store.n, seen, skipped);\n}\n')
    signals = {'records': {'symbol': 'refresh_records', 'max': 600}, 'empty': {'symbol': 'refresh_records', 'max': 0}}
    anchor = discovery._counter_updates(text, signals, [])
    assert anchor[1:3] == (3, {'records'})
    assert discovery._counter_updates(text, signals, [(3, 4)]) is None
    assert discovery._counter_updates(text.replace('store.n', 'size(data)'), signals, []) is None
    assert discovery._counter_updates(text.replace('n=%zu', 'n=%*zu'), signals, []) is None


def test_sampled_line_precedes_configuration_hypotheses_and_stays_inside_the_pinned_tree(parent):
    config, pin, sources = parent
    target = dict(symbol='request_prefill(int*, int)', module='llama-server',
                  file='src/prefill-core.cpp', line=3, samples=29, share=0.29, estimated_cpu_ms=145,
                  workload='cold-prompt', phase='time_to_first_token')
    evidence = {
        'recipe': {'mode': 'span-mapper'},
        'profile': {'signals': {}, 'bottlenecks': {'targets': [target]}},
    }
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    first = result['candidates'][0]
    assert first['path'] == target['file']
    assert first['start_line'] <= target['line'] <= first['end_line']
    assert first['bottleneck'] == {**target, 'resolution': 'sampled-line', 'site_line': 3}
    assert first['content'] in sources[first['path']]
    evidence['excluded_edits'] = [dict(path=target['file'], start_line=2, end_line=3)]
    result = discovery.discover(config, parent_config_sha256=pin, evidence=evidence)
    assert not any('bottleneck' in row for row in result['candidates'])


def test_sampled_symbol_resolves_a_unique_definition_without_debug_lines(parent):
    config, pin, _ = parent
    result = discovery.discover(config, parent_config_sha256=pin, evidence={
        'profile': {'signals': {}, 'bottlenecks': {'targets': [
            dict(symbol='compact(unsigned int&, int)', module='llama-server', samples=10,
                 share=0.2, estimated_cpu_ms=50, workload='short', phase='token_stream'),
        ]}},
    })
    assert len(result['candidates']) == 1
    row = result['candidates'][0]
    assert row['path'] == 'common/compact.cpp'
    assert row['bottleneck']['resolution'] == 'symbol-definition'
