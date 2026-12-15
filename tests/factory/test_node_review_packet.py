import hashlib
import json
import subprocess

import pytest

from jiuwenswarm.factory import node_check


def test_carried_draft_distinguishes_inherited_bytes_from_subsequent_edits(store, tmp_path, monkeypatch):
    from jiuwenswarm.factory import scheduler

    checkout = tmp_path / 'inspection'
    checkout.mkdir()
    def git(*args):
        return subprocess.check_output(['git', '-C', str(checkout), *args])

    git('init', '-q')
    git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '--allow-empty', '-qm', 'base')
    (checkout / 'keep.cpp').write_text('keep\n')
    (checkout / 'revise.cpp').write_text('draft\n')
    git('add', 'keep.cpp', 'revise.cpp')
    patch = git('diff', '--binary', '--cached', 'HEAD')
    art = store.put_artifact('t', 'previous-draft', patch, 'text/x-diff', None)
    (checkout / 'revise.cpp').write_text('revision\n')
    git('add', 'revise.cpp')
    current_tree = git('write-tree')
    versions = node_check._source_file_versions(checkout)
    carry = dict(node_id='patch', generation='plan:2', revision='revision', artifact_id=art['artifact_id'],
                 diff_sha256=art['sha256'])
    monkeypatch.setattr(scheduler, '_host_records', lambda *args: [('transfer', carry, 1)])
    trace = node_check._carried_source_trace(store, 't', dict(node_id='patch', checks_after='plan:2'), checkout, versions)
    assert trace['files']['keep.cpp']['unchanged_in_candidate']
    assert not trace['files']['revise.cpp']['unchanged_in_candidate']
    assert trace['files']['revise.cpp']['inherited_sha256'] == hashlib.sha256(b'draft\n').hexdigest()
    assert node_check._carried_source_trace(store, 't', dict(node_id='patch', checks_after='plan:3'), checkout, versions) is None
    assert git('write-tree') == current_tree


def test_source_file_versions_hash_exact_base_and_staged_bytes(tmp_path):
    def git(*args):
        subprocess.run(['git', '-C', str(tmp_path), *args], check=True, capture_output=True)

    git('init')
    path = tmp_path / 'old file.cpp'
    path.write_bytes(b'base\n')
    git('add', '--', path.name)
    git('-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-m', 'fixture')
    path.write_bytes(b'new\n')
    (tmp_path / 'added.cpp').write_bytes(b'added\n')
    git('add', '--', path.name, 'added.cpp')
    path.write_bytes(b'other changes outside the reserved snapshot\n')
    versions = node_check._source_file_versions(tmp_path)
    digest = lambda data: hashlib.sha256(data).hexdigest()
    assert versions == {'old file.cpp': dict(base_sha256=digest(b'base\n'), candidate_sha256=digest(b'new\n'),
                                            lines_added=1, lines_removed=1),
                        'added.cpp': dict(base_sha256=None, candidate_sha256=digest(b'added\n'),
                                          lines_added=1, lines_removed=0)}


def test_source_edit_receipt_reaches_the_bound_checker_without_source_payloads(store):
    result = dict(cc='2', capability='edit', release='pin', state='succeeded',
                  outputs=dict(result=dict(path='file.cpp', before_sha256='old', sha256='new', bytes=12)),
                  provenance=dict(inputs=dict(path='file.cpp', expected_sha256='old', result_sha256='new',
                                              replacements=[dict(old='private source', new='revised source')])))
    call = dict(tool_call_id='edit', name='cc.cc_source_edit', arguments=dict(path='file.cpp'))
    events = [dict(event='turn.start', turn=2, t=11, query=json.dumps(dict(node_id='build'))),
              dict(event_type='chat.tool_call', turn=2, t=12, tool_call=call),
              dict(event_type='chat.tool_result', turn=2, t=13, tool_call_id='edit', result=dict(
                  status='success', result=dict(content=[dict(type='text', text=json.dumps(result))])))]
    path = store.home / 'sessions' / 't.jsonl'
    path.parent.mkdir()
    path.write_text(''.join(json.dumps(event) + '\n' for event in events))
    traces = node_check._attempt_traces(store, 't', dict(node_id='build'), 10, {}, cc_id='factory.source_workbench')
    receipt, = traces['tool_results']
    assert receipt['file'] == result['outputs']['result']
    assert receipt['requested_file'] == dict(path='file.cpp', expected_sha256='old', result_sha256='new')
    assert 'private source' not in json.dumps(traces)
    assert not node_check._attempt_traces(store, 't', dict(node_id='build'), 10, {}, cc_id='other')['calls']
    specialist = node_check._attempt_traces(store, 't', dict(node_id='build'), 10, {},
                                            cc_id='builder', share_source_writes=True)
    assert specialist['tool_results'] == [receipt]
    assert 'private source' not in json.dumps(specialist)


