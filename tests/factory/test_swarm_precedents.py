import json
import sqlite3

from jiuwenswarm.factory.swarm_precedents import lookup


def test_cross_project_findings_are_scoped_diverse_and_traceable(tmp_path):
    db = sqlite3.connect(tmp_path / 'swarm.sqlite')
    db.execute('CREATE TABLE runs (data TEXT)')
    proposal = dict(mechanism='blockwise causal topk', actor_job='capture replay', source_path='gpu.cu', line=21)
    for index, (repo, rev, state, mechanism) in enumerate([
        ('other', 'a'*40, 'completed', proposal['mechanism']),
        ('other', 'b'*40, 'completed', proposal['mechanism']),
        ('current', 'c'*40, 'completed', proposal['mechanism']),
        ('wrong', None, 'completed', proposal['mechanism']),
        ('weak', 'd'*40, 'failed', proposal['mechanism']),
        ('unrelated', 'e'*40, 'completed', 'walk file tree'),
    ]):
        finding = dict(proposal, mechanism=mechanism, actor_job='')
        lane = dict(status=state, result=dict(proposal=finding, review=dict(decision='extend')))
        run = dict(id=str(index), repo=repo, revision=rev, status='partial', lanes=[lane])
        db.execute('INSERT INTO runs VALUES (?)', (json.dumps(run),))
    db.commit()
    db.close()
    rows = lookup(tmp_path, 'CURRENT', proposal)
    assert [(r['run_id'], r['path'], r['line'], r['scope']) for r in rows] == [
        ('1', 'gpu.cu', 21, 'Historical source inspection only')]
