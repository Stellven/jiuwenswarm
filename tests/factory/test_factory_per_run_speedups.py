"""Local coverage of deterministic closure, shared builds and verified stock reuse."""
import json
import os
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

from deploy.lab_agent import activation_parity_prefix as paired
from deploy.lab_agent import spark_command_adapter as adapter
from jiuwenswarm.factory import lab_build, native_cpu_engine, node_contract, release, scheduler
from jiuwenswarm.factory.builder import Builder
from jiuwenswarm.factory.lab_agent import LabAgent
from jiuwenswarm.factory.node_check import NodeChecks

from test_cc_node_v2 import Judge
from test_node_check import git
from test_node_check_binding import new_task
from test_planner_bugfixes import _star_single
from tests.unit_tests.lab_agent.test_activation_parity_prefix_141 import REQUEST, campaign  # noqa: F401
from tests.unit_tests.lab_agent.test_warmed_promotion_206 import promotion  # noqa: F401
from tests.unit_tests.lab_agent.test_x86_local_lab_adapter import native_delivery  # noqa: F401


def test_planner_defaults_to_host_checks_for_build_and_deliver():
    _, _, _, _, document, _ = _star_single()
    nodes = {node['node_id']: node for node in document['nodes']}
    assert nodes['build_candidate']['verifier'] == {'review': False}
    assert nodes['deliver_to_lab']['verifier'] == {'review': False}
    assert nodes['integrate_cache']['verifier'] == {'review': True}
    assert node_contract.default_node_review('build', [
        dict(kind='source_bundle'), dict(kind='evidence', required=False),
    ])


@pytest.mark.parametrize(('review', 'valid'), [(None, True), (None, False), (True, True)])
def test_host_build_verdict_preserves_explicit_review_and_real_failures(store, tmp_path, review, valid):
    build = dict(node_id='build', kind='build', stage='preliminary', objective='Build the candidate',
                 hands_to='deliver', work=dict(capability='factory.builder.submit', eligible_ccs=['factory.builder']),
                 authority_ceiling=dict(workspace='read', effects=[]),
                 outputs=[dict(name='sources', kind='source_bundle')],
                 ccs=[dict(cc='factory.builder', outputs=['sources'], checker=dict(tools=[]))])
    if review is not None:
        build['verifier'] = dict(review=review)
    delivery = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='factory.lab_manager', outputs=['request'], checker=dict(tools=[]))])
    new_task(store, tmp_path, 'speedup', dict(format=node_contract.FORMAT, nodes=[build, delivery]))
    assert scheduler.auto_finalize_ready(store, 'speedup') == ['build']

    if valid:
        repo = tmp_path / 'repo'
        repo.mkdir()
        git(repo, 'init', '-q')
        (repo / 'source.c').write_text('int example;\n')
        git(repo, 'add', '.')
        git(repo, 'commit', '-qm', 'source')
        archive = tmp_path / 'sources.tar'
        lab_build.make_bundle(repo, 'HEAD', archive, worktree=False)
        store.put_artifact('speedup', 'sources', archive.read_bytes(), lab_build.MEDIA_TYPE, None)

    reviewer = Judge()
    checks = NodeChecks(store, reviewer=reviewer)
    candidates = dict(sources=dict(refs=dict(artifact_ids=['sources'])))
    if review:
        part = checks.start('speedup', 'build', output='cc:factory.builder', candidates=candidates,
                            step_claim='Source bundle produced', background=False)
        assert part['passed'], part['reason']
    verdict = checks.start('speedup', 'build', output='node', candidates=candidates, background=False)
    assert verdict['passed'] is valid, verdict['reason']
    if review:
        assert [role for role, _ in reviewer.calls] == ['checker', 'node_verifier']
    else:
        assert reviewer.calls == []
        assert verdict['reviewer'] == 'host:deterministic'
        assert verdict['measurements'][0]['passed'] is valid
        if not valid:
            assert 'no artifact sources' in verdict['reason']


