"""Read-only run-record helpers shared by the Factory Runs gateway. Every record here is synthetic."""
import copy
import json

from jiuwenswarm.factory import run_records
from jiuwenswarm.factory.halt_policy import STEP_REASON
from jiuwenswarm.factory.node_finalize import diff, digest

TASK = 'synthetic-records'
T0 = 1_800_000_000.0


def preliminary():
    return dict(node_id='a', kind='build', objective='Synthetic step', predecessors=[], inputs=[],
                outputs=[dict(name='out', kind='evidence', criteria=['keeps the planned criterion'])],
                node_limits=dict(turns=5), work=dict(eligible_ccs=['cc.alpha', 'cc.beta']),
                verifiers=[dict(output='out', verifier='cc.alpha.verify', stage='runtime acceptance', review=True,
                                inputs=dict(margin_pts=5))],
                stage='preliminary', bounds={'verifiers.out.inputs.margin_pts': 'lower'},
                slots=[dict(id='bind', at='work.bound_ccs', kind='ccs', **{'from': 'catalog'})])


def final_of(prelim):
    final = copy.deepcopy(prelim)
    final['stage'] = 'final'
    final.pop('slots')
    final.pop('bounds')
    final['work']['bound_ccs'] = ['cc.alpha']
    final['outputs'][0]['criteria'].append('the pack is about 2 GB')
    final['verifiers'][0]['inputs']['margin_pts'] = 4
    return final


def test_preliminary_reconstruction_is_exact_or_unverifiable():
    prelim = preliminary()
    final = final_of(prelim)
    changes = diff(prelim, final)
    assert digest(run_records.rebuild_preliminary(final, changes)) == digest(prelim)
    assert run_records.verified_preliminary(final, changes, digest(prelim)) == prelim
    # A different recorded digest, a diff that does not reproduce the draft, or no digest: unverifiable.
    assert run_records.verified_preliminary(final, changes, digest(final)) is None
    assert run_records.verified_preliminary(final, changes[1:], digest(prelim)) is None
    assert run_records.verified_preliminary(final, changes, None) is None
    assert run_records.verified_preliminary(None, changes, digest(prelim)) is None
    assert run_records.verified_preliminary(final, [dict(path='no.such.0.path', before=1)], digest(prelim)) is None
    assert final['stage'] == 'final'  # the admitted final is never modified


def test_run_view_joins_a_job_and_its_capped_record():
    attempt = dict(attempt_id='job-1', kind='capped', state='succeeded', ended=T0 + 100,
                   request=dict(node_id='a', recipe='quantize', label='Requantize'),
                   history=[dict(state='queued', created=T0), dict(state='running', created=T0 + 10)])
    capped = dict(outcome='ok', seconds=90, memory_cap='96G', peak_memory_bytes=5, result=dict(bytes=2_000_000_000))
    row = run_records.run_view(attempt, capped)
    assert (row['attempt_id'], row['node_id'], row['recipe'], row['what']) == ('job-1', 'a', 'quantize', 'quantization')
    assert (row['t_queued'], row['t_start'], row['t_end'], row['seconds']) == (T0, T0 + 10, T0 + 100, 90)
    assert row['bytes'] == 2_000_000_000 and row['verified_bytes'] is None and row['recorded'] is True
    failed = run_records.run_view(attempt, dict(capped, outcome='error', error=dict(code='MEMORY_LOW', message='low')))
    assert failed['state'] == 'failed' and failed['error'] == dict(code='MEMORY_LOW', message='low')
    # A capped record alone (no durable job), replaying a recorded production job.
    source = dict(run_id='earlier run', job_id='sha256:abcdef0123', duration_seconds=7200)
    replay = run_records.run_view(None, dict(capped, recipe='convert', _created=T0 + 50, replayed_from=source,
                                             request=dict(node_id='b')))
    assert replay['state'] == 'succeeded' and replay['t_end'] == T0 + 50 and replay['t_start'] == T0 - 40
    assert replay['what'] == 'conversion replay verification' and replay['replay_source'].startswith('earlier run')
    assert replay['bytes'] is None and replay['verified_bytes'] == 2_000_000_000
    assert run_records.run_view(None, None)['what'] == 'job'


def test_replay_graph_applies_known_operations_and_lists_unknown_ones():
    history = [
        dict(rev=1, origin='planner', patch={'add': [dict(node_id='a'), dict(node_id='b', depends_on=['a'])]}),
        dict(rev=2, origin='agent', patch={'update': [dict(node_id='a', state='done', evidence_ids=['e1'])],
                                           'hold': [dict(node_id='b', reason=STEP_REASON)]}),
        dict(rev=3, origin='operator', patch={'reopen': [dict(node_id='a', reason='recheck')], 'teleport': [{}]}),
    ]
    graphs, skipped = run_records.replay_graph(history)
    assert graphs[0] == {} and set(graphs) == {0, 1, 2, 3}
    assert graphs[2]['a']['state'] == 'done' and graphs[2]['b']['hold'].startswith(run_records.STEP_PREFIX)
    assert graphs[3]['a']['state'] == 'proposed' and 'reopened by operator' in graphs[3]['a']['reason']
    assert skipped == {3: ['teleport']}
    records = [dict(kind='taskgraph_patch', task_id=TASK, values=h) for h in reversed(history)]
    assert [h['rev'] for h in run_records.graph_history(records, TASK)] == [1, 2, 3]


