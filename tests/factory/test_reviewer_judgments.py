import json
import time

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


@pytest.mark.parametrize('findings', [[], [dict(severity='minor', what='Improve logging', evidence='settings')]])
def test_failed_checker_rule_reaches_actor_even_without_a_matching_finding(tool_free_node, store, findings):
    class RuleFailure:
        identity = 'offline checker fixture'

        def __call__(self, prompt, *, role, workspace):
            assert role == 'checker'
            return json.dumps(dict(verdict='fail', findings=findings, rules=[
                dict(rule='Minimum of three samples', status='fail', evidence='The record has two samples')]))

    checks, _, _ = tool_free_node
    checks._reviewer = RuleFailure()
    result = submit(tool_free_node, 'cc:test.build_thing')
    assert result['outcome'] == 'fail', result['reason']
    failure, = node_check.part_failures(store, 'review', node_of(store, 'review', 'build'))
    assert failure['reason'].endswith('Failed checker rule: Minimum of three samples')
    assert failure['findings'] == findings + [
        dict(severity='blocker', what='Failed checker rule: Minimum of three samples',
             evidence='The record has two samples')]


def test_checker_reads_actual_output_and_only_its_own_call_receipts(tool_free_node, store):
    _, judge, candidates = tool_free_node
    store.put_artifact('review', 'output-log', b'recorded latency: 41 ms', 'text/plain', None)
    store.put_artifact('review', 'sample-list', b'{"values": [40, 42]}', 'application/json', None)
    record = store.append_observation('review', dict(source_artifacts=['sample-list']))
    candidates['result']['refs']['artifact_ids'] = ['output-log']
    candidates['result']['refs']['evidence_ids'].append(record['obs_id'])
    transcript = store.home / 'sessions' / 'review.jsonl'
    transcript.parent.mkdir(exist_ok=True)
    timestamp = time.time()
    events = [dict(event='turn.start', turn=1, t=timestamp - 500, query='{"node_id":"build"}'),
              dict(event='turn.start', turn=2, t=timestamp, query='{"node_id":"build"}')]
    for turn, event_time, cc, call_id in ((1, timestamp - 490, 'test.build_thing', 'old'),
                                          (2, timestamp + 1, 'test.build_thing', 'current'),
                                          (2, timestamp + 2, 'test.other', 'unrelated')):
        events.extend([dict(event='chat.tool_call', turn=turn, t=event_time, tool_call=dict(
            name='cc.cc_call', tool_call_id=call_id, arguments=dict(cc=cc, capability='perform'))),
            dict(event='chat.tool_result', t=event_time + .1, tool_call_id=call_id, result='done')])
    transcript.write_text(''.join(json.dumps(event) + '\n' for event in events))

    assert submit(tool_free_node, 'cc:test.build_thing')['passed']
    _, packet = judge.calls[-1]
    assert packet['outputs']['result']['records'][-1]['content'] == 'recorded latency: 41 ms'
    assert packet['artifact_sources']['sample-list']['content'] == {'values': [40, 42]}
    assert [row['call_id'] for row in packet['traces']['calls']] == ['current']
    assert [row['call_id'] for row in packet['traces']['tool_results']] == ['current']


def test_checker_reports_missing_candidate_before_asking_model(tool_free_node):
    _, judge, candidates = tool_free_node
    candidates['result']['refs']['artifact_ids'] = ['missing-log']

    failure = submit(tool_free_node, 'cc:test.build_thing')
    assert failure['outcome'] == 'fail' and not failure['passed']
    assert failure['findings'] == [dict(output='result', what='Submit the missing candidate record',
                                        evidence='missing-log')]
    assert judge.calls == []


def test_checker_rejects_invalid_verdict_after_one_correction(tool_free_node):
    class InvalidReply:
        identity = 'invalid checker fixture'

        def __init__(self):
            self.prompts = []

        def __call__(self, prompt, *, role, workspace):
            self.prompts.append(prompt)
            return 'I would pass this.'

    checks, _, _ = tool_free_node
    invalid = checks._reviewer = InvalidReply()
    result = submit(tool_free_node, 'cc:test.build_thing')

    assert result['outcome'] == 'error' and not result['passed']
    assert 'invalid verdict after correction' in result['reason']
    assert len(invalid.prompts) == 2 and invalid.prompts[1].endswith(invalid.prompts[0])