def test_shared_cache_across_checkouts_and_clean_configure_fallback(store, tmp_path, monkeypatch):
    shared = tmp_path / 'shared-cache'
    monkeypatch.setenv(native_cpu_engine.SHARED_CACHE_ENV, str(shared))
    repo = tmp_path / 'repo'
    repo.mkdir()
    git(repo, 'init', '-q')
    (repo / 'CMakeLists.txt').write_text("""
cmake_minimum_required(VERSION 3.16)
project(speedup C CXX)
set(CMAKE_RUNTIME_OUTPUT_DIRECTORY ${CMAKE_BINARY_DIR}/bin)
add_executable(llama-server main.cpp variant.cpp)
""")
    (repo / 'main.cpp').write_text('int variant(); int main() { return variant(); }\n')
    (repo / 'variant.cpp').write_text('int variant() { return 0; }\n')
    git(repo, 'add', '.')
    git(repo, 'commit', '-qm', 'base')

    def build(name, value):
        worktree = tmp_path / f'{name}-checkout'
        git(repo, 'worktree', 'add', '--detach', str(worktree), 'HEAD')
        (worktree / 'variant.cpp').write_text(f'int variant() {{ return {value}; }}\n')
        git(worktree, 'commit', '-qam', name)
        request = Builder(store)._request(dict(
            target='x86-64-cpu', build_target='llama-server', delivery='native',
            tag='factory/llamacpp:speedup', source=dict(path=str(worktree), commit=git(worktree, 'rev-parse', 'HEAD').strip()),
            env=dict(BUILD_JOBS='2'),
        ))
        out = tmp_path / name
        result = native_cpu_engine.build(request, out, cache_root=tmp_path / f'{name}-private-cache')
        assert result['status'] == 'success', (result, (out / f'{result["failure_stage"]}.log').read_text())
        assert Path(result['executable']['path']).is_relative_to(out)
        assert native_cpu_engine.bundle(result, out).is_file()
        return result

    cold = build('cold', 1)
    profile = shared / cold['cache']['profile']
    cmake = profile / 'cmake'
    objects = cmake / 'CMakeFiles' / 'llama-server.dir'
    before = {path: path.stat().st_mtime_ns for path in objects.glob('*.cpp.o')}
    assert len(before) == 2
    warm = build('warm', 2)
    assert warm['cache']['profile'] == cold['cache']['profile']
    assert warm['cache']['incremental_hit']
    assert (objects / 'main.cpp.o').stat().st_mtime_ns == before[objects / 'main.cpp.o']
    assert (objects / 'variant.cpp.o').stat().st_mtime_ns > before[objects / 'variant.cpp.o']
    assert (profile / 'cmake.lock').is_file()

    cache = cmake / 'CMakeCache.txt'
    text = cache.read_text()
    assert 'CMAKE_HOME_DIRECTORY:INTERNAL=/factory-native/source' in text
    cache.write_text(text.replace('CMAKE_HOME_DIRECTORY:INTERNAL=/factory-native/source',
                                  'CMAKE_HOME_DIRECTORY:INTERNAL=/wrong/source'))
    fallback = build('fallback', 3)
    assert fallback['cache']['clean_fallback'] and not fallback['cache']['incremental_hit']
    assert 'does not match' in (tmp_path / 'fallback' / 'configure-incremental.log').read_text()
    assert not (profile / 'source-stamps.json').exists()
    assert len({row['executable']['sha256'] for row in (cold, warm, fallback)}) == 3
    rebuilt = build('rebuilt', 4)
    assert not rebuilt['cache']['incremental_hit'] and not rebuilt['cache']['clean_fallback']


def test_native_lab_reuses_only_matching_verified_stock_warmed(native_delivery, monkeypatch, tmp_path):
    package, work, _, _ = native_delivery
    lab = LabAgent(SimpleNamespace(package=lambda _: package, latest=lambda *_: {}),
                   name='local-mock', kind='command', cache=Path(os.environ['FACTORY_LAB_BLOB_CACHE']))
    admission = lab.admit(REQUEST, verify=True)
    assert admission['decision'] == 'admitted', admission['problems']
    (work / 'admission.json').write_text(json.dumps(admission))
    (work / 'release.json').write_text(json.dumps(package['release']))
    monkeypatch.setenv('FACTORY_LAB_PACK_DIR', admission['pack']['view'])
    cache = tmp_path / 'stock-warmed.json'
    monkeypatch.setenv('FACTORY_LAB_STOCK_WARMED_CACHE', str(cache))
    package_path = work / 'package.json'
    package_path.write_text(json.dumps(package))

    def run(name, expected_reuse):
        output = work / name
        monkeypatch.setattr(sys, 'argv', [str(adapter.__file__), str(package_path), str(output)])
        assert adapter.main() == 0
        files = {path.name: path for path in (output / 'files').iterdir()}
        report = json.loads((output / 'report.json').read_text())
        assert lab.check_report(REQUEST, report, files) == []
        assert report['outcome'] == 'completed'
        assert report['stock_warmed_reused'] is expected_reuse
        assert ('llama-server-warmed-stock.log' not in files) is expected_reuse
        assert 'llama-server-baseline.log' in files  # Stage 1 still measures greedy parity live.
        assert 'llama-server-warmed.log' in files
        evidence = json.loads(files[paired.ARTIFACT].read_text())
        assert evidence['checks']['greedy_token_parity']['verdict'] == 'pass'
        return evidence['warmed_benchmark']['stock']

    cold = run('cold', False)
    reused = run('matched', True)
    assert reused['source_request_id'] == REQUEST
    assert reused['samples'] == cold['samples']

    cached = json.loads(cache.read_text())
    entry = next(iter(cached['entries'].values()))
    receipt = entry['receipt']
    receipt['identity']['stock_binary_sha256'] = '0' * 64
    entry['sha256'] = release.digest_of(receipt)
    cache.write_text(json.dumps(cached))
    run('mismatched-binary', False)
