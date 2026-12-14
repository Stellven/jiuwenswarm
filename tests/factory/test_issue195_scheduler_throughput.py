"""Issue 195 regression coverage through the Planner, node checks and native Builder."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from jiuwenswarm.factory import native_cpu_engine, native_sandbox, node_contract, scheduler
from jiuwenswarm.factory.builder import Builder
from test_cc_node_v2 import capsule, check, run_node  # noqa: F401 - shared fixture
from test_node_check import git
from test_node_check_binding import new_task, node_of


@pytest.mark.parametrize(('kind', 'cc', 'capability', 'output_kind'), [
    ('integrate', 'factory.source_workbench', 'edit', 'diff'),
    ('build', 'factory.builder', 'submit', 'evidence'),
])
def test_planner_pins_admit_without_scheduler_turn(store, tmp_path, kind, cc, capability, output_kind):
    node = dict(node_id=kind, kind=kind, stage='preliminary', objective='Produce the pinned candidate',
                hands_to='deliver', work=dict(capability=f'{cc}.{capability}', eligible_ccs=[cc]),
                authority_ceiling=dict(workspace='write', effects=[]),
                outputs=[dict(name='candidate', kind=output_kind, criteria=['Retain the candidate'])],
                ccs=[dict(cc=cc, outputs=['candidate'], checker=dict(tools=[]))],
                verifier=dict(review=True))
    delivery = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                    predecessors=[kind], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='factory.lab_manager', outputs=['request'], checker=dict(tools=[]))],
                    verifier=dict(review=False))
    new_task(store, tmp_path, kind, dict(format=node_contract.FORMAT, nodes=[node, delivery]))
    assert scheduler.auto_finalize_ready(store, kind) == [kind]
    final = scheduler.recorded_finals(store, kind)[0]
    assert final['turn_id'] is None and final['by'] == 'scheduler-deterministic'
    assert scheduler.turn_outcomes(store, kind) == []
    assert final['final'] == dict(node, stage='final')
    binding = scheduler.bind_dispatch(store, kind, node_of(store, kind, kind))
    assert binding['releases'][cc]['release'] == final['cc_releases'][cc]
    assert scheduler.auto_finalize_ready(store, kind) == []


def test_node_review_stops_at_failed_host_check(run_node, monkeypatch):
    checks, reviewer, _ = run_node
    part = check(run_node, 'cc:test.build_thing')
    assert part['passed'], part
    measure = checks._measurement

    def fail_host_measure(task_id, result):
        return dict(measure(task_id, result), passed=False, outcome='fail', reason='Native check failed')

    monkeypatch.setattr(checks, '_measurement', fail_host_measure)
    result = check(run_node, 'node')
    assert result['outcome'] == 'fail' and result['reason'] == 'Native check failed'
    assert [role for role, _ in reviewer.calls] == ['checker']


def test_deterministic_workbench_failure_stops_before_tool_or_reviewer(store, tmp_path, monkeypatch):
    from jiuwenswarm.factory.node_check import NodeChecks

    cc = 'factory.source_workbench'
    node = dict(node_id='integrate', kind='integrate', stage='preliminary', objective='Integrate the candidate',
                hands_to='deliver', outputs=[
                    dict(name='preflight', kind='evidence'),
                    dict(name='change', kind='diff', criteria=['Applicable patch']),
                ], ccs=[dict(cc=cc, outputs=['preflight', 'change'], checker=dict(tools=[
                    dict(tool=f'{cc}.verify_change', outputs=['change']),
                ]))], verifier=dict(review=False))
    delivery = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                    predecessors=['integrate'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='factory.lab_manager', outputs=['request'], checker=dict(tools=[]))],
                    verifier=dict(review=False))
    new_task(store, tmp_path, 'det', dict(format=node_contract.FORMAT, nodes=[node, delivery]))
    assert scheduler.auto_finalize_ready(store, 'det') == ['integrate']
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    (checkout / 'source.c').write_text('int first;\n')
    git(checkout, 'add', '.')
    git(checkout, 'commit', '-qm', 'base')
    (checkout / 'source.c').write_text('int second;\n')

    def unexpected(*args, **kwargs):
        pytest.fail('Host preflight failure must stop before checker tools or reviewer setup')

    monkeypatch.setattr('jiuwenswarm.factory.node_check.default_reviewer', unexpected)
    monkeypatch.setattr(NodeChecks, '_call_verifier', unexpected)
    result = NodeChecks(store).start('det', 'integrate', output='node', background=False, candidates={
        'preflight': dict(refs=dict(evidence_ids=['missing'])),
        'change': dict(checkout=str(checkout)),
    })
    assert result['outcome'] == 'fail' and 'missing' in result['reason']
    events = (store.home / 'telemetry/events.jsonl').read_text().splitlines()
    assert all(json.loads(event)['event'] != 'reviewer.call' for event in events)


@pytest.mark.parametrize('launcher', ['ccache', 'sccache'])
def test_cache_mount_is_scoped(tmp_path, launcher):
    source, output, cache = (tmp_path / name for name in ('source', 'objects', 'cache-leaf'))
    argv = native_sandbox.command(['cmake'], source, output,
                                  dict(CCACHE_DIR='/untrusted', AWS_SECRET_ACCESS_KEY='secret',
                                       FACTORY_HOME='/private/store'),
                                  stable_paths=True, compiler_cache=cache, launcher=launcher)
    writable = {tuple(argv[i + 1:i + 3]) for i, arg in enumerate(argv) if arg == '--bind'}
    assert writable == {(str(output), str(native_sandbox.BUILD_MOUNT)),
                        (str(cache), str(native_sandbox.CACHE_MOUNT))}
    assert ['--ro-bind', str(source), str(native_sandbox.SOURCE_MOUNT)] == [
        argv[i] for i in range(argv.index(str(source)) - 1, argv.index(str(source)) + 2)]
    assert '--clearenv' in argv and '--unshare-all' in argv
    assert not {'/private/store', 'secret', '/untrusted'} & set(argv)
    key = 'CCACHE_DIR' if launcher == 'ccache' else 'SCCACHE_DIR'
    assert argv[argv.index(key) + 1] == str(native_sandbox.CACHE_MOUNT)


def test_incremental_build_reuses_object_and_falls_back_after_bad_configure(store, tmp_path, monkeypatch, record_property):
    if not all(shutil.which(tool) for tool in ('bwrap', 'cmake', 'g++', 'readelf', 'make')):
        pytest.skip('native compiler or Bubblewrap unavailable')
    probe = subprocess.run(native_sandbox.command(['/usr/bin/true'], None, None, {}),
                           env={}, capture_output=True, text=True)
    if probe.returncode:
        pytest.skip(probe.stderr.strip())

    source = tmp_path / 'engine'
    source.mkdir()
    sentinel = store.home / 'host-only'
    sentinel.write_text('outside the sandbox')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'fixture-value')
    (source / 'CMakeLists.txt').write_text("""