def test_read_briefs_reads_sections_proposals_and_closing_words(tmp_path):
    def result(outputs):
        text = json.dumps(dict(state='succeeded', outputs=outputs))
        return json.dumps(dict(status='completed', result=dict(content=[dict(type='text', text=text)])))
    sid = f'{TASK}-scheduler-a-1'
    lines = [dict(t=T0, event='turn.start', node_id='a', model='example-model', attempt=1),
             dict(t=T0 + 1, event_type='chat.tool_call', session_id=sid, tool_call=dict(tool_call_id='c1', name='cc.cc_call',
                  arguments=dict(cc='factory.scheduler', capability='brief', inputs=dict(node_id='a')))),
             dict(t=T0 + 2, event_type='chat.tool_result', session_id=sid, tool_call_id='c1',
                  result=result(dict(brief=dict(schema='factory.finalize-brief/2', node_id='a', task=dict(title='x'),
                                                capsules=dict(alpha='docs' * 100), briefing=dict(summary='s'), rule='')))),
             dict(t=T0 + 3, event_type='chat.tool_call', session_id=sid, tool_call=dict(tool_call_id='c2', name='cc.cc_call',
                  arguments=dict(cc='factory.scheduler', capability='propose', inputs=dict(node_id='a')))),
             dict(t=T0 + 4, event_type='chat.tool_result', session_id=sid, tool_call_id='c2',
                  result=result(dict(result=dict(admitted=False, problems=['8 is above 5'])))),
             'not json',
             dict(t=T0 + 5, event_type='chat.final', session_id=sid, content='Refused; I will not loosen the margin.')]
    assert run_records.read_briefs(tmp_path, TASK) == []
    (tmp_path / 'sessions').mkdir()
    (tmp_path / 'sessions' / f'{TASK}.scheduler.jsonl').write_text(
        '\n'.join(x if isinstance(x, str) else json.dumps(x) for x in lines), encoding='utf-8')
    [session] = run_records.read_briefs(tmp_path, TASK)
    assert (session['node_id'], session['model'], session['attempt']) == ('a', 'example-model', 1)
    [brief] = session['briefs']
    sections = [s['name'] for s in brief['sections']]
    assert sections[0] == 'capsules' and set(sections) == {'capsules', 'task', 'briefing'}  # empty and id fields skipped
    assert brief['sections'][0]['label'] == run_records.BRIEF_SECTIONS['capsules']
    assert session['proposals'] == [dict(t=T0 + 4, admitted=False, problems=['8 is above 5'], digest=None, state='succeeded')]
    assert session['said'].startswith('Refused')


def test_read_briefs_attributes_interleaved_turns_to_their_sessions(tmp_path):
    def call(sid, capability):
        return dict(event_type='chat.tool_call', session_id=sid, tool_call=dict(
            name='cc.cc_call', tool_call_id='shared-id', arguments=dict(capability=capability)))

    def result(sid, **outputs):
        value = json.dumps(dict(state='succeeded', outputs=outputs))
        return dict(event_type='chat.tool_result', session_id=sid, tool_call_id='shared-id',
                    result=dict(result=dict(content=[dict(text=value)])))

    lines = [dict(event='turn.start', session_id='one', node_id='a', model='model-a', attempt=1),
             dict(event='turn.start', session_id='two', node_id='b', model='model-b', attempt=2),
             call('one', 'brief'), call('two', 'propose'), result('one', brief=dict(schema='factory.finalize-brief/2')),
             result('two', result=dict(admitted=True))]
    sessions = tmp_path / 'sessions'
    sessions.mkdir()
    (sessions / f'{TASK}.scheduler.jsonl').write_text('\n'.join(map(json.dumps, lines)), encoding='utf-8')
    a, b = run_records.read_briefs(tmp_path, TASK)
    assert (a['node_id'], a['model'], a['attempt']) == ('a', 'model-a', 1) and len(a['briefs']) == 1
    assert (b['node_id'], b['model'], b['attempt']) == ('b', 'model-b', 2) and b['proposals'][0]['admitted']


def test_tool_text_decodes_only_tool_results():
    payload = dict(result=dict(content=[dict(text=json.dumps({'ok': 1}))]))
    assert run_records.tool_text(json.dumps(payload)) == {'ok': 1}
    assert run_records.tool_text(payload) == {'ok': 1}
    assert run_records.tool_text('not json') is None and run_records.tool_text({'result': {}}) is None
