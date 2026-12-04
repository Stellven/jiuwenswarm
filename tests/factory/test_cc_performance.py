"""Performance evidence shown to agents through the existing scheduler and discovery paths."""
from pathlib import Path
import json

import pytest

from jiuwenswarm.factory import capsule_swarm, cc_performance, scheduler
from jiuwenswarm.factory.contract import load
from jiuwenswarm.factory.contract_v2 import file_sha256
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import seed_plan

from test_node_contracts import write_contract
from test_node_finalize import preliminary_nodes
from test_node_kit_fixtures import contract_capsules


FACTORY = Path(cc_performance.__file__).parent
CPU = 'backend.build_cpu_weight_repack'
CHECKPOINT = 'weights.build_checkpoint_reader'


def _report(contract):
    return dict(valid=True, outcome='completed', verdict='pass', contract_sha256=file_sha256(contract.path),
                setup=dict(profile='spark-gb10'), results=[
                    dict(test_id='ttft', request='p512', arm=arm, metric='client_ttft_ms', unit='ms',
                         samples=[value] * 5) for arm, value in [('A', 50), ('C3', 41)]],
                checks=[dict(arm=arm, check=check, verdict='pass') for arm, check in [
                    ('A', 'server_token_count'), ('C3', 'server_token_count'), ('C3', 'gate_set_activation'),
                    ('C3', 'gate_unset_parity')]])


@pytest.mark.parametrize(('change', 'status'), [
    ('none', 'checked_pair'),
    ('hardware', 'unmatched_setup'),
    ('contract', 'unmatched_contract_or_invalid'),
    ('activation', 'unresolved_checks'),
    ('correctness', 'unresolved_checks'),
    ('workload', 'unresolved_workload'),
    ('duplicate', 'unresolved_pair'),
    ('samples', 'unresolved_pair'),
    ('malformed_samples', 'unresolved_pair'),
    ('malformed_rows', 'malformed_report'),
    ('legacy', 'unmatched_contract_or_invalid'),
    ('missing_setup', 'unmatched_setup'),
])
def test_projection_preserves_matching_controls_and_uncertainty(tmp_path, change, status):
    contract = load(FACTORY / 'contracts' / 'star-deepseek-v2.json')
    report = _report(contract)
    if change == 'hardware':
        report['setup']['profile'] = 'cpu-only'
    elif change == 'contract':
        report['contract_sha256'] = '0' * 64
    elif change in ('activation', 'correctness'):
        check = 'gate_set_activation' if change == 'activation' else 'gate_unset_parity'
        report['checks'] = [row for row in report['checks'] if row['check'] != check]
    elif change == 'workload':
        report['results'][1].pop('request')
    elif change == 'duplicate':
        report['results'].append(dict(report['results'][1], samples=[90] * 5))
    elif change == 'samples':
        report['results'][1]['samples'] = [40]
    elif change == 'malformed_samples':
        report['results'][1]['samples'] = 40
    elif change == 'malformed_rows':
        report['checks'].append(dict(check='gate_set_activation'))
    elif change == 'legacy':
        report.pop('contract_sha256')
    elif change == 'missing_setup':
        report['setup'] = None
    with Store(tmp_path) as store:
        store.create_task(dict(task_id='perf', objective='Reduce first-token time'))
        assert cc_performance.context(store, 'perf', contract)['status'] == 'needs_target_evidence'
        row = store.append_observation('perf', dict(kind='lab_report', values=report))
        view = cc_performance.context(store, 'perf', contract)
    assert view['primary_kpi']['id'] == 'client_ttft_ms'
    assert view['primary_kpi']['better'] == 'lower' and view['target']['requires']['sm'] == '121'
    assert '--cpu-moe' in view['workload']['argv']
    assert view['workload']['requests']['p512']['rendered_prompt_tokens'] == 512
    evidence, = view['reports']
    assert evidence['id'] == row['obs_id']
    actual = evidence.get('comparisons', [evidence])[0]
    assert actual['status'] == status
    if change == 'none':
        assert view['status'] == 'checked_pair_available'
        assert actual['baseline'] == 'A' and actual['arm'] == 'C3'
        assert actual['baseline_measurement'] == dict(median=50, samples=5)
        assert actual['candidate_measurement'] == dict(median=41, samples=5)
        assert evidence['baseline_signals'][0]['metric'] == 'client_ttft_ms'
    else:
        assert view['status'] == 'needs_target_evidence'
        assert 'candidate_measurement' not in actual


