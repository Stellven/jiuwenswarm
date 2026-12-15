"""Controller recovery of a candidate rejected by Source Workbench before review."""
import json
import sys

import pytest

from test_scheduler_iteration_exhaustion import case, source_failure  # noqa: F401


@pytest.mark.parametrize('case', ['cold-serial', 'cold-parallel', 'fix-zero', 'run-cap', 'wall-cap', 'node-cap',
                                 'owner-cap', 'node-hold', 'operator-hold', 'no-grant', 'empty-grants',
                                 'stale-binding', 'submitted-cap', 'dispatch-guard', 'read-only', 'inspect-only',
                                 'no-local-commits', 'no-task-workspace-write'])
@pytest.mark.asyncio
async def test_cold_source_preflight_respects_current_authority_and_budgets(store, source_failure, case, monkeypatch):
    from jiuwenswarm.factory import final_binding, run_pause, scheduler, scheduler_actions, taskgraph
    from jiuwenswarm.factory.controller import Controller

    task_id, key, binding, check = source_failure
    calls = []

    def forbidden_scheduler(*args, **kwargs):
        pytest.fail('This disposition cannot start a Scheduler turn')

    async def actor(request):
        calls.append(json.loads(request.params['query']))
        yield {'event_type': 'chat.final', 'content': 'Offline Actor inspected the current repair'}

    grants = {'no-grant': ['workspace.write'], 'empty-grants': []}.get(case, ['process.exec'])
    if case == 'cold-serial':
        # An observation published with Actor authority cannot become a host authorization.
        store.scoped(task_id).append_observation(task_id, dict(kind=scheduler_actions.PREFLIGHT_REPAIR_KIND,
                                                               values=dict(node_id=key, actor_repair={})))
    ctrl = Controller(store=store, scheduler=forbidden_scheduler, facade=actor, grants=grants)
    state = ctrl._load(task_id)
    if case == 'run-cap':
        state['turns'] = 10
    if case == 'wall-cap':
        state['active_s'] = 300
    if case in {'node-cap', 'owner-cap'}:
        state['turns'] = 1
        state['nodes'] = {key: {'turns': 1, 'gen': 1}}
    if case == 'operator-hold':
        pause = run_pause.pause(store, task_id, 'Explicit operator stop')
    if case == 'node-hold':
        taskgraph.operator_patch(store, task_id, 'hold', key, 'Node owner stop')
    if case == 'dispatch-guard':
        original = taskgraph._check_dispatch_nodes

        def guard(host, task_id, node_id, nodes):
            if node_id == key:
                raise ValueError('Administrative dispatch guard remains closed')
            return original(host, task_id, node_id, nodes)

        monkeypatch.setattr(taskgraph, '_check_dispatch_nodes', guard)
    if case == 'stale-binding':
        # Bindings from other dispatches cannot authorize this result even under the same final.
        monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: dict(binding, digest='f' * 64))
    if case in {'read-only', 'inspect-only'}:
        from jiuwenswarm.factory.source_check_evidence import CC

        original_actor_kits = scheduler.actor_kits

        def single_operation(*args, **kwargs):
            kits = original_actor_kits(*args, **kwargs)
            if CC in kits:
                kits[CC]['capabilities'] = [case.split('-')[0]]
            return kits

        monkeypatch.setattr(scheduler, 'actor_kits', single_operation)
    if case == 'submitted-cap':
        # A submitted negative verdict can consume its ordinary Actor fix allowance.
        item, = scheduler.next_work(store, task_id)['runnable']
        scheduler_actions.record_fix_turn(store, task_id, item, 1)
        state['turns'] = 1
    ctrl._save(task_id, state)
    result = await ctrl.run(task_id)

    assert scheduler.turn_outcomes(store, task_id, key) == []
    assert result['outcome'] == 'paused'
    if case.startswith('cold-'):
        [query] = calls
        assert query['node_id'] == key and query['node']['final_contract'] == binding['final_digest']
        assert query['node']['capsule_repairs']['host_preflight']
        [finding] = query['node']['capsule_repairs']['findings']
        assert finding['binding'] == binding['digest']
        [decision] = scheduler_actions._preflight_repairs(store, task_id, key)
        assert decision['check_id'] == check['obs_id']
        assert decision['generation'] == check['generation']
        [fix] = scheduler_actions._records(store, task_id, scheduler_actions.FIX_TURN_KIND)
        assert fix[1]['preflight_authorization'] == decision['obs_id']
        assert fix[1]['binding'] == binding['digest']
        assert result['budget_used']['turns'] == 1
        assert len(scheduler.recorded_finals(store, task_id)) == 1
        assert not run_pause.records(store, task_id)[:-1]  # cold admission required no operator action
        assert run_pause.resume(store, task_id, 'Offline exact release')['pause'] == result['paused']['obs_id']
        restarted = Controller(store=store, scheduler=forbidden_scheduler, facade=actor, grants=grants)
        assert (await restarted.run(task_id))['paused']['failure_classification'] == 'source_preflight_blocked'
        assert len(calls) == len(scheduler_actions._preflight_repairs(store, task_id, key)) == 1
        assert len(scheduler_actions._records(store, task_id, scheduler_actions.FIX_TURN_KIND)) == 1
    else:
        assert not calls
        assert not scheduler_actions._preflight_repairs(store, task_id, key)
        if case == 'operator-hold':
            assert result['paused']['obs_id'] == pause['obs_id']
        elif case == 'node-hold':
            assert result['held_nodes'] == {key: 'Node owner stop'}
        elif case == 'submitted-cap':
            assert 'failed its check under all 1 final contracts' in result['stop_reason']
        else:
            assert result['paused']['failure_classification'] == 'source_preflight_blocked'
            assert check['obs_id'] in result['paused']['reason']