def test_workbench_inspection_trace_keeps_checkout_identity_without_file_listing():
    identity = dict(root='/owned/checkout', head='prefix', tree='tree')
    receipt = dict(cc='2', capability='inspect', outputs={'result': dict(identity, files=['private.cpp'])})

    summary = node_check._tool_trace('call', receipt, source_workbench=True)

    assert summary['checkout'] == identity
    assert 'private.cpp' not in json.dumps(summary)


def test_inspector_projects_only_authenticated_cited_source_pages(store):
    from jiuwenswarm.ccv2.ccv2 import encoded, sha
    from jiuwenswarm.factory import source_check_evidence as evidence

    node = dict(node_id='inspect_engine')
    scope = dict(node_id='inspect_engine', final='final', dispatch='dispatch', generation={'final_generation': 8})
    session = store.home / 'sessions' / 't.jsonl'
    session.parent.mkdir()
    def start(turn, **changes):
        query = dict(task_id='t', node_id=node['node_id'], node={'generation': scope['generation']}) | changes
        return dict(event='turn.start', turn=turn, t=11, query=json.dumps(query))

    path, digest, release = 'file.cpp', 'a' * 64, 'sealed-source'
    result = dict(path=path, sha256=digest, bytes=18, next_offset=15, text='private source!')
    response = dict(cc='2', call='aliased-native', state='succeeded', capability='read', release=release,
                    outputs=dict(result=result))
    inputs = dict(path=path, limit=15)
    transcript = [start(1), start(2, node_id='other'), start(3, dispatch='other'), start(4, task_id='other')]
    for alias, tool, returned in (
            ('wrapper', 'cc.cc_call', response),
            ('edited-wrapper', 'cc.cc_call', dict(response, outputs={'fake': 'copied result'})),
            ('breadcrumb', 'cc.cc_read_receipt', response)):
        transcript.extend([
            dict(event='chat.tool_call', turn=1, t=12, tool_call=dict(
                name=tool, tool_call_id=alias, arguments=dict(cc=evidence.CC, capability='read', inputs=inputs))),
            dict(event='chat.tool_result', turn=1, t=14, tool_call_id=alias,
                 result=dict(status='success', result=dict(isError=False, structuredContent=returned))),
        ])
    session.write_text(''.join(json.dumps(row) + '\n' for row in transcript))
    telemetry = store.home / 'telemetry' / 'events.jsonl'
    telemetry.parent.mkdir(exist_ok=True)
    seen = [('native', 1, 'read'), ('uncited', 1, 'read'), ('old', 1, 'read'),
            ('other-node', 2, 'read'), ('other-dispatch', 3, 'read'), ('other-task', 4, 'read'), ('edit', 1, 'edit')]
    telemetry.write_text(''.join(json.dumps(dict(event='cc.call', task_id='t', ts=15, turn=turn, capsule=evidence.CC,
        call_id=call, outcome='ok', capability=f'source_workbench.{capability}', inputs=inputs)) + '\n'
        for call, turn, capability in seen))
    values = dict(source_files=[dict(path=path, sha256=digest, bounded_reads=[dict(offset=0, end_offset=15,
        bounded_read_call_ids=['wrapper', 'edited-wrapper', 'breadcrumb', 'unknown', 'native', 'old',
                               'other-node', 'other-dispatch', 'other-task', 'edit'])])], notes='uncited')
    subject = dict(records=[dict(obs_id='map', kind='engine_map', values=values)])
    claims = list(evidence.inspector_claims(subject, scope))
    trace = node_check._attempt_traces(store, 't', node, 10, {}, cc_id=evidence.CC,
                                      source_audit=True, inspector_scope=scope)
    def archived(call):
        return dict(call_id=call, started=9 if call == 'old' else 13, finished=14, producer=evidence.CC, release=release,
                    capability='read', inputs=inputs, outputs=dict(result=result), receipt_sha256=sha(encoded(response)))

    shown = evidence.inspector_receipts(claims, trace, archived, release)
    assert [(row['call_id'], row['call']) for row in shown['calls']] == [('wrapper', 'aliased-native'), ('native', 'native')]
    assert all(row['result_sha256'] == sha(encoded(result)) for row in shown['tool_results'])
    assert 'private source!' not in json.dumps(shown)
    assert not evidence.inspector_receipts(claims, trace, archived, 'another-release')['calls']
    groups = values['source_files'][0]['bounded_reads']
    groups[0] = dict(end_offset=16, bounded_read_call_ids=['native'])
    assert not list(evidence.inspector_claims(subject, scope))
    groups[0] = dict(offset=0, end_offset=16, covered_lines='1', bounded_read_call_ids=['native'])
    claims = list(evidence.inspector_claims(subject, scope))
    assert claims[0][-1] == [('lines', 1, 1), ('bytes', 0, 16)]
    assert not evidence.inspector_receipts(claims, trace, archived, release)['calls']
    groups[0] = dict(offset=0, end_offset=15, returned_end_exclusive=16, bounded_read_call_ids=['native'])
    claims = list(evidence.inspector_claims(subject, scope))
    assert not evidence.inspector_receipts(claims, trace, archived, release)['calls']
    assert not node_check._attempt_traces(store, 't', node, 10, {}, cc_id='factory.engine_inspector')['calls']