def test_catalog_exposes_cpu_treatment_and_correctness_prerequisite_without_ranking():
    catalog = capsule_swarm._catalog(FACTORY / 'ccs')
    cpu = catalog[CPU]['performance_scope']
    prerequisite = catalog[CHECKPOINT]['performance_scope']
    assert cpu['acceptance_type'] == 'performance' and 'B.cpu_expert_lane' in cpu['modifies_region']
    assert cpu['activation_env']['LLAMA_CPU_REPACK_IQ2_XXS'] == '1'
    assert prerequisite['acceptance_type'] == 'prerequisite' and prerequisite['atlas_kind'] == 'builder'
    assert catalog[CHECKPOINT]['operations']


def test_combined_treatment_compares_only_to_its_declared_parent(tmp_path):
    original = load(FACTORY / 'contracts' / 'star-deepseek-v2.json')
    arm = next(row for row in original['arms'] if row['id'] == 'D')
    arm['from'] = 'A+'
    path = tmp_path / 'contract.json'
    path.write_text(json.dumps(original), encoding='utf-8')
    contract = load(path)
    report = _report(contract)
    report['release_digest'] = 'c' * 64
    baseline, candidate = report['results']
    report['results'] = [baseline, dict(baseline, arm='A+', samples=[45] * 5), dict(candidate, arm='D')]
    report['checks'] = [
        dict(row, arm='D') if row['arm'] == 'C3' else dict(row, arm='A+') for row in report['checks']]
    with Store(tmp_path / 'store') as store:
        store.create_task(dict(task_id='perf', objective='Compare the combined arm with native cache enabled'))
        store.append_observation('perf', dict(kind='lab_report', values=report))
        evidence, = cc_performance.context(store, 'perf', contract)['reports']
    pair, = evidence['comparisons']
    assert evidence['release_digest'] == report['release_digest']
    assert pair['status'] == 'checked_pair' and pair['arm'] == 'D'
    assert pair['baseline'] == 'A+' and pair['baseline_measurement']['median'] == 45


@pytest.mark.parametrize(('control', 'check', 'status'), [
    ('A', False, 'unresolved_checks'),
    ('S', True, 'unresolved_control'),
    (None, True, 'unresolved_control'),
])
def test_missing_treatment_checks_and_noncontrols_remain_unresolved(control, check, status):
    contract = load(FACTORY / 'contracts' / 'star-deepseek-v2.json')
    report = _report(contract)
    report['results'][0]['arm'] = control or 'A'
    arms = {'A': {'role': 'baseline'}, 'S': {'role': 'yardstick'}, 'C3': {'role': 'candidate', 'from': control}}
    correctness = contract['correctness']['checks'] if check else []
    pair, = cc_performance._comparisons(report, arms, {'id': 'client_ttft_ms', 'unit': 'ms'}, {'p512'}, correctness, 5)
    assert pair['status'] == status and 'candidate_measurement' not in pair


@pytest.mark.usefixtures('contract_capsules')
def test_model_brief_carries_first_token_context_and_frozen_workload(tmp_path, monkeypatch):
    from jiuwenswarm.factory import scheduler_brief

    monkeypatch.setattr(scheduler_brief, 'MODEL_BRIEF_BYTES', 48000)
    with Store(tmp_path / 'task') as store:
        store.create_task(dict(task_id='perf', objective='Reduce first-token time',
                               contract_id=write_contract(tmp_path, preliminary_nodes())))
        seed_plan(store, store.get_task('perf'))
        brief = scheduler.finalize_brief(store, 'perf', 'integrate', model_packet=True)
    assert brief['performance_context']['status'] == 'needs_target_evidence'
    assert brief['performance_context']['primary_kpi']['id'] == 'client_ttft_ms'
    assert '--cpu-moe' in brief['performance_context']['workload']['argv']
    assert scheduler_brief._size(brief) <= 48000
