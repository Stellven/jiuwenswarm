import asyncio
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import capsule_swarm as swarm


@pytest.mark.parametrize('url', ['file:///tmp/repo', 'https://github.com/x/../repo',
                                'https://github.com@other.test/x/y', 'https://github.com/x/y?url=a'])
def test_only_public_github_repository_coordinates(url):
    with pytest.raises(ValueError):
        swarm.canonical_repo(url)


def test_duplicate_active_submission_is_one_durable_run(tmp_path, monkeypatch):
    async def exercise():
        event = asyncio.Event()

        async def worker(root, row):
            await event.wait()
            row['status'] = 'completed'
            swarm._save(root, row)

        monkeypatch.setattr(swarm, 'execute', worker)
        first = swarm.submit(tmp_path, 'https://github.com/antirez/ds4.git')
        again = swarm.submit(tmp_path, 'https://github.com/antirez/ds4')
        assert first['id'] == again['id']
        assert len(swarm.runs(tmp_path)) == 1
        event.set()
        await asyncio.gather(*swarm._ACTIVE)
        assert swarm.runs(tmp_path)[0]['status'] == 'completed'

    asyncio.run(exercise())


CATALOG = {
    'engine.pack': {'version': '1.0.0', 'operations': {
        'pack': {'job': 'pack weights', 'role': 'actor', 'takes': ['weights'], 'gives': ['pack']},
        'verify': {'job': 'verify weight format', 'role': 'checker', 'takes': ['pack'], 'gives': ['done']},
    }},
}


@pytest.mark.parametrize('line,decision,owner,operation,gap,status', [
    (2, 'reuse', 'engine.pack', 'pack', '', 'completed'),
    (2, 'reuse', 'engine.pack', 'verify', '', 'failed'),
    (2, 'upgrade', 'engine.pack', 'pack', 'No stride fixture', 'completed'),
    (2, 'upgrade', 'engine.pack', 'verify', 'No stride mutation test', 'completed'),
    (2, 'upgrade', 'missing', 'pack', 'Unknown owner', 'failed'),
    (2, 'upgrade', 'engine.pack', 'undeclared', 'Unobserved contract', 'failed'),
    (2, 'new', '', '', 'Separate typed stride planning operation', 'completed'),
    (7, 'new', '', '', 'Source anchor is absent', 'failed'),
    (2, 'new', 'engine.pack', 'pack', 'Old component is already the owner', 'failed'),
    (2, 'defer', '', '', 'Stride semantics lack a comparable reference', 'completed'),
    (2, 'defer', '', '', '', 'failed'),
])
def test_independent_pruning_requires_observed_scope(tmp_path, monkeypatch, line, decision, owner, operation, gap, status):
    calls = []

    async def turn(role, session, payload, timeout):
        calls.append(session)
        if role == 'source_locator':
            return {'paths': ['pack.c']}
        if role == 'component_extractor':
            assert any(row['job'] == 'pack weights' for row in payload['catalog']['relevant_operations'])
            return {'source_path': 'pack.c', 'line': line, 'mechanism': 'row sizing',
                    'actor_job': 'Compute block bytes', 'positive_case': 'aligned length',
                    'negative_case': 'wrong stride', 'limits': 'one layout'}
        assert set(payload['dispositions']) == {'reuse', 'upgrade', 'new', 'defer'}
        return dict(decision=decision, reason='Reviewed format support', existing_cc=owner, existing_operation=operation,
                    gap=gap, next_test='Compare native block sizes', evidence_ids=[])

    monkeypatch.setattr(swarm, '_sample', lambda *args: {'2': 'int bytes = rows * stride;'})
    lane = {'name': 'Weight formats'}
    asyncio.run(swarm._lane(lane, tmp_path, {'pack.c': 'oid'}, CATALOG, lambda: None, turn, revision='a' * 40))
    assert lane['status'] == status
    assert len(set(calls)) == len(calls)
    if status == 'completed':
        assert lane['result']['proof'] == 'source inspection'
        assert lane['result']['review']['decision'] == decision
        assert lane['result']['source_reference'] == dict(revision='a' * 40, path='pack.c', blob='oid', line=2)
        if owner:
            reference = lane['result']['review']['catalog_reference']
            assert (reference['cc'], reference['version'], reference['operation']) == (owner, '1.0.0', operation)
    else:
        assert lane['error']