def test_local_patch_trace_retains_exact_diagnostic_identity(store):
    patch = dict(passed=True, base_commit='stock', head='prefix', head_tree='tree',
                 paths=['src/fill.cpp', 'tools/server.cpp'], diff_sha256='whole-diff')
    response = dict(cc='2', call='native-local-patch', capability='local_patch_check', state='succeeded',
                    outputs=dict(patch, issues=['unrelated output']))
    events = [dict(event='turn.start', turn=1, t=11, query=json.dumps(dict(node_id='fill')))]
    for call_id, owner in [('verified', 'engine.build_expert_fill'), ('unrelated', 'factory.evidence')]:
        events.extend([
            dict(event_type='chat.tool_call', turn=1, t=12, tool_call={
                'name': 'cc.cc_call', 'tool_call_id': call_id,
                'arguments': dict(cc=owner, capability='local_patch_check')}),
            dict(event_type='chat.tool_result', turn=1, t=13, tool_call_id=call_id,
                 result=dict(status='success', result=dict(content=[dict(type='text', text=json.dumps(response))]))),
        ])
    path = store.home / 'sessions' / 't.jsonl'
    path.parent.mkdir()
    path.write_text(''.join(json.dumps(event) + '\n' for event in events))
    trace = node_check._attempt_traces(store, 't', dict(node_id='fill'), 10, {})
    relevant, unrelated = trace['tool_results']
    assert relevant['local_patch'] == patch and relevant['call'] == 'native-local-patch'
    assert 'local_patch' not in unrelated and 'unrelated output' not in json.dumps(trace)
    workbench = node_check._attempt_traces(store, 't', dict(node_id='fill'), 10, {},
                                          cc_id='factory.source_workbench')
    assert workbench['tool_results'] == [relevant]


