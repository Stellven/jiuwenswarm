import json

import pytest

from jiuwenswarm.factory import node_check, node_contract
from test_cc_node_v2 import Judge, capsule, contract
from test_node_check_binding import new_task, node_of, update


@pytest.fixture
def tool_free_node(capsule, store, tmp_path):
    build = contract()
    build['outputs'] = [dict(name='result', kind='evidence')]
    build['ccs'][0].update(outputs=['result'], checker={'tools': []})
    delivery = dict(node_id='deliver', kind='deliver', objective='Deliver', hands_to='lab_manager',
                    predecessors=['build'], outputs=[dict(name='request', kind='lab_request')],
                    ccs=[dict(cc='test.build_thing', outputs=['request'], checker={'tools': []})],
                    verifier={'review': True})
    new_task(store, tmp_path, 'review', dict(format=node_contract.FORMAT, nodes=[build, delivery]))
    record = store.append_observation('review', dict(values=dict(node_id='build', sample_count=2)))
    candidates = {'result': {'refs': {'evidence_ids': [record['obs_id']]}}}
    judge = Judge()
    checks = node_check.NodeChecks(store, reviewer=judge, ccs_roots=[capsule.parent])
    return checks, judge, candidates


def submit(rig, selector):
    checks, _, candidates = rig
    return checks.start('review', 'build', selector, candidates=candidates, background=False,
                        step_claim='Recorded two samples' if selector.startswith('cc:') else None)


@pytest.mark.parametrize(('selector', 'role'), [('cc:test.build_thing', 'checker'), ('node', 'node_verifier')])
def test_missing_reviewer_fails_for_each_role(tool_free_node, monkeypatch, selector, role):
    checks, _, _ = tool_free_node
    if selector == 'node':
        assert submit(tool_free_node, 'cc:test.build_thing')['passed']
    monkeypatch.setattr(node_check, 'default_reviewer', lambda: None)
    checks._reviewer = None
    with pytest.raises(node_check.ExecutionError, match=f'No {role} reviewer configured'):
        submit(tool_free_node, selector)


def test_tool_free_checker_and_node_require_separate_judgments(tool_free_node, store, monkeypatch):
    checks, judge, _ = tool_free_node
    monkeypatch.setattr(checks, '_call_verifier', lambda *args: pytest.fail('Unexpected checker tool call'))
    part = submit(tool_free_node, 'cc:test.build_thing')
    assert part['passed'], part['reason']
    assert part['measurements'] == [] and part['tool_rows'] == []
    with pytest.raises(ValueError, match='needs a current passing node verdict'):
        update(store, 'review', node_id='build', state='done', evidence_ids=[part['obs_id']])
    verdict = submit(tool_free_node, 'node')
    assert verdict['passed'], verdict['reason']
    assert part['agent_reply'] and verdict['agent_reply'] and part['session_id'] != verdict['session_id']
    assert [role for role, _ in judge.calls] == ['checker', 'node_verifier']
    update(store, 'review', node_id='build', state='done', evidence_ids=[part['obs_id'], verdict['obs_id']])


def test_old_host_only_pass_cannot_close_node(tool_free_node, store, monkeypatch):
    checks, judge, _ = tool_free_node
    part = submit(tool_free_node, 'cc:test.build_thing')

    def old_host_verdict(req, task_id, node_id, selector):
        assert selector == 'node'
        return checks._record(
            task_id, node_id, dict(req, state='finished', passed=True, outcome='pass',
                                  reviewer=None, session_id=None, agent_reply=None,
                                  reason='passed', measurements=[]), [])

    with monkeypatch.context() as patch:
        patch.setattr(checks, '_judge', old_host_verdict)
        host_only = submit(tool_free_node, 'node')
    node = node_of(store, 'review', 'build')
    assert node_check.node_verdict(store, 'review', node) is None
    with pytest.raises(ValueError, match='needs a current passing node verdict'):
        update(store, 'review', node_id='build', state='done', evidence_ids=[part['obs_id'], host_only['obs_id']])
    new_verdict = submit(tool_free_node, 'node')
    assert new_verdict['passed'], new_verdict['reason']
    assert [role for role, _ in judge.calls] == ['checker', 'node_verifier']


def test_failed_checker_rule_reaches_actor_even_without_findings(tool_free_node, store):
    class RuleFailure:
        identity = 'offline checker fixture'

        def __call__(self, prompt, *, role, workspace):
            assert role == 'checker'
            return json.dumps(dict(verdict='fail', findings=[], rules=[
                dict(rule='Minimum of three samples', status='fail', evidence='The record has two samples')]))

    checks, _, _ = tool_free_node
    checks._reviewer = RuleFailure()
    result = submit(tool_free_node, 'cc:test.build_thing')
    assert result['outcome'] == 'fail', result['reason']
    failure, = node_check.part_failures(store, 'review', node_of(store, 'review', 'build'))
    assert failure['findings'] == [
        dict(severity='blocker', what='Failed checker rule: Minimum of three samples',
             evidence='The record has two samples')]