@pytest.mark.asyncio
async def test_preflight_reservation_survives_controller_crash(store, source_failure):
    from jiuwenswarm.factory import scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller

    task_id, key, _, _ = source_failure
    ctrl = Controller(store=store, grants=['process.exec'])
    state = ctrl._load(task_id)
    ctrl._revise_failed(task_id, state)
    item, = scheduler.next_work(store, task_id)['runnable']
    assert ctrl._reserve_source_preflight(store.get_task(task_id), state, item)
    assert ctrl._load(task_id)['turns'] == 0  # The process stopped before persisting its session.
    assert not ctrl._reserve_source_preflight(store.get_task(task_id), state, item)

    async def unexpected_actor(request):
        pytest.fail('A reserved Actor turn cannot be replayed')
        yield

    def unexpected_scheduler(*args, **kwargs):
        pytest.fail('A reserved Actor turn cannot become a Scheduler turn')

    restarted = Controller(store=store, grants=['process.exec'], facade=unexpected_actor, scheduler=unexpected_scheduler)
    result = await restarted.run(task_id)
    assert result['paused']['failure_classification'] == 'source_preflight_blocked'
    assert result['budget_used']['turns'] == restarted._load(task_id)['nodes'][key]['turns'] == 1
    assert len(scheduler_actions._records(store, task_id, scheduler_actions.FIX_TURN_KIND)) == 1


@pytest.mark.parametrize('fault', ['different-reservation', 'corrupt-audit'])
def test_source_authorization_is_revalidated_at_reservation(store, source_failure, monkeypatch, fault):
    from jiuwenswarm.factory import node_check, scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.source_check_evidence import CC
    from test_node_kit_fixtures import RoleReviewer

    task_id, key, _, rejected = source_failure
    ctrl = Controller(store=store, grants=['process.exec'])
    state = ctrl._load(task_id)
    ctrl._revise_failed(task_id, state)
    item, = scheduler.next_work(store, task_id)['runnable']
    if fault == 'different-reservation':
        evidence = store.append_observation(task_id, dict(kind='source_map', values=dict(node_id=key)))
        replacement = node_check.NodeChecks(store, reviewer=RoleReviewer()).start(
            task_id, key, 'cc:' + CC, candidates={'map': {'refs': {'evidence_ids': [evidence['obs_id']]}}},
            step_claim='Review a newer candidate', background=False)
        assert replacement['request_seq'] > rejected['request_seq']
    else:
        read = store.artifact_bytes
        audit_id = rejected['source_checker_audit']['artifact_id']
        monkeypatch.setattr(store, 'artifact_bytes',
                            lambda task, ref: b'corrupt' if ref == audit_id else read(task, ref))
    assert not ctrl._reserve_source_preflight(store.get_task(task_id), state, item)
    assert not scheduler_actions._records(store, task_id, scheduler_actions.FIX_TURN_KIND)