def test_attempt_trace_keeps_receipts_and_findings_without_recursive_payloads(store):
    def transcript_event(kind, t, **fields):
        return dict(event=kind, t=t, **fields)

    def turn_start(turn, t, node_id):
        return transcript_event('turn.start', t, turn=turn, query=json.dumps(dict(node_id=node_id)))

    def tool_call(turn, call_id, t, args):
        return transcript_event('chat.tool_call', t, turn=turn, tool_call=dict(
            tool_call_id=call_id, name='cc.cc_call', arguments=json.dumps(args)))

    payload = 'recursive-scheduler-status' * 50_000
    args = dict(cc='factory.node_check', capability='status', inputs=dict(node_id='build', previous=payload))
    inner = dict(cc='2', call='native-receipt', release='release-pin', outcome='ok', outputs={'status': payload})
    wrapped = json.dumps(dict(status='completed', result={'content': [
        dict(type='text', text=json.dumps({'content': [dict(type='text', text=json.dumps(inner))]}))
    ]}))
    events = [turn_start(1, 1, 'build'), tool_call(1, 'old', 2, args),
              turn_start(2, 10, 'build'), turn_start(3, 11, 'other'),
              tool_call(3, 'other', 12, dict(inputs={'node_id': 'other'})),
              tool_call(3, 'other-claims-build', 12, args),
              tool_call(2, 'current', 13, args),
              transcript_event('chat.tool_result', 14, tool_call_id='current', result=wrapped),
              transcript_event('turn.end', 15, turn=2)]
    path = store.home / 'sessions' / 't.jsonl'
    path.parent.mkdir()
    original = ''.join(json.dumps(event) + '\n' for event in events)
    path.write_text(original)
    telemetry = store.home / 'telemetry' / 'events.jsonl'
    telemetry.parent.mkdir(exist_ok=True)
    call = dict(event='cc.call', task_id='t', turn=2, seq=1, ts=13, inputs=args['inputs'],
                capability='node_check.status', call_id='native-receipt', outcome='ok')
    with telemetry.open('a') as stream:
        stream.write(json.dumps(call) + '\n')
        stream.write(json.dumps(dict(call, turn=3, call_id='foreign-receipt')) + '\n')

    finding = dict(what='Digest differs from the retained manifest', severity='blocker', evidence='manifest-a')
    values = dict(node_id='build', output='cc:example.cc', outcome='fail', passed=False,
                  candidates={'result': 'defective-digest'}, findings=[finding], reason='checker failed')
    store.append_observation('t', dict(kind=node_check.KIND, obs_id='old-check', values=values, created=1))
    store.append_observation('t', dict(kind=node_check.KIND, obs_id='failed-check', values=values))
    store.append_observation('t', dict(kind=node_check.KIND, obs_id='other-check',
                                       values=dict(values, node_id='other')))
    job = store.create_attempt('t', dict(kind='inspect', idem_key='job', fingerprint='pin',
                                         request=dict(node_id='build', unrelated=payload)))
    log = store.put_artifact('t', 'job-log', payload.encode(), 'text/plain', job['attempt_id'])
    job = store.transition_attempt('t', job['attempt_id'], 'failed', result_refs=['job-log'])

    traces = node_check._attempt_traces(store, 't', {'node_id': 'build'}, 10, {})
    assert traces['turns'] == [2]
    assert [row['call_id'] for row in traces['calls']] == ['current', 'native-receipt']
    assert traces['calls'][0]['arguments_sha256'] == node_check._sha(args)
    assert traces['calls'][1]['telemetry_sha256'] == node_check._sha(call)
    result, = traces['tool_results']
    assert result == dict(call_id='current', result_sha256=hashlib.sha256(wrapped.encode()).hexdigest(),
                          status='completed', call='native-receipt', release='release-pin', outcome='ok')
    history, = traces['step_history']
    assert history['receipt'] == 'failed-check' and history['findings'] == [finding]
    assert history['values_sha256'] == node_check._sha(values) and history['candidates'] == values['candidates']
    receipt, = traces['jobs']
    assert receipt['state'] == 'failed' and receipt['result_refs'] == ['job-log']
    assert receipt['record_sha256'] == node_check._sha(job)
    assert receipt['artifacts'][0]['sha256'] == log['sha256']
    compact = json.dumps(traces)
    assert len(compact.encode()) < 4_000 and 'recursive-scheduler-status' not in compact
    assert path.read_text() == original
    assert store.artifact_bytes('t', 'job-log') == payload.encode()
    assert store.read('t', 'failed-check')['values'] == values


