import pytest

from jiuwenswarm.factory.node_check import review_record


@pytest.mark.parametrize('kind,visible', [('engine_map', True), ('engine_inventory', False)])
def test_review_retains_only_declared_immutable_engine_map_hypotheses(kind, visible):
    values = {
        'hypothesis': 'private outer rationale',
        'investigations': [
            {'arm': 'matvec', 'hypothesis': 'Prefetch reduces matched stalls.',
             'reasoning': 'private rationale',
             'paired_lab_measurement': {'hypothesis': 'private nested speculation', 'metric': 'kernel time'}},
            {'arm': 'other', 'hypothesis': {'reasoning': 'unvalidated structured reasoning'}, 'activation': 'fixed'},
            'legacy malformed row',
        ],
    }
    original = dict(obs_id='candidate-id', kind=kind, values=values, source_artifacts=['profile'])
    seen = review_record(original)
    assert seen['obs_id'] == 'candidate-id' and seen['source_artifacts'] == ['profile']
    assert (seen['values']['investigations'][0].get('hypothesis') == 'Prefetch reduces matched stalls.') is visible
    assert 'hypothesis' not in seen['values']
    assert 'hypothesis' not in seen['values']['investigations'][1]
    assert 'reasoning' not in seen['values']['investigations'][0]
    assert seen['values']['investigations'][0]['paired_lab_measurement'] == {'metric': 'kernel time'}
    assert original['values']['investigations'][0]['hypothesis'] == 'Prefetch reduces matched stalls.'


def test_review_keeps_builder_decision_protected_from_engine_map_exception():
    record = {'decision_id': 'private', 'rev': 1, 'kind': 'engine_map',
              'values': {'investigations': [{'hypothesis': 'private decision'}]}}
    projected = review_record(record)
    assert 'values' not in projected and 'withheld' in projected
