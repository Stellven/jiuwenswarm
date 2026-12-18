"""Offline checks for the non-activating Planner trial. No live compilation or TLC."""
from pathlib import Path
import runpy

import pytest


@pytest.mark.parametrize('failure', [None, 'wrong_graph', 'control_changed', 'stale_identity'])
def test_read_only_planner_trial(tmp_path, monkeypatch, failure):
    adapter = Path(__file__).resolve().parents[2] / 'packages/software-factory-rsi/integrations/m2/planner_trial.py'
    run = runpy.run_path(str(adapter))['run']
    module = run.__globals__
    versions = module['versions']
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(tmp_path))
    versions.initialize(tmp_path)
    before = (tmp_path / 'versions.sqlite').read_bytes()
    jar = tmp_path / 'verifier'
    jar.write_bytes(b'offline verifier')
    monkeypatch.setattr(module['tla_check'], 'tools', lambda: (None, jar))

    def original(config, role):
        history = {'run_id': role, 'handoff': {'plan_record_sha256': role}}
        record = {'task_input': {'sha256': role}, 'catalog_sha256': 'catalog'}
        return history, record, {'objective': role, 'workspace_resources': 'private'}, {}, {}, {'sha256': 'catalog'}

    def proof(config, identity, candidate, *, trial_only):
        assert trial_only and candidate == b'candidate'
        return {'diagnosis_ref': 'finding', 'attempt_id': config['attempt_id']}

    def evaluate(case, catalog, source, folder, target=None):
        name = folder.name
        digest = {'parent': 'original', 'candidate': 'corrected', 'control-parent': 'preserved',
                  'control-candidate': 'preserved'}[name]
        if (failure == 'wrong_graph' and name == 'candidate') or (
                failure == 'control_changed' and name == 'control-candidate'):
            digest = 'other'
        return {'passed': True, 'graph_sha256': digest, 'expected_graph_sha256': 'corrected'}, {'n': {'limit': 8}}

    monkeypatch.setitem(module, 'original', original)
    monkeypatch.setitem(module, 'correction', lambda *_: {'node': 'n', 'previous': {'limit': 8}, 'expected': {'limit': 4}})
    monkeypatch.setitem(module, 'proposal_authority', proof)
    monkeypatch.setitem(module, 'evaluate', evaluate)
    monkeypatch.setitem(module, 'parent_graph', lambda *_: pytest.fail('must not cache trial graphs'))
    monkeypatch.setattr(versions, 'initialize', lambda *_: pytest.fail('must not initialize releases'))
    monkeypatch.setattr(versions, 'activate', lambda *a, **kw: pytest.fail('must not activate'))
    config = {'defect': {'home': str(tmp_path)}, 'attempt_id': 'attempt'}
    preview = run(config, 'preview')
    assert preview['status'] == 'reproduced'
    assert 'workspace_resources' not in preview['inputs']['task_input']
    config['expected_identity'] = preview['identity']
    if failure == 'stale_identity':
        config['expected_identity']['head'][0] += 1
        with pytest.raises(ValueError, match='active parent changed'):
            run(config, 'trial', b'candidate')
    else:
        result = run(config, 'trial', b'candidate')
        assert result['status'] == ('rejected' if failure else 'verified')
        assert 'head' not in result
    assert (tmp_path / 'versions.sqlite').read_bytes() == before