def test_cited_host_image_check_keeps_measurement_separate_from_prior_judgment():
    measured = dict(manifest_digest='manifest', member_path='/bin/engine', sha256='binary')
    record = dict(kind=node_check.KIND, obs_id='original-check', values=dict(
        kind='image', decided_by='host', found=dict(build_attempt_id='attempt', image_id='image',
        build=dict(oci=measured)), agent_reply={'verdict': 'pass'}))
    projected = node_check.review_record(record)['values']
    assert projected['found'] == record['values']['found']
    assert 'agent_reply' not in projected
    record['values']['decided_by'] = 'agent'
    assert 'found' not in node_check.review_record(record)['values']


def test_node_packet_uses_full_candidate_and_refuses_missing_cited_evidence(store, monkeypatch):
    checks = node_check.NodeChecks(store)
    monkeypatch.setattr(node_check, 'signoffs', lambda *args: {})
    output = dict(name='result', kind='evidence', criteria=['Confirm the last element equals 41'])
    req = dict(signoffs={}, subjects={'result': dict(inputs={})})
    context = dict(check={'outputs': [output]}, final=dict(
        outputs=[output], inputs=[], briefing={'summary': 'Check the entire retained series.'},
        ccs=[], verifier={'review': True}))
    record = store.append_observation('t', dict(values=dict(passed=True, reason='passed')))
    monkeypatch.setattr(checks, '_measure', lambda *args, **kwargs: record)
    content = {'readings': ['x' * 66_000, 41]}
    artifact = store.put_artifact('t', 'candidate', json.dumps(content).encode(), 'application/json', None)
    source = store.put_artifact('t', 'source', b'original linked content', 'text/plain', None)
    observation = store.append_observation('t', dict(source_artifacts=['source']))
    assert store.read('t', artifact['artifact_id'])['preview_truncated']
    node = {'node_id': 'build'}
    task = store.get_task('t')
    values = dict(measurements=[], issues=[])
    _, candidate = node_check._subject(store, 't', 'evidence', {'refs': {
        'artifact_ids': ['candidate'], 'evidence_ids': [observation['obs_id']]}})
    packet = checks._node_packet(task, node, context, req, values, {'result': candidate})
    assert packet['artifacts']['result']['records'][1]['content'] == content
    assert packet['artifact_sources']['source']['content'] == 'original linked content'
    assert packet['artifact_sources']['source']['sha256'] == source['sha256']
    assert packet['contract']['outputs'] == [output]
    assert packet['contract']['inputs'] == []
    assert packet['contract']['briefing'] == context['final']['briefing']
    _, missing = node_check._subject(store, 't', 'evidence', {'refs': {'artifact_ids': ['missing']}})
    with pytest.raises(node_check.ExecutionError, match='missing cited record missing'):
        checks._node_packet(task, node, context, req, values, {'result': missing})


