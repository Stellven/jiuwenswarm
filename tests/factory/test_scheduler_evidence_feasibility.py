"""Scheduler evidence planning and repair through admitted contracts."""

from jiuwenswarm.factory import scheduler, scheduler_actions
from jiuwenswarm.factory.taskgraph import seed_plan

from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, preliminary_nodes
from test_node_kit_fixtures import contract_capsules  # noqa: F401
from test_scheduler_revise import fail


CRITERION = 'The candidate and stock outputs match byte for byte with the gate unset.'
REPLACEMENT = 'The gate can be unset.'


def prepare(store, tmp_path, *, by='scheduler-agent'):
    store.create_task(dict(task_id='rv', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           constraints={'scheduler': {'max_node_attempts': 3}}))
    seed_plan(store, store.get_task('rv'))
    store.advance_decision('rv', 0, {'hypothesis': 'preserve stock results'})
    final = good_final()
    final['outputs'][0]['criteria'].append(CRITERION)
    assert scheduler.finalize(store, 'rv', 'integrate', final, 'initial evidence approach', by=by)['admitted']
    return final


def test_failed_check_can_change_evidence_guidance_while_preserving_criteria(store, tmp_path, contract_capsules):
    final = prepare(store, tmp_path)
    brief = scheduler.finalize_brief(store, 'rv', 'integrate')
    verify = brief['capsules'][CC]['capability_evidence']['verify']
    assert verify['checker'] and not verify['actor'] and verify['result_fields']
    failed = fail(store)

    weaker = good_final()
    dropped = scheduler_actions.revise_final(store, 'rv', 'integrate', weaker, 'drop missing proof')
    assert not dropped['admitted'] and any(CRITERION in reason for reason in dropped['problems'])

    weaker['outputs'][0]['criteria'].append(REPLACEMENT)
    weakened = scheduler_actions.revise_final(store, 'rv', 'integrate', weaker, 'replace the criterion')
    assert not weakened['admitted'] and any(CRITERION in reason for reason in weakened['problems'])

    final.setdefault('briefing', {})['summary'] = 'Compare the retained candidate and stock result records with the gate unset.'
    turn = scheduler.issue_turn(store, 'rv', 'integrate', 1, deadline_s=600, mode='revise', check_id=failed)
    assert scheduler.finalize_brief(store, 'rv', 'integrate')['failure']['failed_check'] == failed
    updated = scheduler_actions.revise_final(
        store, 'rv', 'integrate', final, 'The retained result can prove the same behavior',
        dict(what_failed='Runtime trace unavailable', what_to_change='Cite the result record', evidence_ids=[failed]),
        turn=turn['token'],
    )
    assert updated['admitted'], updated
    assert scheduler.recorded_finals(store, 'rv')[-1]['final']['outputs'][0]['criteria'] == final['outputs'][0]['criteria']
    assert scheduler_actions.worker_brief_for(store, 'rv', scheduler._graph(store, 'rv')['nodes'][0])[
        'what_to_change'] == 'Cite the result record'


def test_operator_criterion_remains_binding_after_a_scheduler_revision(store, tmp_path, contract_capsules):
    final = prepare(store, tmp_path, by='operator')
    fail(store)
    final['outputs'][0]['criteria'].append('Include the byte count in the result record.')
    assert scheduler_actions.revise_final(store, 'rv', 'integrate', final, 'add a diagnostic')['admitted']

    fail(store)
    final['outputs'][0]['criteria'].remove(CRITERION)
    final['outputs'][0]['criteria'].append(REPLACEMENT)
    result = scheduler_actions.revise_final(store, 'rv', 'integrate', final, 'replace the operator proof')
    assert not result['admitted'] and any(CRITERION in reason for reason in result['problems'])