cmake_minimum_required(VERSION 3.16)
project(engine C CXX)
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)
add_executable(llama-server first.cpp second.cpp)
""" + f'''
if(EXISTS "{sentinel}" OR DEFINED ENV{{AWS_SECRET_ACCESS_KEY}})
  message(FATAL_ERROR "host credentials or Factory store visible")
endif()
''')
    (source / 'first.cpp').write_text('int value(); int main() { return value(); }\n')
    (source / 'second.cpp').write_text('int value() { return 0; }\n')
    git(source, 'init', '-q')

    def commit(message):
        git(source, 'add', '.')
        git(source, 'commit', '-qm', message)
        return git(source, 'rev-parse', 'HEAD')

    builder = Builder(store)

    def build(name, *, incremental=True):
        request = builder._request(dict(target='x86-64-cpu', build_target='llama-server', delivery='native',
                                        source=dict(path=str(source), commit=commit(name)),
                                        tag='factory/llamacpp:throughput', incremental=incremental,
                                        env=dict(BUILD_JOBS='2', CCACHE_DIR='/outside/sandbox')))
        assert 'CCACHE_DIR' not in request['env']
        out = tmp_path / name
        record = native_cpu_engine.build(request, out, cache_root=tmp_path / 'native-build-cache')
        assert record['status'] == 'success', (record, (out / (record['failure_stage'] + '.log')).read_text())
        assert Path(record['executable']['path']).is_relative_to(out)
        native_cpu_engine.bundle(record, out)
        record_property(name + '_compile_seconds', record['seconds']['compile'])
        return record

    cold = build('cold')
    profile = tmp_path / 'native-build-cache' / cold['cache']['profile']
    objects = profile / 'cmake/CMakeFiles/llama-server.dir'
    first, second = (objects / f'{name}.cpp.o' for name in ('first', 'second'))
    before = first.stat().st_mtime_ns, second.stat().st_mtime_ns
    (source / 'second.cpp').write_text('int value() { return 2; }\n')
    warm = build('warm')
    assert warm['cache']['incremental_hit']
    assert first.stat().st_mtime_ns == before[0] and second.stat().st_mtime_ns > before[1]
    assert warm['executable']['sha256'] != cold['executable']['sha256']

    # A mismatched CMake cache forces configuration to fail even though the source is sound.
    cmake_cache = profile / 'cmake/CMakeCache.txt'
    original = cmake_cache.read_text()
    cmake_cache.write_text(original.replace('CMAKE_HOME_DIRECTORY:INTERNAL=/factory-native/source',
                                           'CMAKE_HOME_DIRECTORY:INTERNAL=/wrong/source'))
    (source / 'second.cpp').write_text('int value() { return 3; }\n')
    fallback = build('fallback')
    assert fallback['cache']['clean_fallback'] and not fallback['cache']['incremental_hit']
    assert (tmp_path / 'fallback/configure-incremental.log').is_file()
    assert not (profile / 'source-stamps.json').exists()
    assert len({r['executable']['sha256'] for r in (cold, warm, fallback)}) == 3

    if cold['cache']['launcher'] == 'ccache':
        env = dict(os.environ, CCACHE_DIR=str(profile / 'ccache'), CCACHE_CONFIGPATH='/dev/null')
        stats = subprocess.check_output(['ccache', '--print-stats'], env=env, text=True)
        assert sum(int(line.split()[1]) for line in stats.splitlines()
                   if line.split()[0] in ('direct_cache_hit', 'preprocessed_cache_hit')) > 0