def test_node_packet_projects_selected_signoff_measurements(store, monkeypatch):
    checks = node_check.NodeChecks(store)
    tool = 'example.inspector.verify'
    release = 'a' * 64
    call = '00000000-0000-4000-8000-000000000001'
    evidence = ['second-record', 'first-record']
    refs = dict(evidence_ids=evidence, artifact_ids=['second-artifact', 'first-artifact'])
    inputs = dict(commit='expected-head', policy=dict(minimum=3, enabled=True, bins=[2, 1]))
    attempt = store.home / 'ccstore' / 'attempts' / call
    attempt.mkdir(parents=True)
    (attempt / 'request.json').write_text(json.dumps(dict(
        release=release, capability='verify', inputs=inputs, resources={'private': 'private-payload'})))
    (attempt / 'receipt.json').write_text(json.dumps(dict(
        call=call, release=release, capability='verify', outputs={'done': True, 'raw': 'private-payload' * 10_000})))
    sealed = store.put_artifact('t', 'sealed', b'{"selected": [1, 2], "reasoning": "private-payload"}',
                                'application/json', None)
    subject = dict(kind='evidence', refs=refs)
    candidates = {'result': node_check._sha(subject)}
    binding = dict(binding='f' * 64, generation=2)
    measurement = dict(output='result', kind='evidence', outcome='pass', obs_id='measured', **binding,
                       entry=dict(verifier=tool, inputs={'unadmitted': 'private-payload'}),
                       refs=refs, source_artifacts=['sealed'],
                       verifier=dict(cc='example.inspector', release=release, capability='verify', call=call,
                                     state='succeeded', sealed_artifact='sealed',
                                     checks=[dict(name='source_pin', status='pass', stage='native CC execution',
                                                  detail='private-payload')]))
    signoff = dict(passed=True, obs_id='signed', release=release, candidates=candidates, **binding,
                   step_claim='claim', measurements=[measurement],
                   subjects={'result': {'inputs': {'verifier_inputs': {'commit': 'unadmitted'}}}},
                   agent_reply={'reasoning': 'private-payload'}, prompt='private-payload')
    monkeypatch.setattr(node_check, 'signoffs', lambda *args: {'example.inspector': signoff})
    output = dict(name='result', kind='evidence')
    result = store.append_observation('t', dict(values=dict(passed=True)))
    monkeypatch.setattr(checks, '_measure', lambda *args, **kwargs: result)
    req = dict(signoffs={'example.inspector': 'signed'}, subjects={'result': dict(inputs={})},
               candidates=candidates, **binding)
    context = dict(check={'outputs': [output]}, final=dict(outputs=[output], ccs=[]))
    packet = checks._node_packet(store.get_task('t'), {'node_id': 'build'}, context, req,
                                 dict(measurements=[], issues=[]), {'result': subject})

    assert packet['result']['signoffs'] == {'example.inspector': dict(
        reviewing_release=release, signoff='signed', candidates=candidates, measurements=[
            dict(output='result', tool=tool, status='pass', observation='measured', refs=refs,
                 source_artifacts=['sealed'], inputs=inputs,
                 receipt=dict(call=call, state='succeeded', sealed_artifact='sealed', done=True),
                 checks=[dict(name='source_pin', status='pass', stage='native CC execution')])])}
    assert packet['artifact_sources']['sealed']['sha256'] == sealed['sha256']
    assert packet['artifact_sources']['sealed']['content'] == {'selected': [1, 2]}
    assert 'private-payload' not in json.dumps(packet)
    assert len(node_check._role_prompt('node_verifier', packet).encode()) < 4_000


@pytest.mark.parametrize('role', ['checker', 'node_verifier'])
def test_oversized_complete_prompt_fails_before_reviewer(tmp_path, role):
    packet = {'artifacts': {'result': 'x' * node_check.MAX_REVIEW_BYTES}}

    def reviewer(*args, **kwargs):
        pytest.fail('Oversized evidence reached the reviewer')

    with pytest.raises(node_check.ExecutionError, match='complete evidence'):
        node_check._role_decision(reviewer, role, packet, tmp_path)


def test_evidence_measurement_cache_binds_artifact_refs(store):
    checks = node_check.NodeChecks(store)
    task = store.get_task('t')
    node = dict(node_id='build')
    entry = dict(name='result', kind='evidence')
    context = dict(releases=None, worker_keys=set(), generation=None, binding=None, background=False)
    evidence = store.append_observation('t', dict(values={'node_id': 'build'}))
    store.put_artifact('t', 'receipt', b'{"done": true}', 'application/json', None)
    refs = {'evidence_ids': [evidence['obs_id']]}
    enhanced_refs = dict(refs, artifact_ids=['receipt'])

    first = checks._start_records(task, node, entry, refs, context, {})
    second = checks._start_records(task, node, entry, enhanced_refs, context, {})
    repeated = checks._start_records(task, node, entry, enhanced_refs, context, {})

    assert first['passed'] and second['passed'] and repeated['passed']
    assert checks._measurement('t', first)['refs'] == refs
    assert checks._measurement('t', second)['refs'] == enhanced_refs
    assert checks._measurement('t', repeated)['reused_from'] == second['obs_id']