def test_catalog_exposes_actor_and_checker_contracts_from_real_declarations():
    catalog = swarm._catalog(Path(swarm.__file__).with_name('ccs'))
    workbench = catalog['factory.source_workbench']['operations']
    assert workbench['edit']['role'] == 'actor'
    assert 'expected_sha256' in workbench['edit']['takes']
    assert workbench['verify_change']['role'] == 'checker'
    assert 'done' in workbench['verify_change']['gives']


@pytest.mark.parametrize('foreign_reference', [False, True])
def test_execute_passes_only_matching_evidence_to_review(tmp_path, monkeypatch, foreign_reference):
    from jiuwenswarm.factory import cc_factory

    repo = 'https://github.com/test/weights'
    rev = 'a' * 40
    evidence_file = tmp_path / 'failed.json'
    evidence_file.write_text('{"observed":"wrong row stride"}', encoding='utf-8')
    current = swarm.publish(tmp_path, repo, rev, evidence_file, name='Pack stride',
                            kind='CPU fixture', status='failed', detail='Packed block stride mismatched')
    evidence_file.write_text('{"other":"older format test passed"}', encoding='utf-8')
    stale = swarm.publish(tmp_path, repo, 'b' * 40, evidence_file, name='Pack stride', kind='CPU fixture',
                          status='passed', detail='Another revision matches')
    evidence_file.write_text('{"other":"different repository"}', encoding='utf-8')
    different = swarm.publish(tmp_path, 'https://github.com/test/other', rev, evidence_file, name='Pack stride',
                              kind='CPU fixture', status='passed', detail='Different repository passes')
    precedent = dict(id='prior', repo='https://github.com/test/previous', revision=rev, status='completed',
                     lanes=[dict(status='completed', result=dict(proposal=dict(
                         source_path='previous.c', line=10, mechanism='Pack stride sizing', actor_job='Pack weights'),
                         review=dict(decision='reuse')))])
    db = swarm._db(tmp_path)
    try:
        with db:
            db.execute('INSERT INTO runs VALUES (?, ?, ?)', ('prior', 1, json.dumps(precedent)))
    finally:
        db.close()

    async def turn(role, session, payload, timeout):
        if role == 'source_locator':
            return {'paths': ['pack.c']}
        assert [row['id'] for row in payload['evidence']] == [current]
        assert payload['evidence'][0]['status'] == 'failed'
        if role == 'component_extractor':
            return dict(source_path='pack.c', line=2, mechanism='Pack stride sizing', actor_job='Pack weights')
        assert [row['run_id'] for row in payload['related_findings']] == ['prior']
        assert payload['related_findings'][0]['scope'] == 'Historical source inspection only'
        return dict(decision='upgrade', reason='The owner packs weights; the fixture exposes a stride mismatch',
                    existing_cc='engine.pack', existing_operation='pack', gap='Incorrect packed block stride',
                    evidence_ids=[stale if foreign_reference else current], next_test='Compare stride against the reference')

    monkeypatch.setattr(swarm, '_sources', lambda directory, repo, pinned: (directory, rev, {'pack.c': 'oid'}))
    monkeypatch.setattr(swarm, '_catalog', lambda root: CATALOG)
    monkeypatch.setattr(swarm, '_sample', lambda *args: {'2': 'int bytes = rows * stride;'})
    monkeypatch.setattr(swarm, 'LANES', {'Weight formats': swarm.LANES['Weight formats']})
    monkeypatch.setattr(cc_factory, '_jiuwen_turn', turn)

    async def exercise():
        swarm.submit(tmp_path, repo)
        await asyncio.gather(*swarm._ACTIVE)

    asyncio.run(exercise())
    run = swarm.runs(tmp_path)[0]
    assert [row['id'] for row in run['evidence']] == [current]
    assert stale != current and different != current
    lane = run['lanes'][0]
    if foreign_reference:
        assert run['status'] == 'failed'
        assert lane['error'] == 'Review cited evidence outside the inspected repository revision'
    else:
        assert run['status'] == 'completed'
        assert lane['result']['review']['evidence_ids'] == [current]
        assert lane['result']['review']['evidence_used'][0]['status'] == 'failed'
        assert lane['result']['related_findings'][0]['run_id'] == 'prior'


