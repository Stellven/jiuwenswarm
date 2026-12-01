"""Exercise native handoff, scheduler revision, and fresh closure with fixture reviewers."""
import hashlib
import json
from pathlib import Path
import shutil

import pytest

from jiuwenswarm.factory import node_check, node_finalize, planner, run_pause, scheduler, scheduler_actions
from jiuwenswarm.factory import scheduler_handoff, taskgraph
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.store import Store

from test_node_check import git
from test_node_contracts import tiny_nodes, write_contract
from test_node_finalize import CC
from test_node_kit_fixtures import RoleReviewer, contract_capsules

TASK = 'discretion'
NODE = 'integrate'
ADVICE = 'test.pack_thing'
ALTERNATE = 'test.alternate_builder'


def binding(cc, *, tool=False):
    tools = [dict(tool=f'{cc}.verify', outputs=['change'])] if tool else []
    return dict(cc=cc, outputs=['change'], checker=dict(tools=tools))


@pytest.fixture
def intake(tmp_path, contract_capsules):
    alternate = contract_capsules / 'alternate'
    shutil.copytree(contract_capsules / 'thing', alternate)
    declaration = alternate / 'cc.yaml'
    declaration.write_text(declaration.read_text().replace(CC, ALTERNATE))

    bundle = tmp_path / 'planner'
    bundle.mkdir()
    nodes = tiny_nodes()
    for node in nodes['nodes']:
        node.update(stage='preliminary', verifier={'review': True})
    first = nodes['nodes'][0]
    first.update(
        work=dict(eligible_ccs=[ADVICE], helpful_ccs=[ADVICE]),
        slots=[dict(id='bind', at='ccs', kind='ccs', **{'from': 'Planner capsule shortlist'})],
        ccs=[binding(ADVICE)],
        authority_ceiling=dict(effects=['workspace.read', 'process.exec'], workspace='read'),
        evidence_obligations=['mandatory_checks'],
        node_limits=dict(turns=8),
    )
    write_contract(bundle, nodes)
    plan = planner.contract_plan(None, None, nodes)
    graph = dict(schema='factory.taskgraph/1', nodes=plan['nodes'], planner_run_id='plan-fixture',
                 verification=dict(static_checks=dict(passed=True), tlc=dict(passed=True)),
                 execution_model=dict(proven=True, max_parallel=1, exclusive={}))
    task = dict(task_id=TASK, objective='Add a gated change', constraints=dict(scheduler=dict(max_node_attempts=2)),
                allowed_effects=['workspace.read', 'process.exec'], target='spark-gb10',
                budget=dict(max_turns=10, wall_clock_s=300), initial_run_config={}, component_cc=ADVICE,
                source=dict(subpath='fixture', pre_integration_commit='c' * 40))
    for name, doc in [('graph', graph), ('plan', plan), ('task', task)]:
        (bundle / f'{name}.json').write_text(json.dumps(doc))
    outputs = {name: hashlib.sha256((bundle / name).read_bytes()).hexdigest()
               for name in scheduler_handoff.DELIVERABLE}
    (bundle / 'plan-record.json').write_text(json.dumps(
        dict(format='factory.plan-record/1', outcome='accepted', outputs=outputs)))

    home = tmp_path / 'handoff'
    scheduler_handoff.ingest_graph_for_scheduler(bundle / 'graph.json', home, mode='live')
    return home, first


def proposal(preliminary, cc):
    final = node_finalize.draft_final(preliminary)
    final['ccs'] = [binding(cc, tool=True)]
    return final


def test_native_handoff_can_replace_planner_advice_and_keep_task_floors(intake):
    home, preliminary = intake
    final = proposal(preliminary, CC)
    final['outputs'][0]['criteria'].append('Cite the gated change in the submitted patch.')
    assert any('outside work.eligible_ccs' in reason for reason in node_finalize.check_final(preliminary, final))
    with Store(home) as store:
        task = store.get_task(TASK)
        assert task['contract_id'] == 'planner_handoff/contract.json'
        old_absolute = dict(task, contract_id=str(home / task['contract_id']))
        assert scheduler.planner_binding_advice(store, old_absolute, preliminary)
        assert not scheduler.planner_binding_advice(store, dict(task, contract_id='contracts/manual.json'), preliminary)
        brief = scheduler.finalize_brief(store, TASK, NODE)
        assert brief['planner_binding_advice'] and CC in brief['capsules']
        weak = dict(final, authority_ceiling=dict(effects=['workspace.write'], workspace='write'))
        refused = scheduler.preview_proposal(store, TASK, NODE, weak, 'Need write access')
        assert not refused['validated'] and any('authority_ceiling' in p for p in refused['problems'])
        assert scheduler.preview_proposal(store, TASK, NODE, final, 'Build CC checks the gated source')['validated']

    def runner(home, task_id, node_id, attempt, *, turn):
        with Store(home) as store:
            scheduler.finalize(store, task_id, node_id, final, 'Use the diff-aware builder for gated source', turn=turn)
        return 0

    admitted = scheduler_handoff.finalize_node(home, TASK, node_id=NODE, runner=runner)
    assert admitted['admitted'] and admitted['bound_ccs'] == [CC] and admitted['by'] == 'scheduler-agent'
    assert admitted['preliminary'] == preliminary
    assert admitted['final']['requirement_ids'] == preliminary['requirement_ids']
    with Store(home) as store:
        taskgraph.operator_patch(store, TASK, 'reopen', NODE, 'Try an alternative checker')
        lost_criterion = scheduler.finalize(store, TASK, NODE, proposal(preliminary, ALTERNATE), 'Rebind the checker')
        assert not lost_criterion['admitted']
        assert any('Cite the gated change' in reason for reason in lost_criterion['problems'])