def test_capsule_review_reservation_tracks_its_candidate(store, monkeypatch):
    request = dict(output='cc:example.checker', candidates={'change': 'reserved'},
                   subjects={'change': {'kind': 'diff', 'inputs': {'checkout': 'owned'}}})
    node = {'node_id': 'build'}
    monkeypatch.setattr(node_check, '_subject', lambda *args: ('reserved', {}))
    assert not node_check.node_request_superseded(store, 't', node, request)
    monkeypatch.setattr(node_check, '_subject', lambda *args: ('changed', {}))
    assert node_check.node_request_superseded(store, 't', node, request)


def test_only_matching_host_runtime_probe_reaches_review(store):
    from jiuwenswarm.factory.candidate_runtime import HOST_RUN, KIND, match_runtime_probes

    evidence = store.put_artifact('t', 'factory:kv-runtime', b'capture', 'text/plain', None)
    values = dict(node_id='build', binding='dispatch', output='change', head='base', diff_sha256='same',
                  summary={'gate_unset': 'pass', 'activation': 'not measured'})
    probe = store.append_observation('t', dict(kind=KIND, values=values, host_run=HOST_RUN,
                                             source_artifacts=[evidence['artifact_id']]))
    store.append_observation('t', dict(kind=KIND, values=values, source_artifacts=[evidence['artifact_id']]))
    exact = {'change': dict(head='base', diff_sha256='same')}
    rows = match_runtime_probes(store, 't', 'build', 'dispatch', exact)
    assert [row['obs_id'] for row in rows] == [probe['obs_id']]
    assert rows[0]['artifacts'][0]['sha256'] == evidence['sha256']
    assert not match_runtime_probes(store, 't', 'build', 'dispatch', exact, reserved=[])
    assert not match_runtime_probes(store, 't', 'build', 'other', exact)
    assert not match_runtime_probes(store, 't', 'build', 'dispatch', {'change': dict(head='base', diff_sha256='other')})
    for index in range(101):
        store.append_observation('t', dict(kind=KIND, values=dict(values, node_id=f'other-{index}'),
                                           source_artifacts=[evidence['artifact_id']], host_run=HOST_RUN))
    assert match_runtime_probes(store, 't', 'build', 'dispatch', exact, reserved=[probe['obs_id']]) == rows
    with pytest.raises(ValueError, match='Reserved runtime evidence'):
        match_runtime_probes(store, 't', 'build', 'other', exact, reserved=[probe['obs_id']])


def test_operator_source_creation_requires_absent_preimage_and_exact_new_blob(store):
    from jiuwenswarm.factory.candidate_runtime import match_operator_source_edits

    blob = store.put_artifact('t', 'new-header', b'source', 'text/plain', None)
    record = dict(path='feature.h', node_id='mapper', checkout='/owned', expected_sha256=None,
                  result_sha256=blob['sha256'])
    store.append_observation('t', dict(kind='operator_source_workbench_repair', values=record,
        host_run=dict(by='operator', module='jiuwenswarm.factory.source_workbench'), source_artifacts=['new-header']))
    versions = {'feature.h': dict(base_sha256=None, candidate_sha256=blob['sha256'])}
    assert match_operator_source_edits(store, 't', 'mapper', '/owned', versions)[0]['operator_assisted']
    revised = store.put_artifact('t', 'revised-header', b'revised', 'text/plain', None)
    store.append_observation('t', dict(kind='operator_source_workbench_repair', values=dict(record,
        expected_sha256=blob['sha256'], result_sha256=revised['sha256']),
        host_run=dict(by='operator', module='jiuwenswarm.factory.source_workbench'),
        source_artifacts=['new-header', 'revised-header']))
    versions['feature.h']['candidate_sha256'] = revised['sha256']
    chain = match_operator_source_edits(store, 't', 'mapper', '/owned', versions)
    assert [row['matches_current_file'] for row in chain] == [True, False]
    assert chain[0]['preimage_sha256'] == chain[1]['result_sha256']
    versions['feature.h']['base_sha256'] = '0' * 64
    assert len(match_operator_source_edits(store, 't', 'mapper', '/owned', versions)) == 1
