"""Revise a proved handoff through two authenticated Scheduler requests."""
import asyncio
import json

import pytest


@pytest.mark.parametrize('mode', ['classic', 'managed'])
def test_authenticated_replan_keeps_accepted_input(tmp_path, monkeypatch, mode):
    from jiuwenswarm.factory import ai_planner, api, contract, requirements, scheduler, scheduler_actions, scheduler_handoff
    from jiuwenswarm.factory.store import Store
    from test_planner_open_means_and_presets import MIMO_CONTRACT, mimo_plan_ir

    task_input = requirements.load(MIMO_CONTRACT)
    plan = tmp_path / 'plan'
    intent_id = 'intent-20261201T000000Z-abcdef'

    async def invoke(prompt, system):
        return dict(text=json.dumps(mimo_plan_ir()), identity='review-fixture')

    raw_yaml = MIMO_CONTRACT.read_bytes()
    synthesize = ai_planner.synthesize
    first = asyncio.run(synthesize(task_input, plan, invoke=invoke, intent_run_id=intent_id, raw_contract_yaml=raw_yaml))
    assert first['state'] == 'succeeded', first
    home = tmp_path / 'actual-factory'
    options = {'isolate_task': True} if mode == 'managed' else {}
    accepted = scheduler_handoff.ingest_graph_for_scheduler(plan / 'graph.json', home, **options)
    task_id = accepted['task_id']
    handoff = home / 'planner_handoff'
    if mode == 'managed':
        handoff /= task_id
    # The host receipt owns the admitted lineage, even if presentation metadata is stale.
    meta = handoff / 'metadata.json'
    meta.write_text(json.dumps(json.loads(meta.read_text()) | {'source_intent_id': 'foreign-intent'}))

    observed = []

    async def capture(inputs, directory, **kwargs):
        observed.append((inputs, directory, kwargs))
        return await synthesize(inputs, directory, **(kwargs | {'invoke': invoke}))

    monkeypatch.setattr(ai_planner, 'synthesize', capture)
    monkeypatch.chdir(tmp_path)
    node_id = 'inspect_engine'
    with Store(home) as store:
        for version in (2, 3):
            evidence = store.append_observation(task_id, dict(kind='observation', values={'version': version}))
            turn = scheduler.issue_turn(store, task_id, node_id, version, deadline_s=120)
            with monkeypatch.context() as patch:
                patch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
                patch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
                submitted = api.dispatch(store, task_id, 'scheduler.replan', {'inputs': dict(
                    node_id=node_id, reason=f'Refine the inspection step for revision {version}.',
                    evidence_ids=[evidence['obs_id']],
                )})['result']
            assert submitted['admitted'], submitted
            scheduler.close_turn(store, task_id, turn['turn_id'], 0)
            result, = scheduler_actions.run_replans(store, task_id)
            assert result['request_id'] == submitted['request_id']

            inputs, directory, kwargs = observed[-1]
            assert kwargs['intent_run_id'] == intent_id
            assert kwargs['raw_contract_yaml'] == raw_yaml
            assert requirements.dump_yaml(task_input) == requirements.dump_yaml(inputs)
            assert directory.is_relative_to(handoff / 'replans')
            assert json.loads(kwargs['initial_feedback']['reply'])['graph_id'] == (
                plan.name if version == 2 else observed[0][1].name
            )
            assert result['outcome'] == 'revised', result
            task = store.get_task(task_id)
            revision = contract.load_for_task(task, task['contract_id'])
            assert revision['version'] == version
            assert revision.path.parent == handoff / 'revisions'