def test_checker_substitution_keeps_task_tools_and_prior_explicit_floors(intake):
    _, preliminary = intake
    replacement = proposal(preliminary, ALTERNATE)
    required = dict(preliminary, ccs=[binding(CC, tool=True)])
    assert any('removed checker tool' in problem for problem in
               node_finalize.check_final(required, replacement, planner_advice=True))
    previous = proposal(preliminary, CC)
    previous['ccs'][0]['checker']['tools'][0]['stage'] = 'native CC execution'
    assert any('removed checker tool' in problem for problem in
               node_finalize.check_revision(preliminary, previous, replacement, known_ccs={CC, ALTERNATE}))


class UncertainReviewer(RoleReviewer):
    def __init__(self, uncertain_role, verdict):
        super().__init__()
        self.uncertain_role = uncertain_role
        self.verdict = verdict

    def __call__(self, prompt, *, role, workspace):
        if role != self.uncertain_role:
            return super().__call__(prompt, role=role, workspace=workspace)
        finding = dict(what='Need the gate evidence tied to this patch', severity='blocker', evidence='change')
        if role == 'checker':
            return json.dumps(dict(verdict=self.verdict, findings=[finding],
                                   rules=[dict(rule='candidate gate', status=self.verdict, evidence='change')]))
        return json.dumps(dict(verdict=self.verdict, issues=[dict(finding, output='change', likely_cause='work')],
                               outputs=[dict(output='change', status=self.verdict, evidence='change')]))


def close(store, *results):
    return taskgraph.plan_patch(store, TASK, {'update': [dict(node_id=NODE, state='done',
        evidence_ids=[result['obs_id'] for result in results])]}, taskgraph.plan_get(store, TASK)['rev'],
        store.get_task(TASK)['current_decision_rev'])


@pytest.mark.parametrize('role,verdict', [('checker', 'cant_tell'), ('node_verifier', 'cant_tell'),
                                         ('node_verifier', 'fail')])