def test_peer_evidence_reuses_only_exact_revision_and_bytes(tmp_path):
    revision = 'a' * 40
    artifact = tmp_path / 'gpu.json'
    artifact.write_text('{"test":"passed"}')
    repo = 'https://github.com/antirez/ds4'
    digest = swarm.publish(tmp_path, repo, revision, artifact, name='CUDA', kind='GPU', status='passed', detail='One upstream test')
    assert swarm.evidence_content(tmp_path, digest)[0] == artifact.read_bytes()
    assert swarm.evidence_content(tmp_path, '../x') is None
    db = swarm._db(tmp_path)
    try:
        with db:
            for key, rev in [('one', revision), ('two', 'b' * 40)]:
                db.execute('INSERT INTO runs VALUES (?,?,?)', (key, 1, json.dumps(dict(
                    id=key, repo=repo, status='completed', revision=rev, lanes=[]))))
    finally:
        db.close()
    other, same = swarm.runs(tmp_path)
    assert other['evidence'] == []
    assert same['evidence'][0]['download'].endswith(digest)


def test_retry_keeps_completed_lane_and_pin_and_records_failed_attempt(tmp_path, monkeypatch):
    completed = {'name': 'Weight formats', 'status': 'completed', 'result': {'proof': 'source inspection'}}
    failure = {'name': 'Expert execution', 'status': 'failed', 'error': 'Source exceeded inspection window',
               'sessions': ['first']}
    original = dict(id='a', status='partial', repo='https://github.com/test/test', revision='a'*40,
                    lanes=[completed, failure])
    db = swarm._db(tmp_path)
    try:
        with db:
            db.execute('INSERT INTO runs VALUES (?,?,?)', ('a', 1, json.dumps(original)))
    finally:
        db.close()
    monkeypatch.setattr(swarm, '_start', lambda root, row: row)
    retried = swarm.retry(tmp_path, 'a')
    assert retried['revision'] == original['revision']
    assert retried['lanes'][0] == completed
    assert retried['lanes'][1]['status'] == 'queued'
    assert retried['lanes'][1]['attempts'][0]['sessions'] == ['first']
    assert swarm.retry(tmp_path, 'a') == retried


def test_multimegabyte_source_keeps_small_numbered_evidence(tmp_path, monkeypatch):
    padding = b'/* padding in the translation unit */\n' * 110000
    data = padding + b'int cache_slots = 7;\n'
    def git(mirror, *args):
        return str(len(data)).encode() if args[1] == '-s' else data
    monkeypatch.setattr(swarm, '_git', git)
    lines = swarm._sample(tmp_path, {'engine.c': 'abc'}, 'engine.c', ['cache'])
    assert lines['110001'] == 'int cache_slots = 7;'
    assert len(lines) < 100


def test_retry_reads_tree_at_original_commit_after_upstream_moves(tmp_path, monkeypatch):
    pinned, head = 'a'*40, 'b'*40
    seen = []
    def git(path, *args, **kwargs):
        seen.append(args)
        if args[0] == 'rev-parse':
            return (head if args[1] == 'HEAD' else pinned).encode()
        if args[0] == 'ls-tree':
            assert args[-1] == pinned
            return b'100644 blob abc\tengine.c\0'
        return b''
    monkeypatch.setattr(swarm, '_git', git)
    _, actual, files = swarm._sources(tmp_path, 'https://github.com/example/project', pinned)
    assert actual == pinned and files == {'engine.c': 'abc'}
    assert ('fetch', '--no-tags', '--depth=1', 'origin', pinned) in seen
