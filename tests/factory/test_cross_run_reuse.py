"""Tests for SC-07: cross-run reuse before dispatch."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

from jiuwenswarm.factory import build_cache, final_binding, reuse, taskgraph, telemetry
from jiuwenswarm.factory.builder import Builder, _build_cache_key, work_fingerprint
from jiuwenswarm.factory.store import ScopeDenied, Store
from conftest import until


def _make_git_repo(path: Path, content: str = 'hello') -> str:
    path.mkdir(parents=True, exist_ok=True)
    def git(*args):
        return subprocess.run(['git', '-C', str(path), *args], capture_output=True, text=True, check=True).stdout.strip()
    git('init')
    (path / 'input').write_text(content)
    git('add', 'input')
    git('-c', 'user.name=Test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'init')
    return git('rev-parse', 'HEAD')


def _setup_fake_builder_env(tmp_path: Path, monkeypatch):
    tools = tmp_path / 'tools'
    tools.mkdir(exist_ok=True)
    for name in ('nvcc', 'gcc', 'cmake', 'ninja', 'ccache', 'dpkg-query'):
        tool = tools / name
        tool.write_text('#!/bin/sh\necho fake-' + name + '\n')
        tool.chmod(0o755)
    sg = tools / 'sg'
    sg.write_text('#!/bin/sh\nexec /bin/sh -c "$3"\n')
    sg.chmod(0o755)
    docker = tools / 'docker'
    docker.write_text('#!/bin/sh\necho fake-docker\n')
    docker.chmod(0o755)
    monkeypatch.setenv('PATH', str(tools) + ':' + os.environ['PATH'])
    engine = tmp_path / 'fake_engine.py'
    engine.write_text(
        "import argparse,json,os,pathlib,sys\n"
        "p=argparse.ArgumentParser()\n"
        "for a in ('target','source','commit','tag','out','patch'): p.add_argument('--'+a)\n"
        "a=p.parse_args()\n"
        "out=pathlib.Path(a.out); out.mkdir()\n"
        "r=dict(schema_version=2,status='success',failure_stage=None,image={'Id':'sha256:fake'},"
        "source={'commit':a.commit,'tree':'tree'},patch_sha256=None,toolchain={'nvcc':'fake'},"
        "base_images={},build_wall_seconds=0.01)\n"
        "(out/'build-record.json').write_text(json.dumps(r))\n"
    )
    monkeypatch.setenv('FACTORY_BUILD_ENGINE', str(engine))
    recipe = tmp_path / 'Dockerfile'
    recipe.write_text('ARG BASE_RUNTIME=nvcr.io/nvidia/l4t-cuda:12.6.11-runtime@sha256:' + 'a' * 64 + '\n')
    monkeypatch.setenv('FACTORY_BUILD_RECIPE', str(recipe))
    monkeypatch.setattr('jiuwenswarm.factory.builder.RECIPE', recipe)
    monkeypatch.setattr('jiuwenswarm.factory.build_job.RECIPE', recipe)


def test_store_reuse_schema_migration_and_ordering(tmp_path):
    home = tmp_path / 'store'
    with Store(home) as store:
        store.create_task({'task_id': 't1', 'objective': 'run1'})
        store.create_task({'task_id': 't2', 'objective': 'run2'})
        first = store.record_reuse('k1', 'inspect', 't1', 'n1', 'obs-1', 'succeeded', {'artifact': 'a1'})
        time.sleep(0.01)
        second = store.record_reuse('k1', 'inspect', 't2', 'n2', 'obs-2', 'succeeded', {'artifact': 'a2'})

        rows = store.find_reuse('k1', kind='inspect')
        assert [r['record_id'] for r in rows] == ['obs-2', 'obs-1']
        assert rows[0]['metadata'] == {'artifact': 'a2'}
        assert first['created'] < second['created']

        filtered = store.find_reuse('k1', kind='inspect', exclude_task_id='t2')
        assert [r['record_id'] for r in filtered] == ['obs-1']

        a1 = store.create_attempt('t1', dict(kind='build', idem_key='k', fingerprint='fp-shared', request={}))
        a2 = store.create_attempt('t2', dict(kind='build', idem_key='k', fingerprint='fp-shared', request={}))
        store.transition_attempt('t1', a1['attempt_id'], 'running')
        store.transition_attempt('t1', a1['attempt_id'], 'succeeded')
        found = store.find_attempts_by_fingerprint('build', 'fp-shared')
        assert {a['attempt_id'] for a in found} == {a1['attempt_id'], a2['attempt_id']}
        succeeded_only = store.find_attempts_by_fingerprint('build', 'fp-shared', states=('succeeded',))
        assert [a['attempt_id'] for a in succeeded_only] == [a1['attempt_id']]

        with pytest.raises(ScopeDenied):
            store.scoped('t1').append_observation('t1', {'kind': 'reuse_decision', 'values': {'action': 'reuse_receipt'}})

        store._db.execute('DROP TABLE reuse_index')
        store._db.execute('DROP INDEX idx_attempts_kind_fp_state')

    with Store(home) as reopened:
        assert reopened.find_reuse('k1') == []
        indexes = {r['name'] for r in reopened._db.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        assert 'idx_attempts_kind_fp_state' in indexes
        assert 'idx_reuse_compat_kind' in indexes


def test_compat_digest_ignores_task_node_and_reopen_while_digest_stays_bound(tmp_path):
    with Store(tmp_path / 'store') as store:
        shared_source = {'repo': 'engine', 'commit': 'abc123'}
        shared_constraints = {'contract_sha256': 'c' * 64}
        store.create_task(dict(task_id='run1', objective='inspect engine', source=shared_source, constraints=shared_constraints))
        store.create_task(dict(task_id='run2', objective='inspect engine', source=shared_source, constraints=shared_constraints))

        store.advance_decision('run1', 0, {})
        store.advance_decision('run2', 0, {})
        taskgraph.plan_patch(store, 'run1', {'add': [
            dict(node_id='inspect_a', kind='inspect', title='Inspect source', check={'outputs': [{'name': 'report', 'kind': 'evidence'}]}),
        ]}, 0, 1)
        taskgraph.plan_patch(store, 'run2', {'add': [
            dict(node_id='inspect_b', kind='inspect', title='Inspect source', check={'outputs': [{'name': 'report', 'kind': 'evidence'}]}),
        ]}, 0, 1)

        b1 = final_binding.dispatch_binding(store, 'run1', 'inspect_a')
        b2 = final_binding.dispatch_binding(store, 'run2', 'inspect_b')
        assert b1['digest'] != b2['digest']
        assert b1['compat_digest'] == b2['compat_digest']
        assert len(b1['compat_digest']) == 64

        taskgraph.operator_patch(store, 'run2', 'reopen', 'inspect_b', 'rerun test')
        b2_reopened = final_binding.dispatch_binding(store, 'run2', 'inspect_b')
        assert b2_reopened['reopen'] != b2['reopen']
        assert b2_reopened['digest'] != b2['digest']
        assert b2_reopened['compat_digest'] == b1['compat_digest']

        store.create_task(dict(
            task_id='run3', objective='inspect engine',
            source={'repo': 'engine', 'commit': 'def456'}, constraints=shared_constraints,
        ))
        store.advance_decision('run3', 0, {})
        taskgraph.plan_patch(store, 'run3', {'add': [
            dict(node_id='inspect_c', kind='inspect', title='Inspect source', check={'outputs': [{'name': 'report', 'kind': 'evidence'}]}),
        ]}, 0, 1)
        b3 = final_binding.dispatch_binding(store, 'run3', 'inspect_c')
        assert b3['compat_digest'] != b1['compat_digest']


def test_operation_compat_key_inspect_diff_pack_and_inference_rules(tmp_path):
    insp_f1 = reuse.operation_compat_key(
        'inspect', source_digest='src-1', input_digests={'a': '1'}, cc_releases={'cc.insp': 'r1'},
        fixture_digest='fixture-v1', target_profile='spark-gb10', contract_sha256='c1',
    )
    insp_f2 = reuse.operation_compat_key(
        'inspect', source_digest='src-1', input_digests={'a': '1'}, cc_releases={'cc.insp': 'r1'},
        fixture_digest='fixture-v2', target_profile='jetson-orin', contract_sha256='c2',
    )
    assert insp_f1 == insp_f2

    diff_f1 = reuse.operation_compat_key('diff', source_digest='src-1', cc_releases={'cc.diff': 'r1'}, fixture_digest='f1')
    diff_f2 = reuse.operation_compat_key('diff', source_digest='src-1', cc_releases={'cc.diff': 'r1'}, fixture_digest='f2')
    assert diff_f1 == diff_f2
    assert diff_f1 != insp_f1

    pack_v1 = reuse.operation_compat_key(
        'pack', source_digest='weights-sha', recipe_digest='q4-recipe', cc_releases={'cc.pack': 'r9'},
        fixture_digest='bench-fixture-v1',
    )
    pack_v2 = reuse.operation_compat_key(
        'pack', source_digest='weights-sha', recipe_digest='q4-recipe', cc_releases={'cc.pack': 'r9'},
        fixture_digest='bench-fixture-v2',
    )
    assert pack_v1 == pack_v2
    pack_diff_recipe = reuse.operation_compat_key(
        'pack', source_digest='weights-sha', recipe_digest='q2-recipe', cc_releases={'cc.pack': 'r9'},
        fixture_digest='bench-fixture-v1',
    )
    assert pack_diff_recipe != pack_v1

    for kind in ('native_result', 'measure', 'lab_result'):
        k_v1 = reuse.operation_compat_key(
            kind, input_digests={'pack': pack_v1}, fixture_digest='bench-fixture-v1',
            target_profile='spark-gb10', contract_sha256='contract-1',
        )
        k_v2 = reuse.operation_compat_key(
            kind, input_digests={'pack': pack_v2}, fixture_digest='bench-fixture-v2',
            target_profile='spark-gb10', contract_sha256='contract-1',
        )
        assert k_v1 != k_v2

    with Store(tmp_path / 'store') as store:
        store.create_task({'task_id': 'run1', 'objective': 'quantize & measure'})
        store.create_task({'task_id': 'run2', 'objective': 'measure on new fixture'})
        reuse.record_reusable_outcome(
            store, pack_v1, 'pack', 'run1', 'pack_node', 'obs-pack-1', 'succeeded',
            metadata={'artifact_id': 'pack-blob-1'},
        )
        inf_v1 = reuse.operation_compat_key(
            'native_result', input_digests={'pack': pack_v1}, fixture_digest='bench-fixture-v1',
            target_profile='spark-gb10', contract_sha256='contract-1',
        )
        inf_v2 = reuse.operation_compat_key(
            'native_result', input_digests={'pack': pack_v2}, fixture_digest='bench-fixture-v2',
            target_profile='spark-gb10', contract_sha256='contract-1',
        )
        reuse.record_reusable_outcome(
            store, inf_v1, 'native_result', 'run1', 'infer_node', 'obs-inf-1', 'succeeded',
            metadata={'obs_id': 'obs-inf-1'},
        )

        pack_decision = reuse.lookup_reusable(store, pack_v2, 'pack')
        assert pack_decision['action'] == 'reuse_receipt'
        assert pack_decision['record']['record_id'] == 'obs-pack-1'
        assert pack_decision['record']['lineage']['source_task_id'] == 'run1'

        inf_decision_same = reuse.lookup_reusable(store, inf_v1, 'native_result')
        assert inf_decision_same['action'] == 'reuse_receipt'

        inf_decision_new_fixture = reuse.lookup_reusable(store, inf_v2, 'native_result')
        assert inf_decision_new_fixture['action'] == 'dispatch'
        assert inf_decision_new_fixture['record'] is None


def test_lookup_reusable_inflight_and_stable_failure_and_excusal(tmp_path):
    with Store(tmp_path / 'store') as store:
        store.create_task({'task_id': 't1', 'objective': 'first'})
        store.create_task({'task_id': 't2', 'objective': 'second'})

        inflight_key = reuse.operation_compat_key('measure', input_digests={'cand': 'c1'}, fixture_digest='f1')
        att = store.create_attempt('t1', dict(kind='measure', idem_key='m1', fingerprint=inflight_key, request={'node_id': 'm_node'}))
        reuse.record_reusable_outcome(
            store, inflight_key, 'measure', 't1', 'm_node', att['attempt_id'], 'queued',
            metadata={'attempt_id': att['attempt_id']},
        )
        decision = reuse.lookup_reusable(store, inflight_key, 'measure')
        assert decision['action'] == 'link_inflight'
        assert decision['record']['task_id'] == 't1'
        assert decision['record']['attempt_id'] == att['attempt_id']
        assert decision['record']['node_id'] == 'm_node'

        store.transition_attempt('t1', att['attempt_id'], 'running')
        store.transition_attempt('t1', att['attempt_id'], 'succeeded', result_refs=[att['attempt_id'] + ':receipt'])
        promoted = reuse.lookup_reusable(store, inflight_key, 'measure')
        assert promoted['action'] == 'reuse_receipt'
        assert promoted['record']['attempt_id'] == att['attempt_id']

        fail_key = reuse.operation_compat_key('native_result', input_digests={'cand': 'bad'}, fixture_digest='f1')
        fail_att = store.create_attempt('t1', dict(kind='native_result', idem_key='bad1', fingerprint=fail_key, request={}))
        store.transition_attempt('t1', fail_att['attempt_id'], 'running')
        store.transition_attempt('t1', fail_att['attempt_id'], 'failed')
        reuse.record_reusable_outcome(
            store, fail_key, 'native_result', 't1', 'eval_bad', fail_att['attempt_id'], 'stable_failure',
            metadata={'cause': 'illegal_instruction_sm121', 'owner': 'kernel_team', 'attempt_id': fail_att['attempt_id']},
        )
        skipped = reuse.lookup_reusable(store, fail_key, 'native_result')
        assert skipped['action'] == 'skip_stable_failure'
        assert skipped['record']['cause'] == 'illegal_instruction_sm121'
        assert skipped['record']['owner'] == 'kernel_team'

        store.append_observation('t1', dict(
            kind='attempt_excused',
            values={'attempt_id': fail_att['attempt_id'], 'reason': 'transient driver fault'},
            host_run={'by': 'operator'},
        ))
        after_excuse = reuse.lookup_reusable(store, fail_key, 'native_result')
        assert after_excuse['action'] == 'dispatch'

        with pytest.raises(ValueError):
            reuse.record_reusable_outcome(store, fail_key, 'native_result', 't1', 'n', 'r', 'bogus_state')


def test_builder_cross_task_inflight_link_and_receipt_reuse_and_build_cache(store, tmp_path, monkeypatch, worker):
    _setup_fake_builder_env(tmp_path, monkeypatch)
    repo1 = tmp_path / 'repo1'
    commit = _make_git_repo(repo1, 'same-source')
    repo2 = tmp_path / 'repo2'
    shutil.copytree(repo1, repo2)

    store.create_task({'task_id': 'task_b', 'objective': 'second task'})
    store.create_task({'task_id': 'task_c', 'objective': 'third task'})

    req1 = dict(target='jetson-orin', source=dict(path=str(repo1), commit=commit), tag='factory/llamacpp:shared')
    req2 = dict(target='jetson-orin', source=dict(path=str(repo2), commit=commit), tag='factory/llamacpp:shared')

    builder = Builder(store)
    n1 = dict(builder._request(req1), node_id='node_a')
    n2 = dict(builder._request(req2), node_id='node_b')
    assert work_fingerprint(n1) == work_fingerprint(n2)

    first = builder.submit('t', req1, 'k1', node_id='build_a')
    assert first['state'] == 'queued'

    linked = builder.submit('task_b', req2, 'k2', node_id='build_b')
    assert linked['attempt_id'] != first['attempt_id']
    assert linked['task_id'] == 'task_b'
    assert len(list(builder.jobs.jobq_dir.glob('job-*.json'))) == 1

    worker()
    assert until(builder.jobs, first['attempt_id'])['state'] == 'succeeded'

    reused = builder.submit('task_c', req2, 'k3', node_id='build_c')
    assert reused['attempt_id'] != first['attempt_id']
    assert reused['task_id'] == 'task_c'
    assert reused['state'] == 'succeeded'
    assert len(list(builder.jobs.jobq_dir.glob('job-*.json'))) == 1

    entries = store.find_reuse(work_fingerprint(n1), kind='build')
    actions = {e['metadata'].get('action') for e in entries if e['metadata'].get('action')}
    assert 'link_inflight' in actions
    assert 'reuse_receipt' in actions

    events = telemetry.read_events(store.home)
    reuse_events = [e for e in events if e['event'] == 'reuse.decision']
    assert any(e['action'] == 'link_inflight' and e['task_id'] == 'task_b' for e in reuse_events)
    assert any(e['action'] == 'reuse_receipt' and e['task_id'] == 'task_c' for e in reuse_events)

    fresh_home = tmp_path / 'fresh_store'
    with Store(fresh_home) as fresh:
        fresh.create_task({'task_id': 'cached_task', 'objective': 'use cache'})
        fb = Builder(fresh)
        norm = fb._request(req1)
        cache_key = _build_cache_key(norm)
        assert cache_key is not None
        build_cache.record(fresh, cache_key, {'image_id': 'sha256:cached-img', 'status': 'success'})
        hit = fb.submit('cached_task', req1, 'from-cache', node_id='build_cached')
        assert hit['state'] == 'succeeded'
        receipt = json.loads(fresh.artifact_bytes('cached_task', hit['attempt_id'] + ':receipt'))
        assert receipt['image_id'] == 'sha256:cached-img'
        assert receipt['reused'] is True