@pytest.mark.parametrize('case', ['cap-gen6', 'cap-gen6-reviewer-fail'])
@pytest.mark.asyncio
async def test_cap3_generation6_corrects_source_through_bound_mcp_once(store, source_failure, monkeypatch, case):
    from hashlib import sha256

    from jiuwenswarm.ccv2.agent_mcp import build
    from jiuwenswarm.factory import actor_source_tools, final_binding, node_check, node_worker, run_pause, scheduler
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.source_check_evidence import CC
    from test_node_kit_fixtures import RoleReviewer

    task_id, key, binding, rejected = source_failure
    task = store.get_task(task_id)
    checkout = store.home / 'agent-workspace' / task['source']['subpath']
    assert binding['generation'] == 6
    assert task['constraints']['scheduler']['max_node_attempts'] == 3
    finals = scheduler.recorded_finals(store, task_id)
    history = scheduler.turn_outcomes(store, task_id)
    assert len(finals) == 3 and len(history) == 2
    for name, value in dict(FACTORY_TASK_ID=task_id, FACTORY_NODE_ID=key, FACTORY_WORKSPACE=checkout,
                            FACTORY_PYTHON=sys.executable, FACTORY_ACTOR_DISPATCH_DIGEST=binding['digest']).items():
        monkeypatch.setenv(name, str(value))
    grants = task['allowed_effects']
    catalog = node_worker.actor_catalog([node_check.capsule_folder(CC).parent], store.home / 'ccstore',
                                      grants, checkout, store.home, task_id, key)
    peer = build(catalog)
    actor_source_tools.register(peer, catalog)
    rejected_by_reviewer = case.endswith('reviewer-fail')

    class Reviewer(RoleReviewer):
        def __call__(self, prompt, *, role, workspace):
            reply = json.loads(super().__call__(prompt, role=role, workspace=workspace))
            if rejected_by_reviewer:
                reply['verdict'] = 'fail'
                reply['rules'][0]['status'] = 'fail'
                reply['findings'] = [dict(severity='blocker', what='Fixture review rejected the claim',
                                          evidence=reply['rules'][0]['evidence'])]
            return json.dumps(reply)

    reviewer = Reviewer()
    checks = node_check.NodeChecks(store, reviewer=reviewer)
    calls = []
    accepted = []

    async def actor(request):
        query = json.loads(request.params['query'])
        calls.append(query)
        repair, = query['node']['capsule_repairs']['findings']
        assert repair['obs_id'] == rejected['obs_id'] and repair['binding'] == binding['digest']
        assert query['node']['final_contract'] == binding['final_digest']
        data = (checkout / 'fixture.c').read_bytes()
        start = 0
        for line in data.splitlines(keepends=True):
            end = start + len(line)
            raw = await peer.call_tool('cc_source_recheck_ranges', dict(
                expected_head=task['source']['pre_integration_commit'],
                ranges=[dict(path='fixture.c', sha256=sha256(data).hexdigest(), offset=start, end_offset=end)]))
            proof = raw[1] if isinstance(raw, tuple) else json.loads(raw[0].text)
            obs = store.append_observation(task_id, dict(kind='source_map', values=dict(
                node_id=key, output='map', workbench=proof['workbench'])))
            inputs = {'refs': {'evidence_ids': [obs['obs_id']]}}
            verdict = checks.start(task_id, key, 'cc:' + CC, candidates={'map': inputs},
                                   step_claim='Review the exact source extent', background=False)
            if rejected_by_reviewer:
                assert verdict['outcome'] == 'fail'
                submitted = store.read(task_id, verdict['obs_id'])['values']
                assert submitted['agent_reply']['verdict'] == 'fail' and submitted['source_checker_prompt']
                break
            assert verdict['passed'], verdict
            digest = node_check._subject(store, task_id, 'evidence', inputs)[0]
            assert verdict['candidates'] == {'map': digest}
            trace, = reviewer.packets[-1]['traces']['source_claims']
            assert trace['candidate_sha256'] == digest
            assert trace['ranges'][0]['span_sha256'] == sha256(line).hexdigest()
            accepted.append(digest)
            start = end
        if not rejected_by_reviewer:
            run_pause.pause(store, task_id, 'Offline fixture completed both checks')
        yield {'event_type': 'chat.final', 'content': 'Submitted fixture evidence'}

    def unexpected_scheduler(*args, **kwargs):
        pytest.fail('A cap disposition must not start a new Scheduler turn')

    ctrl = Controller(store=store, scheduler=unexpected_scheduler, facade=actor, grants=grants)
    state = ctrl._load(task_id)
    state.update(turns=7, nodes={key: {'turns': 7, 'gen': 1}})
    ctrl._scheduler_gave_up(task_id, state, key, 'revise', 'cap', rejected['obs_id'])
    result = await ctrl.run(task_id)
    assert result['outcome'] == 'paused' and result['budget_used']['turns'] == 8
    assert ctrl._load(task_id)['nodes'][key]['turns'] == 8
    assert len(calls) == 1
    if rejected_by_reviewer:
        assert len(reviewer.packets) == 1
        assert 'failed its check under all 3 final contracts' in result['stop_reason']
    else:
        assert len(reviewer.packets) == len(set(accepted)) == 2
    assert scheduler.recorded_finals(store, task_id) == finals
    assert scheduler.turn_outcomes(store, task_id) == history
    assert final_binding.frozen_binding(store, task_id, key) == binding