def test_scheduler_replaces_discretionary_checker_and_requires_fresh_signoffs(
        intake, tmp_path, monkeypatch, role, verdict):
    home, preliminary = intake
    revised = proposal(preliminary, ALTERNATE)
    revised['briefing'] = dict(summary='Tie the gate evidence to the candidate patch.')
    first = scheduler_handoff.finalize_node(home, TASK, node_id=NODE, final=proposal(preliminary, CC),
                                           rationale='Check the source with the first builder')
    assert first['admitted'], first
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'base')
    (checkout / 'gate.c').write_text('int gate_off(void) { return 1; }\n')
    candidates = {'change': {'checkout': str(checkout)}}
    with Store(home) as store:
        store.advance_decision(TASK, 0, {'hypothesis': 'keep stock behavior'})
        reviewer = UncertainReviewer(role, verdict)
        checks = node_check.NodeChecks(store, reviewer=reviewer)
        signoff = checks.start(TASK, NODE, f'cc:{CC}', candidates=candidates,
                               step_claim='Check the gated candidate', background=False)
        result = signoff
        if role == 'node_verifier':
            assert signoff['passed']
            result = checks.start(TASK, NODE, 'node', candidates=candidates, background=False)
        assert not result['passed'] and 'gate evidence' in result['reason']
        if verdict == 'cant_tell':
            assert result['outcome'] == 'error'
            assert not scheduler_actions.failures(store, TASK)
            work = []
            monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: work.append(Path(argv[-1])))
            for _ in range(scheduler_actions.ERROR_RETRIES):
                assert scheduler_actions.retry_check_errors(store, TASK) == ({NODE}, set())
                result = checks._decide(json.loads((work[-1] / 'request.json').read_text()))
                assert result['outcome'] == 'error'
            assert scheduler_actions.retry_check_errors(store, TASK) == (set(), {result['obs_id']})
            assert run_pause.current(store, TASK) is None
        assert result['agent_reply']['verdict'] == verdict

        def runner(home, task_id, node_id, *, turn, mode, check_id, **kwargs):
            assert mode == 'revise' and check_id == result['obs_id']
            brief = scheduler.finalize_brief(store, task_id, node_id)
            assert brief['failure']['decision']['verdict'] == verdict
            assert 'gate evidence' in brief['failure']['reason']
            with monkeypatch.context() as env:
                env.setenv('FACTORY_AGENT_ROLE', 'scheduler')
                env.setenv('FACTORY_SCHEDULER_TURN', turn)
                missing_checker = dict(revised, ccs=[binding(ALTERNATE)])
                refused = dispatch(store.scoped(TASK), TASK, 'scheduler.revise', {'inputs': dict(
                    node_id=NODE, final=missing_checker, rationale='Remove the old checker')})['result']
                assert not refused['admitted'] and any('removed checker tool' in p for p in refused['problems'])
                return_value = dispatch(store.scoped(TASK), TASK, 'scheduler.revise', {'inputs': dict(
                    node_id=NODE, final=revised, rationale='Use an alternative checker with an explicit evidence map',
                    worker_brief=dict(what_failed='The earlier review raised an evidence issue',
                                      what_to_change='Cite the gate evidence on the same patch',
                                      evidence_ids=[check_id]))})['result']
                assert return_value['admitted'], return_value
            return 0

        controller = Controller(store=store, facade=object(), scheduler=runner)
        assert controller._revise_failed(TASK, {}) == [NODE]
        assert scheduler.turn_outcomes(store, TASK)[-1]['outcome'] == 'revised'
        with pytest.raises(ValueError, match='current passing sign-off'):
            close(store, signoff, result)
        checks = node_check.NodeChecks(store, reviewer=RoleReviewer())
        part = checks.start(TASK, NODE, f'cc:{ALTERNATE}', candidates=candidates,
                            step_claim='Check the gate against the cited patch', background=False)
        assert part['passed'] and part['binding'] != signoff['binding']
        with pytest.raises(ValueError, match='current passing node verdict'):
            close(store, part, result)
        accepted = checks.start(TASK, NODE, 'node', candidates=candidates, background=False)
        assert accepted['passed'] and accepted['signoffs'] == {ALTERNATE: part['obs_id']}
        closed = close(store, part, accepted)
        assert next(n for n in closed['nodes'] if n['node_id'] == NODE)['state'] == 'done'


def test_native_retained_pack_final_can_pin_evidence_after_reopening(tmp_path):
    # The four-node Spark handoff plan-20261201T175741Z-ebdb1f supplied only a CC binding slot.
    from copy import deepcopy
    from pathlib import Path
    from jiuwenswarm.factory.node_check import CheckError, pin_inputs

    preliminary = json.loads((Path(__file__).with_name('fixtures') / 'native_report_retained_pack.json').read_text())
    previous = node_finalize.draft_final(preliminary)
    final = deepcopy(previous)
    pins = dict(recipe=str(tmp_path / 'quantization-recipe.json'),
                retained=dict(path=str(tmp_path / 'retained-pack-proof.json'),
                              sha256='12198e948f9640c0c22e86f3b321fb8ab2fdc0f1fe06fc258c48ef94da5942e8'),
                expect_bytes_range=[267217592800, 267217592800], target='iq2_xxs,down=q2_k')
    row = final['ccs'][0]['checker']['tools'][0]
    row['inputs'] = pins
    known = {final['ccs'][0]['cc']}
    assert not node_finalize.check_final(preliminary, final, known_ccs=known, planner_advice=True)
    assert not node_finalize.check_revision(preliminary, previous, final, known_ccs=known, planner_advice=True)
    assert any('only through a slot' in p for p in node_finalize.check_final(preliminary, final, known_ccs=known))
    assert pin_inputs(dict(row, name='release_evidence'), {'pack': 'shard01'}) == dict(pins, pack='shard01')
    with pytest.raises(CheckError, match='contract pins'):
        pin_inputs(dict(row, name='release_evidence'), {'target': 'different'})
    for key, value in [('retained', dict(path='elsewhere', sha256='x')), ('recipe', [])]:
        invalid = deepcopy(final)
        invalid['ccs'][0]['checker']['tools'][0]['inputs'][key] = value
        assert any(key in p for p in node_finalize.check_final(preliminary, invalid, known_ccs=known, planner_advice=True))
    weakened = deepcopy(final)
    del weakened['ccs'][0]['checker']['tools'][0]['inputs']['retained']
    assert any('pinned input dropped' in p for p in node_finalize.check_revision(
        preliminary, final, weakened, known_ccs=known, planner_advice=True))
